"""Live suite: InnoDB Cluster group connection routing on the mf-ic lab.

Ported from the ad-hoc live_group_routing.py and live_group_router.py checks.
Covers: the group is saved, each member's Cluster read records its own
identity, Stop and Start Group Replication on mf-ic-2 route through that
member's own saved connection, two saved connections claiming one member
fail closed, a single (ungrouped) connection through MySQL Router refuses
member actions, and a single connection to a secondary passes the Router check
and same-packet guard for Stop and Start Group Replication. Server state is
restored (Start after Stop) also on failure.

Run: scripts/live-tests.sh ic   (or MYFLAMES_LIVE_LABS=1 with the lab up)
"""
import os
import sys
import unittest
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _lab import (Lab, LabError, check_lab, cluster_action, conn_for,  # noqa: E402
                  make_home, member_named, redact, require_live,
                  result_summary, save_group, wait_for)

GROUP = "IC-lab"


def setUpModule():
    require_live()


class GroupRoutingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        check_lab("ic")
        cls.home = make_home("ic")
        cls.lab = Lab()
        cls.ic = [cls.lab.profile("cluster-ic-%d" % i) for i in (1, 2, 3)]

    def group_conn(self):
        return conn_for(self.ic[0], GROUP)

    def read_group(self):
        return self.lab.api("/api/live/cluster", {"connection": self.group_conn()})

    def state_of(self, needle):
        return member_named(self.read_group(), needle).get("state")

    def test_01_group_saved(self):
        save_group(self.lab, GROUP, self.ic)
        self.ic = [self.lab.refresh(p) for p in self.ic]
        self.assertTrue(all(p.get("group") == GROUP for p in self.ic),
                        "group not saved on every member")

    def test_02_identities_recorded(self):
        for profile in self.ic:
            with self.subTest(profile=profile["name"]):
                report = self.lab.api("/api/live/cluster", {"connection": conn_for(profile)})
                local = next((m for m in report.get("members") or () if m.get("local")), {})
                recorded = self.lab.identity(profile)
                self.assertTrue(recorded, "no identity recorded for %s" % profile["name"])
                self.assertEqual(recorded, local.get("uuid"),
                                 "recorded identity is not the local member %s" % local.get("name"))

    def test_03_stop_and_start_member_routes_through_its_own_connection(self):
        report = self.read_group()
        m2 = member_named(report, "mf-ic-2")
        stop = {a["id"]: a for a in m2.get("actions") or ()}.get("stop_member") or {}
        self.assertTrue(stop.get("enabled"), redact(stop.get("why_not") or "stop_member not offered"))
        self.assertEqual((stop.get("target") or {}).get("profile_id"), self.ic[1]["id"],
                         "stop on mf-ic-2 does not route to cluster-ic-2")
        # Restore even when a later assertion fails: mf-ic-2 rejoins the group.
        self.addCleanup(self._ensure_member_2_online)
        _reviewed, result = cluster_action(self.lab, self.group_conn(), "stop_member", m2, self.ic[1])
        self.assertTrue(result.get("status") in ("done", "sent", "ok") or result.get("ok") is True,
                        "stop not sent: %s" % result_summary(result))
        wait_for(lambda: self.state_of("mf-ic-2"), until=lambda s: s != "ONLINE",
                 timeout=90, what="mf-ic-2 to leave the group")
        m2 = member_named(self.read_group(), "mf-ic-2")
        _reviewed, result = cluster_action(self.lab, self.group_conn(), "start_member", m2, self.ic[1])
        self.assertTrue(result.get("status") in ("done", "sent", "ok") or result.get("ok") is True,
                        "start not sent: %s" % result_summary(result))
        self._ensure_member_2_online()

    def _ensure_member_2_online(self):
        state = self.state_of("mf-ic-2")
        if state == "ONLINE":
            return
        m2 = member_named(self.read_group(), "mf-ic-2")
        start = {a["id"]: a for a in m2.get("actions") or ()}.get("start_member") or {}
        if start.get("enabled"):
            cluster_action(self.lab, self.group_conn(), "start_member", m2, self.ic[1])
        wait_for(lambda: self.state_of("mf-ic-2"), until=lambda s: s == "ONLINE",
                 timeout=150, interval=4, what="mf-ic-2 back ONLINE")

    def test_04_router_evidence_invalidates_identity_and_routes_primary_to_self(self):
        router = self.lab.profile("cluster-ic-router-rw")
        save_group(self.lab, GROUP, self.ic + [router], previous_name=GROUP)
        self.addCleanup(save_group, self.lab, GROUP, self.ic, GROUP)
        report = self.read_group()
        m1 = member_named(report, "mf-ic-1")
        stop = {a["id"]: a for a in m1.get("actions") or ()}.get("stop_member") or {}
        self.assertTrue(stop.get("enabled"), redact(stop.get("why_not") or "stop_member not offered"))
        self.assertEqual((stop.get("target") or {}).get("profile_id"), self.ic[0]["id"],
                         "primary stop does not route to cluster-ic-1")
        self.assertIsNone(self.lab.identity(router),
                          "Router-routed read retained a server_uuid topology identity")

        # When Router evidence is unknown, two profiles can still claim this
        # member and fail closed. This lab has positive Router evidence, so it
        # does not simulate the unknown-evidence case.
        m3 = member_named(report, "mf-ic-3")
        stop3 = {a["id"]: a for a in m3.get("actions") or ()}.get("stop_member") or {}
        self.assertTrue(stop3.get("enabled"), redact(stop3.get("why_not") or "stop_member not offered"))
        self.assertEqual((stop3.get("target") or {}).get("profile_id"), self.ic[2]["id"],
                         "a secondary's action no longer routes to its own connection")
        with self.assertRaises(LabError, msg="a plan was issued through MySQL Router") as caught:
            self.lab.api("/api/live/cluster/plan", {
                "connection": self.group_conn(), "action": "stop_member",
                "member_key": m1["key"], "target_profile_id": router["id"]})
        refusal = str(caught.exception).lower()
        self.assertTrue("router" in refusal or "saved connection" in refusal,
                        "unexpected refusal: %s" % redact(str(caught.exception)))

    def _local_member(self, profile):
        report = self.lab.api("/api/live/cluster", {"connection": conn_for(profile)})
        self.assertTrue(report.get("available"), redact(report.get("message")))
        local = next((m for m in report.get("members") or () if m.get("local")), None)
        self.assertIsNotNone(local, "no local member in Cluster report for %s" % profile["name"])
        return report, local

    def _local_state(self, profile):
        report = self.lab.api("/api/live/cluster", {"connection": conn_for(profile)})
        local = next((m for m in report.get("members") or () if m.get("local")), {})
        return local.get("state")

    def _member_state_on(self, observer_profile, needle):
        report = self.lab.api("/api/live/cluster", {"connection": conn_for(observer_profile)})
        return member_named(report, needle).get("state")

    def _single_cluster_action(self, profile, action, member):
        """Plan and run a reviewed Cluster action on an ungrouped single connection."""
        conn = conn_for(profile)
        plan = self.lab.api("/api/live/cluster/plan", {
            "connection": conn, "action": action, "member_key": member["key"]})
        reviewed = plan.get("plan") or plan
        token = plan.get("review_token") or reviewed.get("review_token")
        self.assertTrue(token, "no review token issued for %s on %s" % (action, profile["name"]))
        result = self.lab.api("/api/live/cluster/action", {
            "connection": conn, "plan": reviewed, "review_token": token,
            "typed": reviewed.get("typed_guard") or "", "confirmed": True,
            "progress_id": "live-ic-single-%s" % uuid.uuid4().hex[:12]})
        return reviewed, result

    def _ensure_member_3_online(self):
        state = self._local_state(self.ic[2])
        if state != "ONLINE":
            _, local = self._local_member(self.ic[2])
            start = {a["id"]: a for a in local.get("actions") or ()}.get("start_member") or {}
            if start.get("enabled"):
                self._single_cluster_action(self.ic[2], "start_member", local)
            wait_for(lambda: self._local_state(self.ic[2]), until=lambda s: s == "ONLINE",
                     timeout=150, interval=4, what="mf-ic-3 local state back ONLINE")
        wait_for(lambda: self._member_state_on(self.ic[0], "mf-ic-3"), until=lambda s: s == "ONLINE",
                 timeout=150, interval=4, what="mf-ic-3 back ONLINE")

    def test_05_single_router_connection_refuses_member_action(self):
        router = self.lab.profile("cluster-ic-router-rw")
        router_conn = conn_for(router)
        before = self.lab.api("/api/live/cluster", {"connection": conn_for(self.ic[0])})
        before_states = {m["uuid"]: (m.get("state"), m.get("role"))
                         for m in before.get("members") or ()}

        report = self.lab.api("/api/live/cluster", {"connection": router_conn})
        self.assertTrue(report.get("available"), redact(report.get("message")))
        offered = [
            (member, action)
            for member in report.get("members") or ()
            for action in member.get("actions") or ()
            if action.get("scope") == "member" and action.get("enabled")
        ]
        self.assertTrue(offered, "no enabled member action offered on %s" % router["name"])
        member, action = next(
            ((m, a) for m, a in offered if a.get("id") == "stop_member"),
            offered[0],
        )
        with self.assertRaises(LabError, msg="a plan was issued through MySQL Router") as caught:
            self.lab.api("/api/live/cluster/plan", {
                "connection": router_conn, "action": action["id"], "member_key": member["key"]})
        self.assertIn("goes through MySQL Router", str(caught.exception))

        after = self.lab.api("/api/live/cluster", {"connection": conn_for(self.ic[0])})
        after_states = {m["uuid"]: (m.get("state"), m.get("role"))
                        for m in after.get("members") or ()}
        self.assertEqual(after_states, before_states,
                         "member states changed after refused MySQL Router plan")

    def test_06_single_secondary_stop_and_start_passes_guards(self):
        _report, local = self._local_member(self.ic[2])
        self.assertEqual(local.get("role"), "SECONDARY",
                         "expected %s to be SECONDARY, got %r" % (self.ic[2]["name"], local.get("role")))
        self.assertEqual(local.get("state"), "ONLINE",
                         "expected %s to be ONLINE, got %r" % (self.ic[2]["name"], local.get("state")))
        actions = {a["id"]: a for a in local.get("actions") or ()}
        stop = actions.get("stop_member") or {}
        self.assertTrue(stop.get("enabled"), redact(stop.get("why_not") or "stop_member not offered"))
        self.assertTrue((stop.get("target") or {}).get("self"), "stop_member target is not self")
        self.assertNotIn("profile_id", stop.get("target") or {},
                         "single-connection target carried profile_id")

        self.addCleanup(self._ensure_member_3_online)
        _reviewed, stop_result = self._single_cluster_action(self.ic[2], "stop_member", local)
        self.assertEqual(stop_result.get("status"), "done",
                         "stop_member did not finish done: %s" % result_summary(stop_result))
        wait_for(lambda: self._local_state(self.ic[2]), until=lambda s: s != "ONLINE",
                 timeout=90, what="mf-ic-3 to leave the group")

        _report, local = self._local_member(self.ic[2])
        actions = {a["id"]: a for a in local.get("actions") or ()}
        start = actions.get("start_member") or {}
        self.assertTrue(start.get("enabled"), redact(start.get("why_not") or "start_member not offered"))
        _reviewed, start_result = self._single_cluster_action(self.ic[2], "start_member", local)
        self.assertEqual(start_result.get("status"), "done",
                         "start_member did not finish done: %s" % result_summary(start_result))
        self._ensure_member_3_online()
        self.assertEqual(self._local_state(self.ic[2]), "ONLINE")
        self.assertEqual(self._member_state_on(self.ic[0], "mf-ic-3"), "ONLINE")


if __name__ == "__main__":
    unittest.main()
