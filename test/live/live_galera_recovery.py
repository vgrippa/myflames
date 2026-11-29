"""Live suite: Galera Bootstrap after isolation and full-outage recovery advice.

On the mf-galera lab brought up with --ssh and --ssh-exec (the suite skips with
a clear reason when the sshd sidecar or exec profiles are missing), on a Group
connection over cluster-galera-1..3:

- test_01: crash galera-2 and galera-3 (docker kill -s KILL: no clean
  shutdown), wait until galera-1 reports a non-Primary component, review
  bootstrap_pc for galera-1: the plan carries the bootstrap guard warnings
  naming the two unread nodes and no refusal; execute with the typed name;
  galera-1 becomes Primary. Finally recover galera-2 and galera-3 and wait for
  3 Synced.

- test_02: crash all three nodes. Before the crash, each node's own
  connection reads its effective wsrep_cluster_address through the query
  editor, and the install evidence attests the startup configuration
  (no persistent --wsrep-new-cluster, the address read). Link each node's
  SSH sidecar profile
  (cluster-galera-N-ssh) through /node with sftp_state_dir /data and collect:
  every node's evidence comes from grastate.dat over SFTP with seqno -1 and
  the plan refuses with the node needs. Set the galera_host_commands
  preference to ssh_after_review, then recover each node's position with the
  recovery row (mariadbd --wsrep-recover) run over SSH on its exec container,
  and read the plan's recommendation from the session after the runs.

Two product rules shape that second flow (myflames/cluster_recovery.py):
changing a node's SSH link bumps its galera_node revision, which every later
commands/review/run call checks against the session, so all /node links happen
before the last collect; and a collect rebuilds node evidence from disk
(preserving attestations and recovered positions only inside the run of a
bootstrap or start row), so the recommendation is read from the session after
the recover runs, not from a fresh collect that would read seqno -1 again.
Bootstrap and start rows are never run. Finally the lab is restored with
matrix recover per node (the most advanced recovered node first), never
down/up, and the preference returns to show.

Every wait has a timeout; lab passwords never print (redact()).
Run: scripts/live-tests.sh galera   (lab up with --ssh --ssh-exec)
"""
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _lab import (Lab, LabError, check_lab, conn_for, make_home, matrix,  # noqa: E402
                  redact, require_live, save_group, trust_ssh, wait_for)

LAB = "galera"
GROUP = "GAL-recovery-lab"
NODES = tuple("galera-%d" % i for i in (1, 2, 3))
RECOVERY = "/api/live/cluster/recovery/"
# The exec container's SSH login is the image's own server account mysql
# (cluster-matrix.sh exec-up), so the server binaries run as the owner of the
# datadir files with no sudo.
INSTALL = {"kind": "mysqld", "os_user": "mysql", "datadir": "/var/lib/mysql",
           "state_dir": "/var/lib/mysql", "config": {"defaults_file": None}}


def setUpModule():
    require_live()


class GaleraRecoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        check_lab(LAB)
        cls.home = make_home(LAB)
        cls.lab = Lab()
        cls.nodes = [cls.lab.profile("cluster-" + name) for name in NODES]
        save_group(cls.lab, GROUP, cls.nodes)
        cls.nodes = [cls.lab.refresh(p) for p in cls.nodes]
        try:
            cls.sshd = [cls.lab.ssh_connection("cluster-%s-ssh" % name) for name in NODES]
            cls.execs = [cls.lab.ssh_connection("cluster-%s-exec" % name) for name in NODES]
        except LabError as exc:
            raise unittest.SkipTest(
                "the galera lab was not brought up with --ssh and --ssh-exec "
                "(scripts/cluster-matrix.sh up galera --ssh --ssh-exec): %s" % exc)
        # The SFTP reads and host commands trust only reviewed host keys; the
        # sshd sidecars run from lab up, so their keys are trusted once here.
        for record in cls.sshd:
            trust_ssh(cls.lab, record)

    # -- helpers --------------------------------------------------------------

    def group_conn(self):
        return conn_for(self.nodes[0], GROUP)

    def read_group(self):
        return self.lab.api("/api/live/cluster", {"connection": self.group_conn()})

    def recovery(self, operation, payload):
        return self.lab.api(RECOVERY + operation, payload)

    def link_node(self, profile, ssh, state_dir):
        return self.recovery("node", {"connection": self.group_conn(),
                                      "profile_id": profile["id"],
                                      "ssh_connection_id": ssh["id"],
                                      "sftp_state_dir": state_dir, "sudo": False})

    def _component(self):
        try:
            return (self.read_group().get("cluster") or {}).get("component")
        except LabError:
            return None

    def _node_rows(self, report):
        return dict((row.get("profile_id"), row) for row in report.get("nodes") or ())

    def startup_address(self, profile):
        """This node's effective wsrep_cluster_address over its own connection."""
        try:
            result = self.lab.api("/api/editor/run", {
                "tab_id": "galera-recovery", "connection": conn_for(profile),
                "sql": "SHOW GLOBAL VARIABLES LIKE 'wsrep_cluster_address'", "wait": 15})
        finally:
            try:
                self.lab.api("/api/editor/close", {"tab_id": "galera-recovery",
                                                   "connection": conn_for(profile)})
            except LabError:
                pass
        self.assertEqual(result.get("status"), "complete",
                         "wsrep_cluster_address read on %s: %s"
                         % (profile["name"], redact(result.get("message") or result.get("error"))))
        for entry in (result.get("run") or {}).get("results") or ():
            if entry.get("type") != "rows":
                continue
            names = [c.get("name") for c in entry.get("columns") or ()]
            for row in entry.get("rows") or ():
                row = dict(zip(names, row))
                if str(row.get("Variable_name") or "").lower() == "wsrep_cluster_address":
                    value = row.get("Value")
                    self.assertIsInstance(value, str)
                    self.assertTrue(value.startswith("gcomm://"),
                                    "wsrep_cluster_address on %s is %r" % (profile["name"], value))
                    return value
        self.fail("no wsrep_cluster_address row on %s" % profile["name"])

    def wait_all_synced(self, timeout=300):
        """Every node's own report: local member Synced, cluster size 3."""
        def check():
            for profile in self.nodes:
                try:
                    report = self.lab.api("/api/live/cluster",
                                          {"connection": conn_for(profile)})
                except LabError:
                    return False
                local = next((m for m in report.get("members") or () if m.get("local")), {})
                if local.get("state") != "Synced":
                    return False
                if (report.get("cluster") or {}).get("size") != 3:
                    return False
            return True
        wait_for(check, until=bool, timeout=timeout, interval=5,
                 what="3 Synced galera nodes")

    # -- tests ------------------------------------------------------------------

    def test_01_bootstrap_after_isolation(self):
        local = next((m for m in self.read_group().get("members") or () if m.get("local")), None)
        self.assertIsNotNone(local, "no local member on galera-1")
        try:
            matrix("crash", "galera-2")
            matrix("crash", "galera-3")
            component = wait_for(self._component, until=lambda c: c == "non-Primary",
                                 timeout=180, interval=5,
                                 what="galera-1 to report a non-Primary component")
            self.assertEqual(component, "non-Primary")
            report = self.read_group()
            local = next((m for m in report.get("members") or () if m.get("local")), None)
            self.assertIsNotNone(local, "no local member on the isolated galera-1")
            plan = self.lab.api("/api/live/cluster/plan", {
                "connection": self.group_conn(), "action": "bootstrap_pc",
                "member_key": local["key"], "target_profile_id": self.nodes[0]["id"]})
            reviewed = plan.get("plan") or plan
            token = plan.get("review_token") or reviewed.get("review_token")
            warnings = json.dumps(reviewed.get("warnings") or [])
            # No refusal: the two crashed nodes are unread, so the guard warns
            # and names them instead of refusing.
            self.assertTrue(token, "bootstrap review was refused: %s" % redact(warnings))
            self.assertIn("galera-2", warnings,
                          "no guard warning naming galera-2: %s" % redact(warnings))
            self.assertIn("galera-3", warnings,
                          "no guard warning naming galera-3: %s" % redact(warnings))
            typed = reviewed.get("typed_guard") or ""
            self.assertIn("galera-1", typed, "typed guard is %r" % typed)
            result = self.lab.api("/api/live/cluster/action", {
                "connection": self.group_conn(), "plan": reviewed, "review_token": token,
                "target_profile_id": self.nodes[0]["id"], "typed": typed, "confirmed": True,
                "progress_id": "live-recovery-%d" % int(time.time() * 1000)})
            self.assertEqual(result.get("status"), "done",
                             "bootstrap not executed: %s"
                             % redact(result.get("message") or result.get("error")
                                      or result.get("status")))
            wait_for(self._component, until=lambda c: c == "Primary",
                     timeout=120, interval=5,
                     what="galera-1 to report a Primary component after bootstrap")
        finally:
            for name in ("galera-2", "galera-3"):
                matrix("recover", name)
            self.wait_all_synced()

    def test_02_full_outage_recovery_advice(self):
        # A healthy collect first: it records each node's installation identity
        # and proved gcomm UUID, which every later host command is bound to.
        report = self.recovery("collect", {"connection": self.group_conn()})
        session = report.get("session")
        self.assertTrue(session, "no recovery session in the collect response")
        for profile in self.nodes:
            # The facts SQL cannot see: installation kind, the operating-system
            # account and the verified standard defaults selection, plus the
            # attested effective startup configuration: the lab's normal start
            # does not persist --wsrep-new-cluster, and the address is this
            # node's own live wsrep_cluster_address, read before the crash.
            facts = dict(INSTALL, config={"defaults_file": None,
                                          "wsrep_new_cluster": False,
                                          "wsrep_cluster_address": self.startup_address(profile)})
            self.recovery("evidence", {"session": session, "node": profile["id"],
                                       "kind": "install", "facts": facts})
        crashed = False
        preference_set = False
        recovered = {}
        names = {}
        try:
            for name in NODES:
                matrix("crash", name)
            crashed = True
            for profile, ssh in zip(self.nodes, self.sshd):
                self.link_node(profile, ssh, "/data")
            report = self.recovery("collect", {"connection": self.group_conn(),
                                               "session": session})
            session = report["session"]
            self.assertEqual(report.get("schema"), "galera-recovery-1.0")
            plan = report.get("plan") or {}
            self.assertEqual(plan.get("decision"), "refuse",
                             "plan is %r" % redact(json.dumps(plan)[:400]))
            rows = self._node_rows(report)
            for profile in self.nodes:
                with self.subTest(node=profile["name"]):
                    row = rows.get(profile["id"])
                    self.assertIsNotNone(row, "no recovery row for %s" % profile["name"])
                    evidence = row.get("evidence") or {}
                    self.assertEqual(evidence.get("source"), "grastate",
                                     "evidence is %r" % redact(json.dumps(evidence)[:300]))
                    self.assertEqual(evidence.get("seqno"), "-1",
                                     "grastate seqno is %r after a crash" % evidence.get("seqno"))
                    self.assertIs(evidence.get("safe_to_bootstrap"), False)
                    self.assertTrue(row.get("needs"),
                                    "the refused plan lists no needs for %s" % row.get("name"))
            self.lab.api("/api/settings/ui", {"set": {"galera_host_commands": "ssh_after_review"}})
            preference_set = True
            # All SSH link changes precede the last collect: a link bumps the
            # node's revision, which commands/review/run check, and a collect
            # rebuilds the session's evidence from disk.
            for name in NODES:
                matrix("exec-up", name)
            for record in self.execs:
                trust_ssh(self.lab, record)
            for profile, record in zip(self.nodes, self.execs):
                self.link_node(profile, record, "/var/lib/mysql")
            report = self.recovery("collect", {"connection": self.group_conn(),
                                               "session": session})
            session = report["session"]
            for profile in self.nodes:
                self.recovery("evidence", {"session": session, "node": profile["id"],
                                           "kind": "stopped"})
                self.recovery("evidence", {"session": session, "node": profile["id"],
                                           "kind": "still_off"})
            # The inventory statement: the three saved nodes are the cluster.
            self.recovery("evidence", {"session": session, "node": self.nodes[0]["id"],
                                       "kind": "inventory_complete"})
            for profile in self.nodes:
                with self.subTest(node=profile["name"]):
                    commands = self.recovery("commands", {"session": session,
                                                          "node": profile["id"]})
                    offered = dict((row.get("id"), row) for row in commands.get("commands") or ())
                    row = offered.get("recover") or {}
                    self.assertTrue(row.get("runnable"),
                                    "recover row not runnable on %s: %s"
                                    % (profile["name"], redact(row.get("runnable_reason")
                                                               or row.get("needs")
                                                               or repr(sorted(offered)))))
                    review = self.recovery("review", {"session": session, "node": profile["id"],
                                                      "row_id": "recover"})
                    self.assertTrue(review.get("token"), "no review token for %s" % profile["name"])
                    self.assertTrue(review.get("typed"), "no typed name in the review")
                    result = self.recovery("run", {"session": session, "node": profile["id"],
                                                   "row_id": "recover", "token": review["token"],
                                                   "typed": review["typed"]})
                    self.assertEqual(result.get("outcome"), "ok",
                                     "recover run on %s: %s"
                                     % (profile["name"], redact(result.get("message")
                                                                or result.get("status"))))
                    self.assertEqual((result.get("result") or {}).get("exit_code"), 0)
                    row = self._node_rows(result.get("report") or {}).get(profile["id"])
                    self.assertIsNotNone(row, "no row for %s in the run report" % profile["name"])
                    names[profile["id"]] = row.get("name")
                    evidence = row.get("evidence") or {}
                    self.assertEqual(evidence.get("source"), "recovered",
                                     "evidence is %r" % redact(json.dumps(evidence)[:300]))
                    seqno = evidence.get("seqno")
                    self.assertTrue(isinstance(seqno, str) and seqno.lstrip("-").isdigit(),
                                    "no parsed position on %s: %r" % (profile["name"], seqno))
                    recovered[profile["id"]] = int(seqno)
                    report = result["report"]
            # The recommendation after the three recover runs: the node with
            # the highest recovered seqno (ties break by node name, as
            # galera_recovery.rank sorts the equally advanced).
            self.assertEqual(len(recovered), 3)
            highest = max(recovered.values())
            expected = min(names[pid] for pid, seqno in recovered.items() if seqno == highest)
            plan = (report.get("plan") or {})
            self.assertIn(plan.get("decision"), ("bootstrap", "restart_all"),
                          "plan is %r" % redact(json.dumps(plan)[:400]))
            self.assertEqual(plan.get("recommended"), expected,
                             "recommended %r, expected %r (recovered seqnos %s)"
                             % (plan.get("recommended"), expected,
                                dict((names[pid], seqno) for pid, seqno in recovered.items())))
        finally:
            for name in NODES:
                try:
                    matrix("exec-down", name)
                except LabError:
                    pass
            if preference_set:
                self.lab.api("/api/settings/ui", {"set": {"galera_host_commands": "show"}})
            if crashed:
                # Never down/up here: under the runner's shadow lab dir they
                # would record lab state in the throwaway dir. recover starts
                # each crashed node on its own data volume; with no peer
                # running the first recover brings the cluster up through
                # pick_bootstrap (grastate safe_to_bootstrap, else the highest
                # seqno InnoDB recovery reports), so the node with the highest
                # recovered seqno goes first and the rest join through IST or
                # SST (they report "already running" when the first recover
                # already started them).
                seqnos = dict((names.get(pid, pid), seq) for pid, seq in recovered.items())
                for name in sorted(NODES, key=lambda n: (-(seqnos.get(n, -1)), n)):
                    matrix("recover", name)
            self.wait_all_synced()


if __name__ == "__main__":
    unittest.main()
