"""Live suite: the Galera peer read, health window and configuration findings on mf-galera.

Covers on the three-node MariaDB Galera lab (saved connections
cluster-galera-1..3):
- POST /api/live/cluster/peers on a healthy Group connection returns one row
  per saved connection in group order: the active member skipped_active, the
  other two read, each node_uuid equal to that node's own wsrep_gcomm_uuid
  (read directly over the node's own connection), member_key matching the
  Cluster report member for that UUID, last_committed an integer, and no
  problem finding,
- the same endpoint refuses a connection outside a connection group before
  any peer login,
- with galera-3 stopped its row is failed with a message and no member
  mapping while the others still read; the node is recovered in the same
  test,
- SET GLOBAL wsrep_desync=ON on galera-2 through its own connection shows up
  in its peer row (desync true, state Donor/Desynced) and is reset,
- POST /api/live/cluster/window on the active node answers galera-window-1.0
  with rates and supersedes, and available false on an InnoDB Cluster node
  when the ic lab is part of the run (the whole check skips when the window
  endpoint is not in this build),
- SET GLOBAL binlog_format='MIXED' on the active node raises the Cluster
  report's binlog_format configuration finding until the value is restored.

Every mutation is restored even on failure; every wait has a timeout.
Run: scripts/live-tests.sh galera   (or MYFLAMES_LIVE_LABS=1 with the lab up)
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _lab import (Lab, LabError, check_lab, conn_for, lane_labs, make_home,  # noqa: E402
                  matrix, redact, require_live, save_group, wait_for)

LAB = "galera"
GROUP = "GAL-peers-lab"
KIND = "galera"
PROFILES = tuple("cluster-galera-%d" % i for i in (1, 2, 3))
NODES = tuple("galera-%d" % i for i in (1, 2, 3))
TAB = "galera-peers"


def setUpModule():
    require_live()


class GaleraPeersReadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        check_lab(LAB)
        cls.home = make_home(LAB)
        cls.lab = Lab()
        cls.nodes = [cls.lab.profile(name) for name in PROFILES]
        save_group(cls.lab, GROUP, cls.nodes)
        cls.nodes = [cls.lab.refresh(p) for p in cls.nodes]
        cls.tabs = {}

    @classmethod
    def tearDownClass(cls):
        for tab, profile in (getattr(cls, "tabs", None) or {}).items():
            try:
                cls.lab.api("/api/editor/close", {"tab_id": tab,
                                                  "connection": conn_for(profile)})
            except Exception:
                pass

    # -- helpers --------------------------------------------------------------

    def _tab(self, index):
        return "%s-%d" % (TAB, index)

    def group_conn(self):
        return conn_for(self.nodes[0], GROUP)

    def read_peers(self):
        return self.lab.api("/api/live/cluster/peers", {"connection": self.group_conn()})

    def read_cluster(self):
        return self.lab.api("/api/live/cluster", {"connection": self.group_conn()})

    def _peers_or_none(self):
        try:
            return self.read_peers()
        except LabError:
            return None

    def _peer_row(self, node):
        report = self._peers_or_none()
        for peer in (report or {}).get("peers") or ():
            if peer.get("profile_id") == node["id"]:
                return peer
        return None

    def _editor(self, profile, sql, tab, wait=30, **extra):
        payload = {"tab_id": tab, "connection": conn_for(profile),
                   "sql": sql, "wait": wait}
        payload.update(extra)
        self.__class__.tabs.setdefault(tab, profile)
        return self.lab.api("/api/editor/run", payload)

    def _write(self, profile, sql, tab):
        """One editor run with the review step, as the workspace sends it."""
        first = self._editor(profile, sql, tab, require_confirmation=True)
        if first.get("status") == "needs_confirmation":
            token = (first.get("confirmation") or {}).get("token")
            self.assertTrue(token, "no confirmation token issued for %s" % sql)
            return self._editor(profile, sql, tab, require_confirmation=True,
                                confirmed=True, confirm_token=token)
        return first

    def _show_value(self, profile, tab, source, name):
        """One SHOW GLOBAL VARIABLES/STATUS LIKE value, read on that node."""
        result = self._editor(profile, "SHOW GLOBAL %s LIKE '%s'" % (source, name),
                              tab, wait=15)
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

    def _member_synced(self, node):
        # Read the node's own report: on MariaDB the active node's report has
        # no state for other members (wsrep_cluster_members carries none), so
        # only the recovered node's own local member state is reliable.
        def check():
            try:
                report = self.lab.api("/api/live/cluster",
                                      {"connection": conn_for(node, GROUP)})
            except LabError:
                return False
            local = next((m for m in report.get("members") or () if m.get("local")), {})
            return local.get("state") == "Synced"
        return check

    def _window(self, connection, interval_s=2):
        try:
            return self.lab.api("/api/live/cluster/window",
                                {"connection": connection, "interval_s": interval_s})
        except LabError as exc:
            if ("Unknown API endpoint" in str(exc) or
                    "Unknown workspace operation" in str(exc)):
                self.skipTest("window endpoint not in this build")
            raise

    def _binlog_findings(self):
        report = self.lab.api("/api/live/cluster", {"connection": conn_for(self.nodes[0])})
        return [f for f in report.get("findings") or ()
                if f.get("setting") == "binlog_format"]

    # -- tests ------------------------------------------------------------------

    def test_01_healthy_group_reads_every_saved_member(self):
        self.assertTrue(all(p.get("group") == GROUP for p in self.nodes),
                        "group not saved on every node")
        report = self.read_peers()
        self.assertEqual(report.get("schema"), "galera-peers-1.0")
        self.assertIs(report.get("available"), True, redact(report.get("message")))
        self.assertEqual(report.get("kind"), KIND)
        self.assertEqual(report.get("active_profile_id"), self.nodes[0]["id"])
        peers = report.get("peers") or ()
        self.assertEqual([p.get("profile_id") for p in peers],
                         [node["id"] for node in self.nodes])
        cluster = self.read_cluster()
        by_uuid = {}
        for member in cluster.get("members") or ():
            if member.get("uuid"):
                by_uuid[str(member["uuid"]).lower()] = member
        for index, (peer, node) in enumerate(zip(peers, self.nodes)):
            with self.subTest(profile=node["name"]):
                expected = "skipped_active" if index == 0 else "read"
                self.assertEqual(peer.get("outcome"), expected,
                                 redact(peer.get("message")))
                own = self._show_value(node, self._tab(index), "STATUS", "wsrep_gcomm_uuid")
                self.assertTrue(own, "no wsrep_gcomm_uuid on %s" % node["name"])
                self.assertEqual(peer.get("node_uuid"), own.lower())
                member = by_uuid.get(own.lower())
                self.assertIsNotNone(member, "no Cluster report member for %s" % own)
                self.assertEqual(peer.get("member_key"), member.get("key"))
                committed = peer.get("last_committed")
                self.assertTrue(isinstance(committed, int) and not isinstance(committed, bool),
                                "last_committed is %r" % (committed,))
                for finding in peer.get("findings") or ():
                    self.assertNotEqual(finding.get("status"), "problem",
                                        redact(finding.get("text")))
        for finding in report.get("findings") or ():
            self.assertNotEqual(finding.get("status"), "problem",
                                redact(finding.get("text")))

    def test_02_outside_a_group_connection_is_refused(self):
        # The refusal happens before any peer login (ui.py checks the group
        # first), so the response is the whole assertion.
        with self.assertRaises(LabError) as caught:
            self.lab.api("/api/live/cluster/peers",
                         {"connection": conn_for(self.nodes[0])})
        self.assertIn("outside the current connection group", str(caught.exception))

    def test_03_stopped_node_fails_without_member_mapping(self):
        node, name = self.nodes[2], NODES[2]
        matrix("fail", name)
        try:
            report = wait_for(self._peers_or_none, until=bool, timeout=120,
                              what="peer read after %s stopped" % name)
            peers = {p.get("profile_id"): p for p in report.get("peers") or ()}
            down = peers.get(node["id"])
            self.assertIsNotNone(down, "no peer row for stopped %s" % node["name"])
            self.assertEqual(down.get("outcome"), "failed", redact(down.get("message")))
            self.assertTrue(down.get("message"), "the failed row has no message")
            self.assertIsNone(down.get("member_key"))
            self.assertIsNone(down.get("node_uuid"))
            for index, other in enumerate(self.nodes[:2]):
                with self.subTest(profile=other["name"]):
                    self.assertEqual(peers[other["id"]].get("outcome"),
                                     "skipped_active" if index == 0 else "read",
                                     redact(peers[other["id"]].get("message")))
        finally:
            matrix("recover", name)
            wait_for(self._member_synced(node), until=bool, timeout=300,
                     what="%s back to Synced" % name)

    def test_04_desync_shows_in_the_peer_row(self):
        node, tab = self.nodes[1], self._tab(1)
        result = self._write(node, "SET GLOBAL wsrep_desync=ON", tab)
        self.assertEqual(result.get("status"), "complete",
                         "desync not set: %s"
                         % redact(result.get("message") or result.get("status")))
        try:
            peer = wait_for(lambda: self._peer_row(node),
                            until=lambda row: row is not None and row.get("desync") is True
                            and row.get("state") == "Donor/Desynced",
                            timeout=90, interval=5,
                            what="peer row of %s to show the desync" % node["name"])
            self.assertEqual(peer.get("outcome"), "read", redact(peer.get("message")))
        finally:
            restored = self._write(node, "SET GLOBAL wsrep_desync=OFF", tab)
            self.assertEqual(restored.get("status"), "complete",
                             "wsrep_desync reset failed: %s"
                             % redact(restored.get("message") or restored.get("status")))

            def reset_seen():
                try:
                    desync = self._show_value(node, tab, "VARIABLES", "wsrep_desync")
                    state = self._show_value(node, tab, "STATUS", "wsrep_local_state_comment")
                except LabError:
                    return False
                return desync == "OFF" and state == "Synced"
            wait_for(reset_seen, until=bool, timeout=90,
                     what="%s back to Synced with wsrep_desync OFF" % node["name"])

    def test_05_health_window_on_the_active_node(self):
        result = self._window(conn_for(self.nodes[0]), interval_s=2)
        self.assertIs(result.get("available"), True, redact(result.get("message")))
        self.assertEqual(result.get("schema"), "galera-window-1.0")
        self.assertEqual(result.get("supersedes"), ["flow_control", "cert_failures"])
        interval = result.get("interval_s")
        self.assertIsNotNone(interval, "no interval_s in the window report")
        self.assertGreaterEqual(interval, 1.5)
        self.assertLessEqual(interval, 15.0)
        rates = result.get("rates")
        self.assertIsInstance(rates, dict)
        for key in ("last_committed", "flow_control_paused"):
            self.assertIn(key, rates)
        # An InnoDB Cluster node is not a Galera node: the window is unavailable.
        labs = lane_labs()
        if labs and "ic" not in labs:
            self.skipTest("the ic lab is not part of this lane's labs")
        try:
            ic = self.lab.profile("cluster-ic-1")
        except LabError:
            self.skipTest("cluster-ic-1 has no saved connection in this home")
        other = self._window(conn_for(ic), interval_s=1)
        self.assertIs(other.get("available"), False)
        self.assertTrue(other.get("message"), "no message with available false")

    def test_06_binlog_format_finding_appears_and_clears(self):
        node, tab = self.nodes[0], self._tab(0)
        original = self._show_value(node, tab, "VARIABLES", "binlog_format")
        self.assertTrue(original, "binlog_format unreadable on %s" % node["name"])
        try:
            # The runtime guard on binlog_format checks the session's wsrep_on:
            # changing the global value needs a session with wsrep_on OFF.
            off = self._write(node, "SET SESSION wsrep_on=OFF", tab)
            result = off
            if off.get("status") == "complete":
                result = self._write(node, "SET GLOBAL binlog_format='MIXED'", tab)
            if result.get("status") != "complete":
                message = redact(result.get("message") or result.get("error") or
                                 result.get("status"))
                self.assertTrue(message, "the refusal was not reported")
                self.skipTest("the server refused SET GLOBAL binlog_format='MIXED' "
                              "(for example PXC with pxc_strict_mode ENFORCING): %s" % message)
            findings = self._binlog_findings()
            self.assertTrue(findings,
                            "no Cluster report finding with setting binlog_format "
                            "(finding ids: %s)"
                            % ", ".join(f.get("id") or "?"
                                        for f in self.read_cluster().get("findings") or ()))
            self.assertEqual(findings[0].get("id"), "binlog_format")
            self.assertEqual(findings[0].get("status"), "problem")
        finally:
            restored = self._write(node, "SET GLOBAL binlog_format='%s'" % original, tab)
            self.assertEqual(restored.get("status"), "complete",
                             "binlog_format restore failed: %s"
                             % redact(restored.get("message") or restored.get("status")))
            on = self._write(node, "SET SESSION wsrep_on=ON", tab)
            self.assertEqual(on.get("status"), "complete",
                             "session wsrep_on restore failed: %s"
                             % redact(on.get("message") or on.get("status")))
        self.assertFalse(self._binlog_findings(),
                         "the binlog_format finding is still present after the restore")


if __name__ == "__main__":
    unittest.main()
