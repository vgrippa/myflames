"""Live suite: Recovery advisor run mode and effective-config checks on systemd hosts.

Tests the Recovery advisor HTTP endpoints against three Ubuntu 24.04 systemd
containers running MariaDB 10.11 Galera (scripts/galera-systemd-lab.sh,
127.0.0.1:22291-22293 SSH, 33291-33293 DB, unit mariadb.service):

- test_01_effective_config_and_run_mode_gates: verifies SQL-read provider
  facts (datadir, state_dir, pc.recovery, pc.ignore_sb, pc.ignore_quorum),
  effective-config refusals (wsrep_new_cluster=True, bootstrap addresses
  gcomm:// and gcomm://0.0.0.0, pc.ignore_sb=True, missing bootstrap_matches,
  alias unit mysql.service), Show-commands gate, sudo=False refusal for ops,
  nosudo SSH exit-1 error handling, and wrong-host SSH gcomm_uuid proof
  refusal before spawn.
- test_02_full_crash_recover_and_restart_all_over_ssh: crashes all three
  nodes (SIGKILL, preserving gvwstate.dat and grastate.dat seqno -1), collects
  over SFTP as ops (group mysql), recovers all three positions via
  `sudo -n -- mariadbd --wsrep-recover ...`, pre-reviews all three normal
  starts (`sudo -n -- systemctl start --no-block -- mariadb.service`), runs
  them sequentially without blocking, and waits for pc.recovery to bring all
  three nodes back to Primary/Synced.
- test_03_clean_shutdown_bootstrap_over_ssh: stops nodes 3, 2, then 1 cleanly
  (gvwstate.dat removed, node 1 safe_to_bootstrap: 1), checks pre-ack
  withholding, acknowledges shared history, reviews with the missing-view
  host-identity warning, runs `sudo -n -- galera_new_cluster` over SSH, and
  rejoins nodes 2 and 3 to 3/Primary/Synced.
- test_04_mixed_outage_safe_flag_edit_and_bootstrap_over_ssh: stops node 3
  cleanly and crashes nodes 1 and 2, recovers crashed positions over SSH,
  verifies bootstrap is withheld while safe_to_bootstrap is 0, edits
  safe_to_bootstrap: 1 on the selected node, re-collects and re-recovers,
  acknowledges and bootstraps via `sudo -n -- galera_new_cluster` over SSH,
  and rejoins the other two nodes to 3/Primary/Synced.

Run: scripts/live-tests.sh galera-systemd
(or MYFLAMES_LIVE_LABS=1 with scripts/galera-systemd-lab.sh up)
"""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lab  # noqa: E402
from _lab import REPO, redact, require_live, wait_for  # noqa: E402


NODES = (
    {"index": 1, "name": "mf-galera-sd-1", "ssh_port": 22291, "db_port": 33291},
    {"index": 2, "name": "mf-galera-sd-2", "ssh_port": 22292, "db_port": 33292},
    {"index": 3, "name": "mf-galera-sd-3", "ssh_port": 22293, "db_port": 33293},
)
CLUSTER_ADDRESS = "gcomm://mf-galera-sd-1,mf-galera-sd-2,mf-galera-sd-3"
GROUP = "GAL-systemd-recovery-lab"
RECOVERY = "/api/live/cluster/recovery/"
LAB_SCRIPT = os.path.join(REPO, "scripts", "galera-systemd-lab.sh")


def _lab_dir():
    return os.environ.get("GALERA_SYSTEMD_LAB") or os.path.join(REPO, "local", "galera-systemd-lab")


def _creds_path():
    return os.environ.get("GALERA_SYSTEMD_CREDS_FILE") or os.path.join(_lab_dir(), "credentials.env")


def _load_creds(path):
    values = {}
    with open(path, encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            values[key.strip()] = val.strip().strip("'\"")
    user = values.get("MF_GALERA_SD_USER") or ""
    password = values.get("MF_GALERA_SD_PASSWORD") or ""
    if not user or not password:
        raise ValueError("MF_GALERA_SD_USER or MF_GALERA_SD_PASSWORD missing in %s" % path)
    return user, password


def _check_tcp(port):
    sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    sock.close()


def _check_lab_up():
    lab_dir = _lab_dir()
    creds_path = _creds_path()
    key_path = os.path.join(lab_dir, "id_ed25519")
    if not os.path.isfile(creds_path):
        raise unittest.SkipTest(
            "galera systemd lab is not up (run: scripts/galera-systemd-lab.sh up): missing %s"
            % creds_path
        )
    if not os.path.isfile(key_path):
        raise unittest.SkipTest(
            "galera systemd lab is not up (run: scripts/galera-systemd-lab.sh up): missing %s"
            % key_path
        )
    try:
        user, password = _load_creds(creds_path)
    except (OSError, ValueError) as exc:
        raise unittest.SkipTest(
            "galera systemd lab credentials unavailable (run: scripts/galera-systemd-lab.sh up): %s"
            % exc
        )
    for node in NODES:
        for port in (node["ssh_port"], node["db_port"]):
            try:
                _check_tcp(port)
            except OSError as exc:
                raise unittest.SkipTest(
                    "galera systemd lab is not up (run: scripts/galera-systemd-lab.sh up): "
                    "127.0.0.1:%d unreachable (%s)" % (port, exc)
                )
    return key_path, user, password


def _lab_cmd(*args):
    proc = subprocess.run(
        ["bash", LAB_SCRIPT] + list(args),
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0:
        raise AssertionError(
            "galera-systemd-lab.sh %s failed (%d): %s"
            % (" ".join(args), proc.returncode, (proc.stderr or proc.stdout)[-400:])
        )
    return proc.stdout


def setUpModule():
    require_live()


class GaleraSystemdRecoveryLiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        require_live()
        cls.key_path, cls.db_user, cls.db_password = _check_lab_up()
        cls.home = tempfile.mkdtemp(prefix="mf-live-galera-sd-")
        cls.env = None
        cls.server = None
        cls.thread = None
        try:
            os.chmod(cls.home, 0o700)
            if os.path.realpath(cls.home) == _lab._REAL_HOME:
                raise AssertionError("refusing the real HOME as a throwaway test home")
            cls.env = mock.patch.dict(os.environ, {
                "HOME": cls.home,
                "USERPROFILE": cls.home,
                "MYFLAMES_SECRET_BACKEND": "vault",
                "MYFLAMES_SSH_HOME": cls.home,
            })
            cls.env.start()
            os.environ.pop("MYFLAMES_VAULT_PASSPHRASE", None)

            from myflames.ui import WorkspaceServer
            cls.server = WorkspaceServer(0)
            cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
            cls.thread.start()

            cls.profiles = []
            cls.ssh_ops = {}
            cls.ssh_nosudo = {}
            for node in NODES:
                name = node["name"]
                prof = cls._http_ok(cls.server, "/api/profiles/save", {
                    "id": None,
                    "value": {
                        "name": name,
                        "host": "127.0.0.1",
                        "port": node["db_port"],
                        "user": cls.db_user,
                        "ssl_mode": "PREFERRED",
                        "ssl_ca": "",
                        "type": "development",
                        "read_only": False,
                    },
                    "password": cls.db_password,
                    "remember_password": True,
                })
                cls.profiles.append(prof)
                cls.ssh_ops[name] = cls._save_ssh_and_trust(
                    cls.server, "sd-%s-ops" % name, "127.0.0.1", node["ssh_port"], "ops", cls.key_path
                )
                cls.ssh_nosudo[name] = cls._save_ssh_and_trust(
                    cls.server, "sd-%s-nosudo" % name, "127.0.0.1", node["ssh_port"], "nosudo", cls.key_path
                )

            cls._http_ok(cls.server, "/api/profiles/groups/save", {
                "name": GROUP,
                "profile_ids": [p["id"] for p in cls.profiles],
            })
            by_id = {p["id"]: p for p in cls.server.store.list("profile")}
            cls.profiles = [by_id[p["id"]] for p in cls.profiles]
        except BaseException:
            cls._cleanup_resources(cls.server, cls.thread, cls.env, cls.home)
            raise

    @classmethod
    def tearDownClass(cls):
        cls._cleanup_resources(
            getattr(cls, "server", None),
            getattr(cls, "thread", None),
            getattr(cls, "env", None),
            getattr(cls, "home", None),
        )

    @classmethod
    def _cleanup_resources(cls, server, thread, env, home):
        try:
            if server is not None:
                server.shutdown()
                server.server_close()
            if thread is not None:
                thread.join(timeout=5)
            try:
                from myflames import sftp_api
                sftp_api.close_sessions()
            except Exception:
                pass
        finally:
            if env is not None:
                env.stop()
            if home is not None:
                shutil.rmtree(home, ignore_errors=True)

    @classmethod
    def _redact(cls, text):
        text = redact(text)
        secret = getattr(cls, "db_password", "")
        if secret:
            text = str(text).replace(secret, "[redacted]")
        return text

    @classmethod
    def _http_post(cls, server, path, payload):
        conn = http.client.HTTPConnection(*server.server_address, timeout=180)
        try:
            conn.request(
                "POST",
                path,
                body=json.dumps(payload),
                headers={
                    "Content-Type": "application/json",
                    "X-Myflames-Token": server.token,
                    "Origin": server.origin,
                    "Cookie": server.cookie_name + "=" + server.session_secret,
                },
            )
            response = conn.getresponse()
            raw = response.read().decode("utf-8")
        finally:
            conn.close()
        if cls.db_password and cls.db_password in raw:
            raise AssertionError("%s leaked the database password in its response" % path)
        return response.status, json.loads(raw)

    @classmethod
    def _http_ok(cls, server, path, payload):
        status, body = cls._http_post(server, path, payload)
        if status != 200:
            raise AssertionError("%s returned %d: %s" % (path, status, cls._redact(body)))
        return body

    @classmethod
    def _save_ssh_and_trust(cls, server, name, host, port, user, key_path):
        saved = cls._http_ok(server, "/api/ssh/connections/save", {
            "connection": {
                "name": name,
                "host": host,
                "port": port,
                "user": user,
                "auth": "key",
                "key_path": key_path,
                "remote_dir": "",
                "local_dir": "",
            }
        })["connection"]
        scan = cls._http_ok(server, "/api/ssh/hostkey/scan", {"id": saved["id"]})
        if not scan.get("token") or not scan.get("keys"):
            raise AssertionError("hostkey scan failed for %s: %s" % (name, cls._redact(scan)))
        trusted = cls._http_ok(server, "/api/ssh/hostkey/trust", {"token": scan["token"]})
        if not trusted.get("trusted"):
            raise AssertionError("hostkey trust failed for %s: %s" % (name, cls._redact(trusted)))
        return saved

    def post(self, path, payload):
        return self._http_post(self.server, path, payload)

    def ok(self, path, payload):
        status, body = self.post(path, payload)
        self.assertEqual(status, 200, "%s: %s" % (path, self._redact(body)))
        return body

    def group_conn(self):
        p = self.profiles[0]
        return {
            "profile_id": p["id"],
            "group_name": GROUP,
            "host": p["host"],
            "port": p["port"],
            "user": p["user"],
            "ssl_mode": p["ssl_mode"],
            "ssl_ca": p.get("ssl_ca", ""),
            "type": p["type"],
            "read_only": p["read_only"],
            "name": p["name"],
        }

    def recovery(self, op, payload):
        return self.ok(RECOVERY + op, payload)

    def recovery_post(self, op, payload):
        return self.post(RECOVERY + op, payload)

    def set_host_mode(self, mode):
        self.ok("/api/settings/ui", {"set": {"galera_host_commands": mode}})

    def link_all_ops(self, sudo=True):
        for p in self.profiles:
            self.recovery("node", {
                "connection": self.group_conn(),
                "profile_id": p["id"],
                "ssh_connection_id": self.ssh_ops[p["name"]]["id"],
                "sftp_state_dir": "/var/lib/mysql",
                "sudo": sudo,
            })

    def install_facts(self, unit="mariadb.service", wsrep_new_cluster=False,
                      cluster_address=CLUSTER_ADDRESS, bootstrap_matches=True, extra_config=None):
        config = {
            "defaults_file": None,
            "wsrep_new_cluster": wsrep_new_cluster,
            "wsrep_cluster_address": cluster_address,
            "bootstrap_matches": bootstrap_matches,
        }
        if extra_config:
            config.update(extra_config)
        return {
            "kind": "systemd",
            "unit": unit,
            "os_user": "mysql",
            "datadir": "/var/lib/mysql",
            "state_dir": "/var/lib/mysql",
            "config": config,
        }

    def record_all_install(self, session, **kwargs):
        for p in self.profiles:
            self.recovery("evidence", {
                "session": session,
                "node": p["id"],
                "kind": "install",
                "facts": self.install_facts(**kwargs),
            })

    def _node_rows(self, report):
        return {row["profile_id"]: row for row in report.get("nodes") or ()}

    def wait_cluster_healthy(self, timeout=120):
        def check():
            proc = subprocess.run(
                ["bash", LAB_SCRIPT, "check"],
                cwd=REPO,
                capture_output=True,
                text=True,
                timeout=30,
            )
            return proc.returncode == 0
        wait_for(check, until=bool, timeout=timeout, interval=2, what="3 Synced systemd Galera nodes")

    def restore_cluster_if_needed(self):
        proc = subprocess.run(["bash", LAB_SCRIPT, "check"], cwd=REPO, capture_output=True, text=True, timeout=30)
        if proc.returncode == 0:
            return
        # Ensure all 3 are stopped, then bootstrap node 1 (forcing safe_to_bootstrap if needed) and join 2 and 3.
        for node in NODES:
            subprocess.run(["docker", "exec", node["name"], "systemctl", "stop", "mariadb.service"],
                           capture_output=True, timeout=30)
        subprocess.run(
            ["docker", "exec", "mf-galera-sd-1", "sh", "-c",
             "if [ -f /var/lib/mysql/grastate.dat ]; then sed -i 's/^safe_to_bootstrap:.*/safe_to_bootstrap: 1/' /var/lib/mysql/grastate.dat; fi"],
            capture_output=True, timeout=30,
        )
        _lab_cmd("bootstrap", "1")
        _lab_cmd("start", "2")
        _lab_cmd("start", "3")
        self.wait_cluster_healthy()

    # -- tests -----------------------------------------------------------------

    def test_01_effective_config_and_run_mode_gates(self):
        self.wait_cluster_healthy()
        try:
            self.set_host_mode("show")
            self.link_all_ops(sudo=True)
            rep = self.recovery("collect", {"connection": self.group_conn()})
            session = rep["session"]
            self.assertEqual(rep.get("schema"), "galera-recovery-1.0")
            self.assertEqual(rep.get("mode"), "show")
            rows = self._node_rows(rep)
            for p in self.profiles:
                row = rows[p["id"]]
                self.assertEqual(row["sql"], "read")
                self.assertIs(row["running"], True)
                self.assertTrue(row["evidence"]["gcomm_uuid"])
                cfg = row["install"]["config"]
                self.assertIs(cfg["pc.recovery"], True)
                self.assertIs(cfg["pc.ignore_sb"], False)
                self.assertIs(cfg["pc.ignore_quorum"], False)
                self.assertEqual(row["install"]["datadir"], "/var/lib/mysql")
                self.assertEqual(row["install"]["state_dir"], "/var/lib/mysql")

            # Invalid bootstrap addresses are rejected on install evidence save.
            for bad_addr in ("gcomm://", "gcomm://0.0.0.0", "gcomm://[::]"):
                with self.subTest(bad_addr=bad_addr):
                    status, body = self.recovery_post("evidence", {
                        "session": session,
                        "node": self.profiles[0]["id"],
                        "kind": "install",
                        "facts": self.install_facts(cluster_address=bad_addr),
                    })
                    self.assertEqual(status, 400, self._redact(body))

            self.record_all_install(session)

            # Crash all 3 nodes to test stopped-node effective-config and run-mode gates.
            _lab_cmd("crash", "all")
            rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            session = rep["session"]
            for p in self.profiles:
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "stopped"})
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "still_off"})
            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "inventory_complete"})

            # 1. Show commands mode refuses /review.
            status, body = self.recovery_post("review", {
                "session": session, "node": self.profiles[0]["id"], "row_id": "recover",
            })
            self.assertEqual(status, 400, self._redact(body))
            self.assertIn("Show commands", body.get("error") or "")

            # 2. Enable run mode; sudo=False with ops (not mysql) makes recover non-runnable.
            self.set_host_mode("ssh_after_review")
            self.link_all_ops(sudo=False)
            rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            session = rep["session"]
            for p in self.profiles:
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "stopped"})
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "still_off"})
            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "inventory_complete"})
            cmds = self.recovery("commands", {"session": session, "node": self.profiles[0]["id"]})
            rec_row = next(r for r in cmds["commands"] if r["id"] == "recover")
            self.assertIs(rec_row["runnable"], False)
            self.assertIn("--user=mysql", rec_row["runnable_reason"])

            # 3. nosudo user (in group mysql, not in sudoers) with sudo=True reads SFTP
            # files, passes host proof, runs over SSH and exits 1 (error, no position fabricated).
            self.recovery("node", {
                "connection": self.group_conn(),
                "profile_id": self.profiles[0]["id"],
                "ssh_connection_id": self.ssh_nosudo[self.profiles[0]["name"]]["id"],
                "sftp_state_dir": "/var/lib/mysql",
                "sudo": True,
            })
            rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            session = rep["session"]
            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "stopped"})
            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "still_off"})
            rev_nosudo = self.recovery("review", {
                "session": session, "node": self.profiles[0]["id"], "row_id": "recover",
            })
            res_nosudo = self.recovery("run", {
                "session": session, "node": self.profiles[0]["id"], "row_id": "recover",
                "token": rev_nosudo["token"], "typed": rev_nosudo["typed"],
            })
            self.assertEqual(res_nosudo["outcome"], "error", self._redact(res_nosudo))
            self.assertNotEqual(res_nosudo["result"]["exit_code"], 0)
            row0_after = self._node_rows(res_nosudo["report"])[self.profiles[0]["id"]]
            self.assertNotEqual(row0_after["evidence"]["source"], "recovered")

            # 4. Wrong-host proof: link node 1 to node 2's ops SSH -> gvwstate my_uuid mismatch refuses before spawn.
            self.recovery("node", {
                "connection": self.group_conn(),
                "profile_id": self.profiles[0]["id"],
                "ssh_connection_id": self.ssh_ops[self.profiles[1]["name"]]["id"],
                "sftp_state_dir": "/var/lib/mysql",
                "sudo": True,
            })
            rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            session = rep["session"]
            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "stopped"})
            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "still_off"})
            rev_wrong = self.recovery("review", {
                "session": session, "node": self.profiles[0]["id"], "row_id": "recover",
            })
            status, body = self.recovery_post("run", {
                "session": session, "node": self.profiles[0]["id"], "row_id": "recover",
                "token": rev_wrong["token"], "typed": rev_wrong["typed"],
            })
            self.assertEqual(status, 400, self._redact(body))
            self.assertIn("does not match", body.get("error") or "")

            # 5. Restore ops+sudo links, recover all 3, and check effective-config refusals.
            self.link_all_ops(sudo=True)
            rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            session = rep["session"]
            for p in self.profiles:
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "stopped"})
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "still_off"})
            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "inventory_complete"})
            for p in self.profiles:
                rev = self.recovery("review", {"session": session, "node": p["id"], "row_id": "recover"})
                res = self.recovery("run", {
                    "session": session, "node": p["id"], "row_id": "recover",
                    "token": rev["token"], "typed": rev["typed"],
                })
                self.assertEqual(res["outcome"], "ok", self._redact(res))

            # Persistent wsrep_new_cluster=True on node 3 must block restart_all and withhold start.
            self.recovery("evidence", {
                "session": session, "node": self.profiles[2]["id"], "kind": "install",
                "facts": self.install_facts(wsrep_new_cluster=True),
            })
            rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            session = rep["session"]
            for p in self.profiles:
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "stopped"})
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "still_off"})
            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "inventory_complete"})
            rev3 = self.recovery("review", {"session": session, "node": self.profiles[2]["id"], "row_id": "recover"})
            res3 = self.recovery("run", {
                "session": session, "node": self.profiles[2]["id"], "row_id": "recover",
                "token": rev3["token"], "typed": rev3["typed"],
            })
            self.assertEqual(res3["report"]["plan"]["decision"], "refuse")
            self.assertIn("persistent bootstrap", json.dumps(res3["report"]["plan"]["reasons"]).lower())
            cmds0 = self.recovery("commands", {"session": session, "node": self.profiles[0]["id"]})
            self.assertFalse(any(r["id"] == "start" for r in cmds0["commands"]))

            # pc.ignore_sb=True refuses ranking.
            self.recovery("evidence", {
                "session": session, "node": self.profiles[2]["id"], "kind": "install",
                "facts": self.install_facts(extra_config={"pc.ignore_sb": True}),
            })
            rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            self.assertEqual(rep["plan"]["decision"], "refuse")
            self.assertIn("pc.ignore_sb", json.dumps(rep["plan"]["reasons"]))
        finally:
            self.set_host_mode("show")
            self.restore_cluster_if_needed()

    def test_02_full_crash_recover_and_restart_all_over_ssh(self):
        self.wait_cluster_healthy()
        try:
            self.link_all_ops(sudo=True)
            rep = self.recovery("collect", {"connection": self.group_conn()})
            session = rep["session"]
            self.record_all_install(session)
            self.set_host_mode("ssh_after_review")

            _lab_cmd("crash", "all")
            rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            session = rep["session"]
            rows = self._node_rows(rep)
            for p in self.profiles:
                ev = rows[p["id"]]["evidence"]
                self.assertEqual(ev["source"], "grastate")
                self.assertEqual(ev["seqno"], "-1")
                self.assertIsNotNone(ev["view"], "gvwstate.dat must remain after SIGKILL on %s" % p["name"])
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "stopped"})
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "still_off"})
            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "inventory_complete"})

            for p in self.profiles:
                rev = self.recovery("review", {"session": session, "node": p["id"], "row_id": "recover"})
                self.assertEqual(rev["argv"][:4], ["sudo", "-n", "--", "mariadbd"])
                res = self.recovery("run", {
                    "session": session, "node": p["id"], "row_id": "recover",
                    "token": rev["token"], "typed": rev["typed"],
                })
                self.assertEqual(res["outcome"], "ok", self._redact(res))
                self.assertEqual(res["result"]["exit_code"], 0)
                nrow = self._node_rows(res["report"])[p["id"]]
                self.assertEqual(nrow["evidence"]["source"], "recovered")
                self.assertTrue(str(nrow["evidence"]["seqno"]).isdigit())
                rep = res["report"]

            self.assertEqual(rep["plan"]["decision"], "restart_all", self._redact(rep["plan"]))

            # Pre-review all three start rows up front, then run sequentially.
            reviews = {}
            for p in self.profiles:
                rev = self.recovery("review", {"session": session, "node": p["id"], "row_id": "start"})
                self.assertEqual(
                    rev["argv"],
                    ["sudo", "-n", "--", "systemctl", "start", "--no-block", "--", "mariadb.service"],
                )
                reviews[p["id"]] = rev

            for idx, p in enumerate(self.profiles):
                t0 = time.monotonic()
                res = self.recovery("run", {
                    "session": session, "node": p["id"], "row_id": "start",
                    "token": reviews[p["id"]]["token"], "typed": reviews[p["id"]]["typed"],
                })
                elapsed = time.monotonic() - t0
                self.assertEqual(res["outcome"], "ok", self._redact(res))
                self.assertEqual(res["result"]["exit_code"], 0)
                self.assertLess(elapsed, 30.0, "start on %s blocked for %.1fs" % (p["name"], elapsed))
                if idx == 0:
                    # Pause briefly so node 1 enters activating/non-primary before node 2 runs.
                    time.sleep(2)

            self.wait_cluster_healthy(timeout=90)
            final_rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            for row in final_rep["nodes"]:
                self.assertEqual(row["sql"], "read")
                self.assertEqual(row["evidence"]["cluster_status"], "Primary")
                self.assertEqual(row["evidence"]["local_state"], "Synced")

            audits = [r for r in self.server.store.audit_records() if r.get("operation") == "galera_host_command"]
            self.assertGreaterEqual(len(audits), 6)
            self.assertNotIn(self.db_password, json.dumps(audits))
        finally:
            self.set_host_mode("show")
            self.restore_cluster_if_needed()

    def test_03_clean_shutdown_bootstrap_over_ssh(self):
        self.wait_cluster_healthy()
        try:
            self.link_all_ops(sudo=True)
            rep = self.recovery("collect", {"connection": self.group_conn()})
            session = rep["session"]
            self.record_all_install(session, bootstrap_matches=False)
            self.set_host_mode("ssh_after_review")

            for idx in (3, 2, 1):
                _lab_cmd("stop", str(idx))

            rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            session = rep["session"]
            rows = self._node_rows(rep)
            self.assertIs(rows[self.profiles[0]["id"]]["evidence"]["safe_to_bootstrap"], True)
            self.assertIsNone(rows[self.profiles[0]["id"]]["evidence"]["view"])
            for p in self.profiles:
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "stopped"})
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "still_off"})
            rep = self.recovery("evidence", {
                "session": session, "node": self.profiles[0]["id"], "kind": "inventory_complete",
            })
            self.assertEqual(rep["plan"]["decision"], "bootstrap")
            self.assertEqual(rep["plan"]["recommended"], "mf-galera-sd-1")

            # bootstrap_matches=False withholds galera_new_cluster.
            cmds_unmatched = self.recovery("commands", {"session": session, "node": self.profiles[0]["id"]})
            self.assertFalse(any(r["id"] == "bootstrap" for r in cmds_unmatched["commands"]))
            self.assertIn("bootstrap_matches", json.dumps(cmds_unmatched["commands"]))

            # Alias unit mysql.service also withholds galera_new_cluster.
            self.recovery("evidence", {
                "session": session, "node": self.profiles[0]["id"], "kind": "install",
                "facts": self.install_facts(unit="mysql.service", bootstrap_matches=True),
            })
            rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            session = rep["session"]
            for p in self.profiles:
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "still_off"})
            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "inventory_complete"})
            cmds_alias = self.recovery("commands", {"session": session, "node": self.profiles[0]["id"]})
            self.assertFalse(any(r["id"] == "bootstrap" for r in cmds_alias["commands"]))
            self.assertIn("mariadb.service", json.dumps(cmds_alias["commands"]))

            # Canonical unit + bootstrap_matches=True unlocks bootstrap after ack.
            self.recovery("evidence", {
                "session": session, "node": self.profiles[0]["id"], "kind": "install",
                "facts": self.install_facts(unit="mariadb.service", bootstrap_matches=True),
            })
            rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            session = rep["session"]
            for p in self.profiles:
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "still_off"})
            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "inventory_complete"})

            cmds_pre_ack = self.recovery("commands", {"session": session, "node": self.profiles[0]["id"]})
            boot_pre = next(r for r in cmds_pre_ack["commands"] if r["id"] == "bootstrap")
            self.assertIs(boot_pre["runnable"], False)
            self.assertIsNone(boot_pre["command"])

            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "ack"})
            rev = self.recovery("review", {
                "session": session, "node": self.profiles[0]["id"], "row_id": "bootstrap",
            })
            self.assertEqual(rev["argv"], ["sudo", "-n", "--", "galera_new_cluster"])
            self.assertTrue(any("gvwstate.dat is missing" in w for w in rev["warnings"]))

            res = self.recovery("run", {
                "session": session, "node": self.profiles[0]["id"], "row_id": "bootstrap",
                "token": rev["token"], "typed": rev["typed"],
            })
            self.assertEqual(res["outcome"], "ok", self._redact(res))
            self.assertEqual(res["result"]["exit_code"], 0)

            _lab_cmd("start", "2")
            _lab_cmd("start", "3")
            self.wait_cluster_healthy(timeout=90)
        finally:
            self.set_host_mode("show")
            self.restore_cluster_if_needed()

    def test_04_mixed_outage_safe_flag_edit_and_bootstrap_over_ssh(self):
        self.wait_cluster_healthy()
        try:
            self.link_all_ops(sudo=True)
            rep = self.recovery("collect", {"connection": self.group_conn()})
            session = rep["session"]
            self.record_all_install(session)
            self.set_host_mode("ssh_after_review")

            _lab_cmd("stop", "3")
            _lab_cmd("crash", "1")
            _lab_cmd("crash", "2")

            rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            session = rep["session"]
            for p in self.profiles:
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "stopped"})
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "still_off"})
            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "inventory_complete"})

            for p in self.profiles[:2]:
                rev = self.recovery("review", {"session": session, "node": p["id"], "row_id": "recover"})
                res = self.recovery("run", {
                    "session": session, "node": p["id"], "row_id": "recover",
                    "token": rev["token"], "typed": rev["typed"],
                })
                self.assertEqual(res["outcome"], "ok", self._redact(res))
                rep = res["report"]

            self.assertEqual(rep["plan"]["decision"], "bootstrap")
            selected_name = rep["plan"]["recommended"]
            selected = next(p for p in self.profiles if p["name"] == selected_name)

            # safe_to_bootstrap: 0 withholds bootstrap until manually edited and re-read.
            cmds_safe0 = self.recovery("commands", {"session": session, "node": selected["id"]})
            self.assertFalse(any(r["id"] == "bootstrap" for r in cmds_safe0["commands"]))
            self.assertIn("safe_to_bootstrap: 1", json.dumps(cmds_safe0["commands"]))

            subprocess.run(
                ["docker", "exec", selected_name, "sed", "-i",
                 "s/^safe_to_bootstrap:.*/safe_to_bootstrap: 1/", "/var/lib/mysql/grastate.dat"],
                check=True,
                timeout=30,
            )
            rep = self.recovery("collect", {"connection": self.group_conn(), "session": session})
            session = rep["session"]
            for p in self.profiles:
                self.recovery("evidence", {"session": session, "node": p["id"], "kind": "still_off"})
            self.recovery("evidence", {"session": session, "node": self.profiles[0]["id"], "kind": "inventory_complete"})
            rev_rec = self.recovery("review", {"session": session, "node": selected["id"], "row_id": "recover"})
            res_rec = self.recovery("run", {
                "session": session, "node": selected["id"], "row_id": "recover",
                "token": rev_rec["token"], "typed": rev_rec["typed"],
            })
            self.assertEqual(res_rec["outcome"], "ok", self._redact(res_rec))
            self.assertEqual(res_rec["report"]["plan"]["decision"], "bootstrap")
            self.assertEqual(res_rec["report"]["plan"]["recommended"], selected_name)

            self.recovery("evidence", {"session": session, "node": selected["id"], "kind": "ack"})
            rev_boot = self.recovery("review", {"session": session, "node": selected["id"], "row_id": "bootstrap"})
            self.assertEqual(rev_boot["argv"], ["sudo", "-n", "--", "galera_new_cluster"])
            res_boot = self.recovery("run", {
                "session": session, "node": selected["id"], "row_id": "bootstrap",
                "token": rev_boot["token"], "typed": rev_boot["typed"],
            })
            self.assertEqual(res_boot["outcome"], "ok", self._redact(res_boot))
            self.assertEqual(res_boot["result"]["exit_code"], 0)

            for p in self.profiles:
                if p["id"] != selected["id"]:
                    _lab_cmd("start", p["name"])
            self.wait_cluster_healthy(timeout=90)
        finally:
            self.set_host_mode("show")
            self.restore_cluster_if_needed()


if __name__ == "__main__":
    unittest.main()
