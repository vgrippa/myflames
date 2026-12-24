"""Live suite: Percona XtraDB Cluster reads on the mf-pxc lab.

Mirrors live_galera.py for the PXC 8.4 cluster (cluster-pxc-1..3), read-only:
- the group is saved,
- each node's Cluster read reports kind pxc, size 3, this node local and the
  other two with their state from performance_schema.pxc_cluster_view,
- each node's wsrep gcomm UUID is recorded as its topology identity,
- the readiness endpoint reports galera_member for every node,
- the member action catalog lists the five Galera actions (Desync, Resync,
  Bootstrap, Start and End maintenance) with the expected enabled state on a
  healthy Synced node: Bootstrap disabled with its non-Primary reason.

The actions themselves run in live_pxc_actions.py; this suite only reads.

Run: scripts/live-tests.sh pxc   (or MYFLAMES_LIVE_LABS=1 with the lab up)
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _lab import (Lab, check_lab, conn_for, make_home,  # noqa: E402
                  redact, require_live, save_group)

GROUP = "PXC-lab"


def setUpModule():
    require_live()


class PxcClusterReadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        check_lab("pxc")
        cls.home = make_home("pxc")
        cls.lab = Lab()
        cls.pxc = [cls.lab.profile("cluster-pxc-%d" % i) for i in (1, 2, 3)]

    def test_01_group_saved(self):
        save_group(self.lab, GROUP, self.pxc)
        self.__class__.pxc = [self.lab.refresh(p) for p in self.pxc]
        self.assertTrue(all(p.get("group") == GROUP for p in self.pxc),
                        "group not saved on every PXC node")

    def test_02_cluster_read_reports_pxc_members(self):
        for profile in self.pxc:
            with self.subTest(profile=profile["name"]):
                report = self.lab.api("/api/live/cluster", {"connection": conn_for(profile)})
                self.assertEqual(report.get("kind"), "pxc",
                                 "kind is %r: %s" % (report.get("kind"), redact(report.get("message"))))
                self.assertEqual(report.get("status"), "ok",
                                 "status is %r: %s" % (report.get("status"), redact(report.get("message"))))
                self.assertEqual((report.get("cluster") or {}).get("size"), 3)
                members = report.get("members") or ()
                self.assertEqual(len(members), 3)
                local = [m for m in members if m.get("local")]
                self.assertEqual(len(local), 1, "expected exactly one local member")
                local = local[0]
                others = [m for m in members if not m.get("local")]
                self.assertEqual(len(others), 2)
                for member in others:
                    self.assertEqual((member.get("state"), member.get("pxc_status"),
                                      member.get("state_source"), member.get("status")),
                                     ("Synced", "SYNCED", "pxc_cluster_view", "ok"),
                                     "peer %s state is not from pxc_cluster_view" % member.get("name"))
                recorded = self.lab.identity(profile, "wsrep_node_uuid")
                self.assertTrue(recorded, "no wsrep identity recorded for %s" % profile["name"])
                self.assertEqual(recorded, local.get("uuid"),
                                 "recorded identity is not the local node %s" % local.get("name"))

    def test_03_readiness_reports_galera_member(self):
        for profile in self.pxc:
            with self.subTest(profile=profile["name"]):
                readiness = self.lab.api("/api/live/readiness", {"connection": conn_for(profile)})
                self.assertIs(readiness.get("galera_member"), True,
                              "galera_member is %r on %s"
                              % (readiness.get("galera_member"), profile["name"]))

    def test_04_pxc_member_action_catalog_on_a_synced_node(self):
        connection = conn_for(self.pxc[0], GROUP)
        report = self.lab.api("/api/live/cluster", {"connection": connection})
        self.assertEqual(report.get("kind"), "pxc",
                         "kind is %r: %s" % (report.get("kind"), redact(report.get("message"))))
        members = report.get("members") or ()
        self.assertEqual(len(members), 3, "expected all three PXC members")
        expected = {"desync_node", "resync_node", "bootstrap_pc", "maint_on", "maint_off"}
        for member in members:
            with self.subTest(member=member.get("name")):
                actions = {a.get("id"): a for a in member.get("actions") or ()}
                self.assertEqual(set(actions), expected,
                                 "member %s catalog is %s" % (member.get("name"), sorted(actions)))
                # Bootstrap needs a verified non-Primary component; a healthy
                # node is Primary, so it stays disabled with that reason.
                bootstrap = actions["bootstrap_pc"]
                self.assertFalse(bootstrap.get("enabled"), "bootstrap_pc enabled on a Primary component")
                self.assertIn("non-Primary", bootstrap.get("why_not") or "",
                              "bootstrap_pc why_not is %r" % bootstrap.get("why_not"))
        self.assertEqual(report.get("actions"), [], "PXC has no overview actions")
        # On the local member the catalog reflects the node's own healthy
        # Synced state: Desync and Start maintenance are offered, Resync and
        # End maintenance are not (wsrep_desync OFF, pxc_maint_mode DISABLED).
        local = [m for m in members if m.get("local")]
        self.assertEqual(len(local), 1, "expected exactly one local member")
        actions = {a.get("id"): a for a in local[0].get("actions") or ()}
        for action_id in ("desync_node", "maint_on"):
            self.assertTrue(actions[action_id].get("enabled"),
                            "%s not offered on the local Synced node: %s"
                            % (action_id, redact(actions[action_id].get("why_not"))))
        for action_id in ("resync_node", "maint_off"):
            self.assertFalse(actions[action_id].get("enabled"),
                             "%s enabled on a node with wsrep_desync OFF and pxc_maint_mode DISABLED"
                             % action_id)
            self.assertTrue(actions[action_id].get("why_not"),
                            "%s disabled without a reason" % action_id)
        # On a Group connection the peer members' local actions are offered for
        # review on the peer's own saved login (cluster.py: peer-local state is
        # not part of this node's report); Bootstrap keeps its real gate.
        for member in members:
            if member.get("local"):
                continue
            with self.subTest(member=member.get("name")):
                actions = {a.get("id"): a for a in member.get("actions") or ()}
                for action_id in ("desync_node", "resync_node", "maint_on", "maint_off"):
                    self.assertTrue(actions[action_id].get("enabled"),
                                    "%s not offered for peer %s: %s"
                                    % (action_id, member.get("name"),
                                       redact(actions[action_id].get("why_not"))))
        # Each read uses that node's own connection, so a peer's state cannot
        # stand in for the wsrep_desync value on another node.
        for profile in self.pxc:
            with self.subTest(profile=profile["name"]):
                own = self.lab.api("/api/live/cluster", {"connection": conn_for(profile)})
                self.assertEqual((own.get("galera") or {}).get("desync"), "OFF",
                                 "wsrep_desync changed on %s" % profile["name"])


if __name__ == "__main__":
    unittest.main()
