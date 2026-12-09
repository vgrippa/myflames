"""Live suite: PXC peer-routed Bootstrap in a two-node non-Primary component.

Verifies against real PXC containers (works on both PXC 5.7 and PXC 8.4):
- Give pxc-3 pc.weight=3 and stop it so pxc-1 and pxc-2 drop into a two-node
  non-Primary component (member list comes from wsrep_incoming_addresses,
  member keys upgrade to node:<uuid> via performance_schema.pxc_cluster_view).
- Plan bootstrap_pc for pxc-1 while both nodes are non-Primary (do not send yet).
- From pxc-1's topology connection, plan and execute peer-routed bootstrap_pc
  targeting pxc-2; verify it succeeds and brings both nodes back to Primary.
- Verify refusal after the other node was bootstrapped first:
  1) Attempting to execute pxc-1's previously-reviewed bootstrap_pc plan is
     refused with nothing sent;
  2) Attempting to plan a fresh bootstrap_pc on pxc-1 is refused.
- Recover pxc-3 and restore pc.weight=1 in cleanup.

Run: scripts/cluster-matrix.sh up pxc [--version 5.7|8.4] && MYFLAMES_LIVE_LABS=1 python3 test/live/live_pxc_bootstrap.py
"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _lab import (Lab, LabError, check_lab, cluster_action, conn_for,  # noqa: E402
                  lab_password, make_home, matrix, member_named, redact,
                  require_live, result_summary, save_group, wait_for)

GROUP = "PXC-bootstrap-lab"


def setUpModule():
    require_live()


def _direct_conn(profile):
    from myflames.connector import MySQLConnection
    return MySQLConnection(
        host=profile["host"], port=int(profile["port"]), user=profile["user"],
        password=lab_password(), ssl_mode=profile.get("ssl_mode") or "PREFERRED",
        query_timeout=20,
    )


class PxcPeerRoutedBootstrapLiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("MYFLAMES_LIVE_LABS_ONLY", "pxc")
        check_lab("pxc")
        cls.home = make_home("pxc")
        cls.lab = Lab()
        cls.pxc = [cls.lab.profile("cluster-pxc-%d" % i) for i in (1, 2, 3)]
        save_group(cls.lab, GROUP, cls.pxc)
        cls.pxc = [cls.lab.refresh(p) for p in cls.pxc]
        # Seed saved topology identities for all three nodes while healthy.
        for p in cls.pxc:
            cls.lab.api("/api/live/cluster", {"connection": conn_for(p, GROUP)})
        cls.pxc = [cls.lab.refresh(p) for p in cls.pxc]

    def _status_pair(self, profile, name):
        with _direct_conn(profile) as conn:
            rows = conn.query_rows("SHOW GLOBAL STATUS LIKE '%s'" % name)
            return rows[0][1] if rows and len(rows[0]) >= 2 else None

    def test_01_peer_routed_bootstrap_and_refusal_after_other_node_bootstrapped(self):
        def restore_pxc():
            try:
                # Ensure pxc-1/pxc-2 are Primary before recovering pxc-3.
                if self._status_pair(self.pxc[0], "wsrep_cluster_status") != "Primary":
                    with _direct_conn(self.pxc[0]) as c1:
                        c1.run_write("SET GLOBAL wsrep_provider_options = 'pc.bootstrap=YES';", timeout=15)
                    wait_for(lambda: self._status_pair(self.pxc[0], "wsrep_cluster_status"),
                             until=lambda s: s == "Primary", timeout=60, what="pxc-1 Primary in cleanup")
                matrix("recover", "pxc-3")
            finally:
                wait_for(
                    lambda: (self._status_pair(self.pxc[0], "wsrep_cluster_size"),
                             self._status_pair(self.pxc[0], "wsrep_cluster_status")),
                    until=lambda pair: pair == ("3", "Primary"),
                    timeout=240, what="pxc 3 Primary after recovery",
                )
                with _direct_conn(self.pxc[2]) as c3:
                    c3.run_write("SET GLOBAL wsrep_provider_options = 'pc.weight=1';", timeout=15)

        # Give pxc-3 pc.weight=3 so stopping it leaves pxc-1 and pxc-2 non-Primary (2 < 3).
        with _direct_conn(self.pxc[2]) as c3:
            c3.run_write("SET GLOBAL wsrep_provider_options = 'pc.weight=3';", timeout=15)
        wait_for(lambda: self._status_pair(self.pxc[0], "wsrep_cluster_weight"),
                 until=lambda w: w == "5", timeout=30, what="pxc cluster weight 5")

        self.addCleanup(restore_pxc)
        # Crash (SIGKILL) rather than graceful stop so pc.weight=3 is lost without
        # a clean leave and pxc-1/pxc-2 drop into a two-node non-Primary component.
        matrix("crash", "pxc-3")
        wait_for(
            lambda: (self._status_pair(self.pxc[0], "wsrep_cluster_status"),
                     self._status_pair(self.pxc[0], "wsrep_cluster_size"),
                     self._status_pair(self.pxc[1], "wsrep_cluster_status")),
            until=lambda triple: triple == ("non-Primary", "2", "non-Primary"),
            timeout=90, what="pxc-1 and pxc-2 non-Primary size 2",
        )

        # Read Cluster from pxc-1 in the topology: pxc-2 gets a node:<uuid> key via pxc_cluster_view.
        gconn = conn_for(self.pxc[0], GROUP)
        report = self.lab.api("/api/live/cluster", {"connection": gconn})
        self.assertEqual((report.get("cluster") or {}).get("component"), "non-Primary")
        self.assertEqual((report.get("galera") or {}).get("members_source"), "wsrep_incoming_addresses")
        node1 = member_named(report, "pxc-1")
        node2 = member_named(report, "pxc-2")
        self.assertTrue(str(node2.get("key") or "").startswith("node:"), "expected UUID key for pxc-2: %r" % node2)

        boot2 = next(a for a in node2.get("actions") or () if a["id"] == "bootstrap_pc")
        self.assertTrue(boot2.get("enabled"), redact(boot2.get("why_not") or "bootstrap_pc disabled on pxc-2"))
        self.assertEqual((boot2.get("target") or {}).get("profile_id"), self.pxc[1]["id"])

        # Step 1: Review bootstrap_pc for pxc-1 BEFORE pxc-2 bootstraps (do not send yet).
        plan1_resp = self.lab.api("/api/live/cluster/plan", {
            "connection": gconn, "action": "bootstrap_pc",
            "member_key": node1["key"], "target_profile_id": self.pxc[0]["id"],
        })
        reviewed1 = plan1_resp.get("plan") or plan1_resp
        token1 = plan1_resp.get("review_token") or reviewed1.get("review_token")
        self.assertTrue(token1, "expected review token for pxc-1 bootstrap")

        # Step 2: Run peer-routed bootstrap_pc targeting pxc-2 from pxc-1's topology session.
        reviewed2, result2 = cluster_action(self.lab, gconn, "bootstrap_pc", node2, self.pxc[1])
        self.assertEqual(result2.get("status"), "done", "peer-routed bootstrap failed: %s" % result_summary(result2))
        self.assertEqual(((reviewed2.get("expect") or {}).get("target") or {}).get("profile_id"), self.pxc[1]["id"])
        wait_for(
            lambda: (self._status_pair(self.pxc[0], "wsrep_cluster_status"),
                     self._status_pair(self.pxc[1], "wsrep_cluster_status"),
                     self._status_pair(self.pxc[1], "wsrep_local_state_comment")),
            until=lambda triple: triple == ("Primary", "Primary", "Synced"),
            timeout=90, what="pxc-1 and pxc-2 Primary Synced after peer-routed bootstrap",
        )

        # Step 3: Refusal after the other node (pxc-2) was bootstrapped first:
        # (a) Executing pxc-1's pre-reviewed plan must refuse with nothing sent.
        stale_res = self.lab.api("/api/live/cluster/action", {
            "connection": gconn, "plan": reviewed1, "review_token": token1,
            "target_profile_id": self.pxc[0]["id"],
            "typed": reviewed1.get("typed_guard") or "", "confirmed": True,
            "progress_id": "live-stale-%d" % int(time.time() * 1000),
        })
        self.assertEqual(stale_res.get("status"), "refused",
                         "expected refusal for stale bootstrap plan after pxc-2 bootstrapped: %s"
                         % result_summary(stale_res))
        self.assertEqual(stale_res.get("sent"), [])

        # (b) Planning a fresh bootstrap_pc on pxc-1 must also refuse.
        with self.assertRaises(LabError) as caught:
            self.lab.api("/api/live/cluster/plan", {
                "connection": gconn, "action": "bootstrap_pc",
                "member_key": node1["key"], "target_profile_id": self.pxc[0]["id"],
            })
        self.assertIn("non-Primary", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
