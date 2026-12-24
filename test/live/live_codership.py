"""Live suite: Galera Cluster for MySQL 8.0.42 (Codership) on the mf-codership lab.

Verifies against real codership/mysql-galera:8.0.42 containers:
- Cluster status binds kind='galera', engine='mysql', version 8.0.42, offers
  Desync, Resync and Bootstrap (never PXC-only maint_on/maint_off),
- server_uuid is shared across nodes (rsync SST) while wsrep_gcomm_uuid is
  distinct, and a write plan reviewed on codership-1 then sent to codership-2
  (endpoint flip) fails with ERROR 1242 and changes nothing,
- Desync and Resync succeed through the workspace API on codership-1,
- performance_schema.global_status exposes wsrep_gcomm_uuid on codership-1
  both while Primary and while non-Primary (after giving codership-3
  pc.weight=3 and stopping it), and Cluster binds the non-Primary report.

Every mutation and stopped node is restored in finally/addCleanup.
Run: scripts/cluster-matrix.sh up codership && MYFLAMES_LIVE_LABS=1 python3 test/live/live_codership.py
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _lab import (Lab, LabError, check_lab, cluster_action, conn_for,  # noqa: E402
                  lab_password, make_home, matrix, member_named, redact,
                  require_live, result_summary, save_group, wait_for)

GROUP = "Codership-80-lab"


def setUpModule():
    require_live()


def _direct_conn(profile):
    from myflames.connector import MySQLConnection
    return MySQLConnection(
        host=profile["host"], port=int(profile["port"]), user=profile["user"],
        password=lab_password(), ssl_mode=profile.get("ssl_mode") or "PREFERRED",
        query_timeout=20,
    )


class CodershipLiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("MYFLAMES_LIVE_LABS_ONLY", "codership")
        check_lab("codership")
        cls.home = make_home("codership")
        cls.lab = Lab()
        cls.nodes = [cls.lab.profile("cluster-codership-%d" % i) for i in (1, 2, 3)]
        save_group(cls.lab, GROUP, cls.nodes)
        cls.nodes = [cls.lab.refresh(p) for p in cls.nodes]

    def _status_pair(self, profile, name):
        with _direct_conn(profile) as conn:
            rows = conn.query_rows("SHOW GLOBAL STATUS LIKE '%s'" % name)
            return rows[0][1] if rows and len(rows[0]) >= 2 else None

    def _var_pair(self, profile, name):
        with _direct_conn(profile) as conn:
            rows = conn.query_rows("SHOW GLOBAL VARIABLES LIKE '%s'" % name)
            return rows[0][1] if rows and len(rows[0]) >= 2 else None

    def _pfs_gcomm_uuid(self, profile):
        with _direct_conn(profile) as conn:
            rows = conn.query_rows(
                "SELECT VARIABLE_VALUE FROM performance_schema.global_status "
                "WHERE VARIABLE_NAME = 'wsrep_gcomm_uuid'"
            )
            return rows[0][0] if rows and rows[0] else None

    def test_01_catalog_identity_and_shared_server_uuid(self):
        report = self.lab.api("/api/live/cluster", {"connection": conn_for(self.nodes[0], GROUP)})
        self.assertEqual((report.get("kind"), report.get("engine")), ("galera", "mysql"))
        self.assertTrue(str(report.get("server_version") or "").startswith("8.0.42"),
                        "unexpected server_version: %r" % report.get("server_version"))
        node1 = member_named(report, "codership-1")
        action_ids = {a["id"] for a in node1.get("actions") or ()}
        self.assertEqual(action_ids, {"desync_node", "resync_node", "bootstrap_pc"})
        desync = next(a for a in node1["actions"] if a["id"] == "desync_node")
        self.assertTrue(desync.get("enabled"), redact(desync.get("why_not") or "desync_node disabled"))

        # rsync SST shares server_uuid across nodes; wsrep_gcomm_uuid distinguishes them.
        su1 = self._var_pair(self.nodes[0], "server_uuid")
        su2 = self._var_pair(self.nodes[1], "server_uuid")
        gu1 = self._status_pair(self.nodes[0], "wsrep_gcomm_uuid")
        gu2 = self._status_pair(self.nodes[1], "wsrep_gcomm_uuid")
        self.assertTrue(su1 and su2 and gu1 and gu2)
        self.assertEqual(su1, su2, "expected rsync SST to share server_uuid across Codership nodes")
        self.assertNotEqual(gu1, gu2, "wsrep_gcomm_uuid must differ across Codership nodes")
        self.assertEqual(self._pfs_gcomm_uuid(self.nodes[0]), gu1)

    def test_02_reviewed_on_node1_sent_to_node2_fails_1242_and_changes_nothing(self):
        from myflames import cluster, dbops
        from myflames.connector import ConnectorError

        with _direct_conn(self.nodes[0]) as conn1:
            report1, checks1 = cluster.prepare_action(conn1, "desync_node")
            local1 = next(m for m in report1["members"] if m.get("local"))
            plan1 = cluster.plan_action(report1, "desync_node", local1["key"], checks1)
        guard = dbops.target_session_guard("mysql", plan1["expect"]["server"])
        script, packet_lines = dbops.target_guarded_script(guard, plan1["statements"])

        # Send the exact packet reviewed on codership-1 while the endpoint reaches codership-2.
        with _direct_conn(self.nodes[1]) as conn2:
            with self.assertRaises(ConnectorError) as caught:
                conn2.run_write(script, timeout=20)
        self.assertIn("1242", str(caught.exception), redact(str(caught.exception)))
        guard_failure = dbops.target_guard_failed(caught.exception, packet_lines)
        self.assertIsNotNone(guard_failure)
        self.assertEqual(guard_failure["outcome"], "identity_mismatch")
        # Nothing changed on either node.
        self.assertEqual(self._var_pair(self.nodes[1], "wsrep_desync"), "OFF")
        self.assertEqual(self._var_pair(self.nodes[0], "wsrep_desync"), "OFF")

    def test_03_desync_and_resync_live(self):
        def ensure_resynced():
            if self._var_pair(self.nodes[0], "wsrep_desync") != "OFF":
                with _direct_conn(self.nodes[0]) as c:
                    c.run_write("SET GLOBAL wsrep_desync = OFF;", timeout=15)

        self.addCleanup(ensure_resynced)
        report = self.lab.api("/api/live/cluster", {"connection": conn_for(self.nodes[0], GROUP)})
        node1 = member_named(report, "codership-1")
        _, res = cluster_action(self.lab, conn_for(self.nodes[0], GROUP), "desync_node", node1, self.nodes[0])
        self.assertEqual(res.get("status"), "done", result_summary(res))
        wait_for(lambda: self._var_pair(self.nodes[0], "wsrep_desync"),
                 until=lambda v: v == "ON", timeout=30, what="codership-1 wsrep_desync=ON")

        report = self.lab.api("/api/live/cluster", {"connection": conn_for(self.nodes[0], GROUP)})
        node1 = member_named(report, "codership-1")
        _, res = cluster_action(self.lab, conn_for(self.nodes[0], GROUP), "resync_node", node1, self.nodes[0])
        self.assertEqual(res.get("status"), "done", result_summary(res))
        wait_for(
            lambda: (self._var_pair(self.nodes[0], "wsrep_desync"),
                     self._status_pair(self.nodes[0], "wsrep_local_state_comment")),
            until=lambda pair: pair == ("OFF", "Synced"),
            timeout=60, what="codership-1 back to Synced with wsrep_desync OFF",
        )

    def test_04_pfs_global_status_exposes_gcomm_uuid_on_non_primary(self):
        expected_gcomm = self._status_pair(self.nodes[0], "wsrep_gcomm_uuid")
        self.assertTrue(expected_gcomm)

        def restore_cluster():
            try:
                if self._status_pair(self.nodes[0], "wsrep_cluster_status") != "Primary":
                    with _direct_conn(self.nodes[0]) as c1:
                        c1.run_write("SET GLOBAL wsrep_provider_options = 'pc.bootstrap=YES';", timeout=15)
                    wait_for(lambda: self._status_pair(self.nodes[0], "wsrep_cluster_status"),
                             until=lambda s: s == "Primary", timeout=60, what="codership-1 Primary in cleanup")
                matrix("recover", "codership-3")
            finally:
                wait_for(
                    lambda: (self._status_pair(self.nodes[0], "wsrep_cluster_size"),
                             self._status_pair(self.nodes[0], "wsrep_cluster_status")),
                    until=lambda pair: pair == ("3", "Primary"),
                    timeout=180, what="codership 3 Primary after recovery",
                )
                with _direct_conn(self.nodes[2]) as c3:
                    c3.run_write("SET GLOBAL wsrep_provider_options = 'pc.weight=1';", timeout=15)

        with _direct_conn(self.nodes[2]) as c3:
            c3.run_write("SET GLOBAL wsrep_provider_options = 'pc.weight=3';", timeout=15)
        wait_for(lambda: self._status_pair(self.nodes[0], "wsrep_cluster_weight"),
                 until=lambda w: w == "5", timeout=30, what="codership cluster weight 5")

        self.addCleanup(restore_cluster)
        # Crash (SIGKILL) rather than graceful stop so pc.weight=3 is lost without
        # a clean leave and nodes 1-2 drop into a two-node non-Primary component.
        matrix("crash", "codership-3")
        wait_for(
            lambda: (self._status_pair(self.nodes[0], "wsrep_cluster_status"),
                     self._status_pair(self.nodes[0], "wsrep_cluster_size")),
            until=lambda pair: pair == ("non-Primary", "2"),
            timeout=60, what="codership-1 non-Primary size 2",
        )

        # performance_schema.global_status still exposes wsrep_gcomm_uuid while non-Primary.
        pfs_uuid = self._pfs_gcomm_uuid(self.nodes[0])
        self.assertEqual(pfs_uuid, expected_gcomm)

        # Workspace Cluster read binds the non-Primary Codership report and offers bootstrap_pc.
        report = self.lab.api("/api/live/cluster", {"connection": conn_for(self.nodes[0], GROUP)})
        self.assertEqual((report.get("cluster") or {}).get("component"), "non-Primary")
        node1 = member_named(report, "codership-1")
        boot = next(a for a in node1.get("actions") or () if a["id"] == "bootstrap_pc")
        self.assertTrue(boot.get("enabled"), redact(boot.get("why_not") or "bootstrap_pc disabled"))


if __name__ == "__main__":
    unittest.main()
