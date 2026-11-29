"""Live suite: PXC member actions on the mf-pxc lab.

On a PXC Group connection (cluster-pxc-1..3), through pxc-2's own saved
connection (the cluster_action helper plans and runs exactly as the workspace
sends it):
- Desync then Resync pxc-2, verifying wsrep_desync and
  wsrep_local_state_comment on pxc-2 itself,
- Start maintenance then End maintenance on pxc-2, with
  pxc_maint_transition_period lowered to 2 s first (SET GLOBAL on pxc-2,
  restored in finally), verifying pxc_maint_mode MAINTENANCE then DISABLED on
  pxc-2 itself.

Every mutation is restored even on failure; every wait has a timeout.
Run: scripts/live-tests.sh pxc   (or MYFLAMES_LIVE_LABS=1 with the lab up)
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _lab import (Lab, LabError, check_lab, cluster_action, conn_for,  # noqa: E402
                  make_home, member_named, redact, require_live,
                  result_summary, save_group, wait_for)

GROUP = "PXC-actions-lab"
TAB = "pxc-actions"


def setUpModule():
    require_live()


class PxcMemberActionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        check_lab("pxc")
        cls.home = make_home("pxc")
        cls.lab = Lab()
        cls.pxc = [cls.lab.profile("cluster-pxc-%d" % i) for i in (1, 2, 3)]

    @classmethod
    def tearDownClass(cls):
        try:
            cls.lab.api("/api/editor/close", {"tab_id": TAB,
                                              "connection": conn_for(cls.pxc[1])})
        except Exception:
            pass

    def group_conn(self):
        return conn_for(self.pxc[0], GROUP)

    def read_group(self):
        return self.lab.api("/api/live/cluster", {"connection": self.group_conn()})

    # -- helpers --------------------------------------------------------------

    def _editor(self, sql, wait=30, **extra):
        payload = {"tab_id": TAB, "connection": conn_for(self.pxc[1]),
                   "sql": sql, "wait": wait}
        payload.update(extra)
        return self.lab.api("/api/editor/run", payload)

    def _write(self, sql):
        """One editor run with the review step, as the workspace sends it."""
        first = self._editor(sql, require_confirmation=True)
        if first.get("status") == "needs_confirmation":
            token = (first.get("confirmation") or {}).get("token")
            self.assertTrue(token, "no confirmation token issued for %s" % sql)
            return self._editor(sql, require_confirmation=True,
                                confirmed=True, confirm_token=token)
        return first

    def _show_value(self, source, name):
        """One SHOW GLOBAL VARIABLES/STATUS LIKE value, read on pxc-2 itself."""
        result = self._editor("SHOW GLOBAL %s LIKE '%s'" % (source, name), wait=15)
        if result.get("status") != "complete":
            raise LabError(redact(result.get("message") or result.get("error") or
                                  repr(sorted(result))[:200]))
        for entry in (result.get("run") or {}).get("results") or ():
            if entry.get("type") != "rows":
                continue
            names = [c.get("name") for c in entry.get("columns") or ()]
            for row in entry.get("rows") or ():
                row = dict(zip(names, row))
                if str(row.get("Variable_name") or "").lower() == name:
                    return row.get("Value")
        return None

    def _node2_state(self):
        """pxc-2's own wsrep_desync, pxc_maint_mode and state comment."""
        try:
            return {"desync": self._show_value("VARIABLES", "wsrep_desync"),
                    "maint": self._show_value("VARIABLES", "pxc_maint_mode"),
                    "state": self._show_value("STATUS", "wsrep_local_state_comment")}
        except LabError as exc:
            return {"error": redact(str(exc))}

    def _member(self, name):
        return member_named(self.read_group(), name)

    def _run(self, action, node):
        _reviewed, result = cluster_action(self.lab, self.group_conn(), action,
                                           node, self.pxc[1])
        return result

    # -- tests ------------------------------------------------------------------

    def test_01_group_saved(self):
        save_group(self.lab, GROUP, self.pxc)
        self.__class__.pxc = [self.lab.refresh(p) for p in self.pxc]
        self.assertTrue(all(p.get("group") == GROUP for p in self.pxc),
                        "group not saved on every PXC node")

    def test_02_desync_and_resync_on_the_peers_own_connection(self):
        node = self._member("pxc-2")
        actions = {a["id"]: a for a in node.get("actions") or ()}
        desync = actions.get("desync_node") or {}
        self.assertTrue(desync.get("enabled"), redact(desync.get("why_not") or "desync_node not offered"))
        self.assertEqual((desync.get("target") or {}).get("profile_id"), self.pxc[1]["id"],
                         "desync on pxc-2 does not route to cluster-pxc-2")
        self.addCleanup(self._ensure_resynced)
        result = self._run("desync_node", node)
        self.assertEqual(result.get("status"), "done", "desync not sent: %s" % result_summary(result))
        state = wait_for(self._node2_state,
                         until=lambda s: s.get("desync") == "ON",
                         timeout=60, what="pxc-2 wsrep_desync=ON")
        self.assertEqual(state.get("state"), "Donor/Desynced",
                         "pxc-2 desynced but its own state comment is %r" % state.get("state"))
        node = self._member("pxc-2")
        result = self._run("resync_node", node)
        self.assertEqual(result.get("status"), "done", "resync not sent: %s" % result_summary(result))
        wait_for(self._node2_state,
                 until=lambda s: s.get("desync") == "OFF" and s.get("state") == "Synced",
                 timeout=90, what="pxc-2 back to Synced with wsrep_desync OFF")

    def test_03_maintenance_on_and_off(self):
        original = self._show_value("VARIABLES", "pxc_maint_transition_period")
        self.assertTrue(original and original.isdigit(),
                        "pxc_maint_transition_period unreadable on pxc-2: %r" % original)
        lowered = self._write("SET GLOBAL pxc_maint_transition_period=2")
        self.assertEqual(lowered.get("status"), "complete",
                         "lowering pxc_maint_transition_period failed: %s"
                         % redact(lowered.get("message") or lowered.get("status")))
        try:
            node = self._member("pxc-2")
            actions = {a["id"]: a for a in node.get("actions") or ()}
            maint_on = actions.get("maint_on") or {}
            self.assertTrue(maint_on.get("enabled"),
                            redact(maint_on.get("why_not") or "maint_on not offered"))
            self.assertEqual((maint_on.get("target") or {}).get("profile_id"), self.pxc[1]["id"],
                             "maint_on on pxc-2 does not route to cluster-pxc-2")
            result = self._run("maint_on", node)
            self.assertEqual(result.get("status"), "done",
                             "maint_on not sent: %s" % result_summary(result))
            wait_for(self._node2_state,
                     until=lambda s: s.get("maint") == "MAINTENANCE",
                     timeout=60, what="pxc-2 pxc_maint_mode=MAINTENANCE")
            node = self._member("pxc-2")
            result = self._run("maint_off", node)
            self.assertEqual(result.get("status"), "done",
                             "maint_off not sent: %s" % result_summary(result))
            wait_for(self._node2_state,
                     until=lambda s: s.get("maint") == "DISABLED",
                     timeout=60, what="pxc-2 pxc_maint_mode=DISABLED")
        finally:
            self._restore_maintenance(original)

    # -- cleanup ----------------------------------------------------------------

    def _restore_maintenance(self, original):
        try:
            state = self._node2_state()
        except Exception:  # noqa: BLE001 - unreadable: restore anyway
            state = {}
        try:
            if state.get("maint") not in (None, "DISABLED"):
                self._run("maint_off", self._member("pxc-2"))
                wait_for(self._node2_state,
                         until=lambda s: s.get("maint") == "DISABLED",
                         timeout=60, what="pxc-2 pxc_maint_mode back to DISABLED")
        finally:
            restored = self._write("SET GLOBAL pxc_maint_transition_period=%s" % original)
            if restored.get("status") != "complete":
                raise LabError("pxc_maint_transition_period restore failed: %s"
                               % redact(restored.get("message") or restored.get("status")))

    def _ensure_resynced(self):
        try:
            state = self._node2_state()
        except Exception:  # noqa: BLE001 - unreadable: try the resync anyway
            state = {}
        if state.get("desync") == "OFF":
            return
        try:
            self._run("resync_node", self._member("pxc-2"))
        except Exception as exc:  # noqa: BLE001 - already resynced is the goal
            if "wsrep_desync is not ON" in str(exc):
                return
            raise
        wait_for(self._node2_state,
                 until=lambda s: s.get("desync") == "OFF",
                 timeout=90, what="pxc-2 resync to take effect")


if __name__ == "__main__":
    unittest.main()
