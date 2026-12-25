"""Live suite: Galera recovery clean-quit SSH interruption (K10).

Starts and stops the real backend the way ``apps/desktop/backend.cjs`` does on
macOS (detached process group, ``MYFLAMES_TOOL_GROUPS_FILE``, isolated
``HOME`` with ``MYFLAMES_SECRET_BACKEND=vault``, ``SIGINT`` to ``-pid``),
starts a real SSH recovery command (``mariadbd --wsrep-recover``) through
``/api/live/cluster/recovery/run`` against the ``cluster-matrix.sh`` Galera
lab (``--ssh --ssh-exec``), stops the backend while the SSH client is active,
and verifies:
1. The backend exits cleanly on ``SIGINT`` (exit code 0, no ``SIGKILL``).
2. No SSH client process for the lab run remains alive.
3. The ``galera_host_command`` audit row is recorded ``unknown`` with
   ``interrupted_by_shutdown: true`` and ``acknowledged_outcome_unknown: false``
   at once (no pending row, no 960 s wait).
4. A fresh backend restarted against the same isolated ``HOME`` sees the
   unknown outcome, blocks new commands on that node until acknowledged, and
   lets the operator acknowledge at once via ``kind: "outcome_unknown"``.

Note: ``scripts/remote-lab.sh`` runs standalone non-Galera MySQL 8.0 and
MariaDB 10.11 hosts (for Remote management phase 1), which lack Galera
``wsrep_gcomm_uuid``, ``grastate.dat`` and ``mariadbd --wsrep-recover``
access, so this suite uses ``scripts/cluster-matrix.sh up galera --ssh --ssh-exec``.

Run: ``scripts/live-tests.sh galera`` (lab up with ``--ssh --ssh-exec``)
"""
import http.client
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _lab import (REPO, _REAL_HOME, check_lab, matrix, redact,  # noqa: E402
                  require_live, wait_for)


LAB = "galera"
GROUP = "GAL-recovery-quit-lab"
NODES = ("galera-1", "galera-2", "galera-3")
RECOVERY = "/api/live/cluster/recovery/"
INSTALL = {
    "kind": "mysqld",
    "os_user": "mysql",
    "datadir": "/var/lib/mysql",
    "state_dir": "/var/lib/mysql",
    "config": {"defaults_file": None},
}

_NODE_BACKEND_DRIVER = r"""
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const {
  backendEnvironment,
  startBackend,
  toolGroupsFile,
  launchTempDirectory,
  isolatedBackendHome,
} = require(path.join(process.argv[1], 'apps', 'desktop', 'backend.cjs'));

const repo = process.argv[1];
const dataDir = process.argv[2];
const python = process.argv[3];
const args = JSON.parse(process.argv[4]);

const env = backendEnvironment(dataDir, process.env, process.platform);
env.HOME = isolatedBackendHome(dataDir, process.env.HOME);
env.USERPROFILE = env.HOME;
env.MYFLAMES_SSH_HOME = env.HOME;
env.MYFLAMES_SECRET_BACKEND = 'vault';
fs.mkdirSync(env.HOME, { recursive: true, mode: 0o700 });

const ready = startBackend({
  command: python,
  args,
  cwd: repo,
  env,
  groupsFile: process.platform === 'win32' ? null : toolGroupsFile(dataDir),
  tempDirectory: launchTempDirectory(dataDir),
});

(async () => {
  const backend = await ready;
  console.log('BACKEND_READY ' + JSON.stringify({ url: backend.url, pid: backend.child.pid }));
  process.stdin.setEncoding('utf8');
  let buffer = '';
  for await (const chunk of process.stdin) {
    buffer += chunk;
    if (buffer.includes('STOP')) break;
  }
  await backend.stop();
  console.log('BACKEND_STOPPED ' + JSON.stringify({
    exitCode: backend.child.exitCode,
    signalCode: backend.child.signalCode,
  }));
})().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""


def setUpModule():
    require_live()


def _find_ssh_pids(port, ssh_home):
    """Return PIDs of live ssh client processes targeting *port* or *ssh_home*."""
    proc = subprocess.run(
        ["ps", "-eo", "pid,args"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        universal_newlines=True,
    )
    if proc.returncode != 0:
        return []
    pids = []
    port_flag = str(port)
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        pid_str, _, cmd = line.partition(" ")
        if not pid_str.isdigit():
            continue
        exe = os.path.basename(cmd.split(" ", 1)[0])
        if exe != "ssh":
            continue
        if (port_flag in cmd and "127.0.0.1" in cmd) or (ssh_home and ssh_home in cmd):
            pids.append(int(pid_str))
    return pids


class _DesktopBackend:
    """Launch and stop myflames backend through apps/desktop/backend.cjs."""

    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.proc = None
        self.pid = None
        self.origin = None
        self.token = None
        self.cookie = None
        self.stop_info = None

    def start(self):
        from myflames.ui import ASSET_DIR
        if (ASSET_DIR / "index.html").is_file():
            args = ["-m", "myflames", "ui", "--port", "0", "--no-browser"]
        else:
            # Allow backend-only checkouts without built ui_assets to exercise
            # the exact backend.main(["ui", ...]) entrypoint and signal path.
            args = [
                "-c",
                "import pathlib; from myflames import backend, ui; "
                "ui.ASSET_DIR = pathlib.Path('test/fixtures/workspace').resolve(); "
                "backend.main(['ui', '--port', '0', '--no-browser'])",
            ]
        env = dict(os.environ)
        env["HOME"] = _REAL_HOME
        env["USERPROFILE"] = _REAL_HOME
        self.proc = subprocess.Popen(
            ["node", "-e", _NODE_BACKEND_DRIVER, REPO, self.data_dir, sys.executable, json.dumps(args)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=env,
        )
        deadline = time.monotonic() + 30.0
        launch_url = None
        while time.monotonic() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                err = self.proc.stderr.read()
                raise AssertionError("Node backend driver exited early (%s): %s" % (
                    self.proc.poll(), redact(err)[-1500:]))
            if line.startswith("BACKEND_READY "):
                info = json.loads(line[len("BACKEND_READY "):])
                launch_url = info["url"]
                self.pid = info["pid"]
                break
        if not launch_url:
            raise AssertionError("Backend did not become ready in time")
        parsed = urlsplit(launch_url)
        self.origin = "%s://%s" % (parsed.scheme, parsed.netloc)
        self.host_port = (parsed.hostname, parsed.port)
        secret = parsed.fragment.split("=", 1)[1]
        status, body, headers = self._raw_post(
            "/api/auth/session",
            {"secret": secret},
            extra={"X-Myflames-Bootstrap": "1"},
        )
        if status != 200:
            raise AssertionError("Bootstrap auth failed (%d): %s" % (status, redact(body)))
        self.token = json.loads(body)["token"]
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]

    def _raw_post(self, path, payload, extra=None, timeout=120):
        headers = {
            "Content-Type": "application/json",
            "Origin": self.origin,
        }
        if self.cookie:
            headers["Cookie"] = self.cookie
        if self.token:
            headers["X-Myflames-Token"] = self.token
        if extra:
            headers.update(extra)
        conn = http.client.HTTPConnection(*self.host_port, timeout=timeout)
        try:
            conn.request("POST", path, json.dumps(payload), headers)
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8", "replace"), dict(resp.getheaders())
        finally:
            conn.close()

    def post(self, path, payload=None, timeout=120):
        return self._raw_post(path, payload or {}, timeout=timeout)

    def api(self, path, payload=None, timeout=120):
        status, body, _ = self.post(path, payload, timeout=timeout)
        if status != 200:
            raise AssertionError("%s failed (%d): %s" % (path, status, redact(body)[:600]))
        return json.loads(body)

    def stop(self):
        if self.proc is None or self.proc.poll() is not None:
            return self.stop_info
        self.proc.stdin.write("STOP\n")
        self.proc.stdin.flush()
        self.proc.stdin.close()
        out, err = self.proc.communicate(timeout=20)
        if self.proc.returncode != 0:
            raise AssertionError("Node backend stop failed (%d): %s\n%s" % (
                self.proc.returncode, redact(out), redact(err)))
        for line in out.splitlines():
            if line.startswith("BACKEND_STOPPED "):
                self.stop_info = json.loads(line[len("BACKEND_STOPPED "):])
                return self.stop_info
        raise AssertionError("Missing BACKEND_STOPPED line: %s" % redact(out))

    def kill_if_running(self):
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.stop()
            except Exception:  # noqa: BLE001
                self.proc.kill()
                self.proc.wait(timeout=5)


_NO_SSH_LAB = ("the galera lab was not brought up with --ssh and --ssh-exec "
               "(scripts/cluster-matrix.sh up galera --ssh --ssh-exec)")


class RecoveryQuitLiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        check_lab(LAB)
        if not shutil.which("node"):
            raise unittest.SkipTest("node is required to drive apps/desktop/backend.cjs")
        # The desktop app hands the backend its data folder's real path
        # (backend.cjs createDataFolder); on macOS mkdtemp answers under
        # /var/folders, a symlink to /private/var/folders, which
        # isolatedBackendHome would refuse as outside the folder.
        cls.data_dir = os.path.realpath(tempfile.mkdtemp(prefix="mf-k10-desktop-"))
        try:
            cls._prepare()
        except BaseException:
            # unittest skips tearDownClass when setUpClass raises (SkipTest too).
            cls.tearDownClass()
            raise

    @classmethod
    def _prepare(cls):
        os.chmod(cls.data_dir, 0o700)
        cls.backend_home = os.path.join(cls.data_dir, "backend-home")
        os.makedirs(cls.backend_home, mode=0o700, exist_ok=True)
        matrix("profiles", "--home", cls.backend_home, LAB)
        # The lab copies its key pair into <home>/ssh, which here is inside
        # the desktop data folder. The app refuses key files inside its own
        # private folders (secret_store.check_public_path), as it would for a
        # user's key, so the SSH connections are re-saved below with a copy
        # of the key outside that folder.
        lab_key = os.path.join(cls.backend_home, "ssh", "cluster-ssh-key")
        if not os.path.isfile(lab_key):
            raise unittest.SkipTest(_NO_SSH_LAB)
        cls.key_dir = os.path.realpath(tempfile.mkdtemp(prefix="mf-k10-key-"))
        os.chmod(cls.key_dir, 0o700)
        cls.key_path = os.path.join(cls.key_dir, "cluster-ssh-key")
        shutil.copyfile(lab_key, cls.key_path)
        os.chmod(cls.key_path, 0o600)

        # Verify --ssh and --ssh-exec profiles were created by the lab.
        cls._check_and_rekey(_DesktopBackend(cls.data_dir))

    @classmethod
    def _check_and_rekey(cls, backend):
        backend.start()
        try:
            ssh_list = backend.api("/api/ssh/connections/list")["connections"]
            ssh_names = {entry["name"]: entry for entry in ssh_list}
            for name in NODES:
                if ("cluster-%s-ssh" % name) not in ssh_names or ("cluster-%s-exec" % name) not in ssh_names:
                    raise unittest.SkipTest(_NO_SSH_LAB)
            cls.sshd_names = ["cluster-%s-ssh" % n for n in NODES]
            cls.exec_name = "cluster-galera-1-exec"
            for name in cls.sshd_names + ["cluster-%s-exec" % n for n in NODES]:
                entry = ssh_names[name]
                if entry.get("auth") != "key":
                    continue
                conn = {k: entry[k] for k in ("id", "name", "host", "port", "user", "auth", "remote_dir", "local_dir")}
                conn["key_path"] = cls.key_path
                backend.api("/api/ssh/connections/save", {"connection": conn})
        finally:
            backend.stop()

    @classmethod
    def tearDownClass(cls):
        for folder in (getattr(cls, "data_dir", None), getattr(cls, "key_dir", None)):
            if folder and os.path.isdir(folder):
                shutil.rmtree(folder, ignore_errors=True)

    def _conn_for(self, profile, group=None):
        fields = ("host", "port", "user", "ssl_mode", "ssl_ca", "type", "read_only")
        value = {k: profile.get(k) for k in fields if profile.get(k) not in (None, "")}
        value.update(profile_id=profile["id"], password="")
        if group:
            value["group_name"] = group
        return value

    def _trust_ssh(self, backend, ssh_id):
        scan = backend.api("/api/ssh/hostkey/scan", {"id": ssh_id})
        token = scan.get("token")
        self.assertTrue(token, "missing host key scan token")
        backend.api("/api/ssh/hostkey/trust", {"token": token})

    def _startup_address(self, backend, profile):
        conn = self._conn_for(profile)
        try:
            res = backend.api("/api/editor/run", {
                "tab_id": "k10-recovery-quit",
                "connection": conn,
                "sql": "SHOW GLOBAL VARIABLES LIKE 'wsrep_cluster_address'",
                "wait": 15,
            })
        finally:
            try:
                backend.api("/api/editor/close", {"tab_id": "k10-recovery-quit", "connection": conn})
            except AssertionError:
                pass
        for entry in (res.get("run") or {}).get("results") or ():
            if entry.get("type") != "rows":
                continue
            names = [c.get("name") for c in entry.get("columns") or ()]
            for row in entry.get("rows") or ():
                mapped = dict(zip(names, row))
                if str(mapped.get("Variable_name") or "").lower() == "wsrep_cluster_address":
                    return mapped["Value"]
        self.fail("wsrep_cluster_address not returned for %s" % profile["name"])

    def _wait_all_synced(self, backend, profiles, timeout=240):
        def ready():
            for profile in profiles:
                try:
                    report = backend.api("/api/live/cluster", {"connection": self._conn_for(profile)})
                except AssertionError:
                    return False
                local = next((m for m in report.get("members") or () if m.get("local")), {})
                if local.get("state") != "Synced" or (report.get("cluster") or {}).get("size") != 3:
                    return False
            return True

        wait_for(ready, timeout=timeout, interval=3.0, what="3 Synced galera nodes")

    def test_01_clean_quit_marks_ssh_recovery_unknown_and_leaves_no_ssh(self):
        backend1 = _DesktopBackend(self.data_dir)
        backend2 = None
        crashed = False
        try:
            backend1.start()
            profiles_by_name = {
                p["name"]: p for p in backend1.api("/api/profiles/list")["items"]
            }
            nodes = [profiles_by_name["cluster-" + name] for name in NODES]
            ssh_by_name = {
                s["name"]: s for s in backend1.api("/api/ssh/connections/list")["connections"]
            }
            for sname in self.sshd_names:
                self._trust_ssh(backend1, ssh_by_name[sname]["id"])
            backend1.api("/api/profiles/groups/save", {
                "name": GROUP,
                "profile_ids": [p["id"] for p in nodes],
            })
            # Re-read refreshed profiles with group_generation.
            profiles_by_name = {
                p["name"]: p for p in backend1.api("/api/profiles/list")["items"]
            }
            nodes = [profiles_by_name["cluster-" + name] for name in NODES]
            group_conn = self._conn_for(nodes[0], GROUP)

            # Healthy collect to prove gcomm UUIDs and record installation facts.
            collected = backend1.api("/api/live/cluster/recovery/collect", {"connection": group_conn})
            session = collected["session"]
            for profile in nodes:
                facts = dict(
                    INSTALL,
                    config={
                        "defaults_file": None,
                        "wsrep_new_cluster": False,
                        "wsrep_cluster_address": self._startup_address(backend1, profile),
                    },
                )
                backend1.api(RECOVERY + "evidence", {
                    "session": session,
                    "node": profile["id"],
                    "kind": "install",
                    "facts": facts,
                })
            backend1.api("/api/settings/ui", {"set": {"galera_host_commands": "ssh_after_review"}})

            # Crash galera-1, start exec-up galera-1, and link its SSH exec target.
            matrix("crash", "galera-1")
            crashed = True
            matrix("exec-up", "galera-1")
            exec_ssh = ssh_by_name[self.exec_name]
            exec_port = exec_ssh["port"]
            self._trust_ssh(backend1, exec_ssh["id"])
            backend1.api(RECOVERY + "node", {
                "connection": group_conn,
                "profile_id": nodes[0]["id"],
                "ssh_connection_id": exec_ssh["id"],
                "sftp_state_dir": "/var/lib/mysql",
                "sudo": False,
            })

            collected = backend1.api(RECOVERY + "collect", {"connection": group_conn, "session": session})
            session = collected["session"]
            backend1.api(RECOVERY + "evidence", {"session": session, "node": nodes[0]["id"], "kind": "stopped"})
            backend1.api(RECOVERY + "evidence", {"session": session, "node": nodes[0]["id"], "kind": "still_off"})
            backend1.api(RECOVERY + "evidence", {"session": session, "node": nodes[0]["id"], "kind": "inventory_complete"})

            cmds = backend1.api(RECOVERY + "commands", {"session": session, "node": nodes[0]["id"]})["commands"]
            recover_row = next((r for r in cmds if r.get("id") == "recover"), None)
            self.assertIsNotNone(recover_row, "recover command missing")
            self.assertTrue(recover_row.get("runnable"), recover_row)

            review = backend1.api(RECOVERY + "review", {
                "session": session,
                "node": nodes[0]["id"],
                "row_id": "recover",
            })
            before_audit_ids = {r["id"] for r in backend1.api("/api/audit/list")["records"]}

            run_outcome = {}
            run_done = threading.Event()

            def invoke_run():
                try:
                    status, body, _ = backend1.post(RECOVERY + "run", {
                        "session": session,
                        "node": nodes[0]["id"],
                        "row_id": "recover",
                        "token": review["token"],
                        "typed": review["typed"],
                    })
                    run_outcome["status"] = status
                    run_outcome["body"] = body
                except Exception as exc:  # noqa: BLE001
                    run_outcome["error"] = redact(str(exc))
                finally:
                    run_done.set()

            thread = threading.Thread(target=invoke_run, daemon=True)
            thread.start()

            # Wait until the real SSH process has spawned (visible in ps AND
            # spawned_at recorded in SQLite) before stopping the backend.
            db_path = os.path.join(self.backend_home, ".myflames", "workspace.sqlite3")
            seen_ssh_pids = set()
            deadline = time.monotonic() + 30.0
            spawned = False
            while time.monotonic() < deadline:
                pids = _find_ssh_pids(exec_port, self.backend_home)
                if pids:
                    seen_ssh_pids.update(pids)
                conn = sqlite3.connect(db_path, timeout=0.5)
                try:
                    rows = conn.execute(
                        "SELECT id, status, target FROM audit WHERE operation = 'galera_host_command' AND status = 'pending'"
                    ).fetchall()
                finally:
                    conn.close()
                for row_id, _, target_json in rows:
                    if row_id not in before_audit_ids:
                        target = json.loads(target_json or "{}")
                        if target.get("spawned_at"):
                            spawned = True
                            break
                if spawned and seen_ssh_pids:
                    break
                if run_done.is_set():
                    break
                time.sleep(0.02)

            self.assertTrue(
                spawned and seen_ssh_pids,
                "did not observe active SSH client before run ended (spawned=%s, pids=%s, outcome=%s)"
                % (spawned, seen_ssh_pids, redact(repr(run_outcome))),
            )

            # Stop the backend via apps/desktop/backend.cjs (SIGINT to -pid on macOS).
            t0 = time.monotonic()
            stop_info = backend1.stop()
            stop_elapsed = time.monotonic() - t0
            self.assertEqual(stop_info["exitCode"], 0, "backend did not exit cleanly on SIGINT: %s" % stop_info)
            self.assertIsNone(stop_info["signalCode"], "backend needed SIGKILL instead of clean SIGINT exit: %s" % stop_info)
            self.assertLess(stop_elapsed, 5.0)
            thread.join(timeout=5.0)

            # Confirm no SSH client process is left alive.
            leftover = _find_ssh_pids(exec_port, self.backend_home)
            self.assertEqual(leftover, [], "SSH client process survived backend quit: %s" % leftover)

            # Confirm audit row is already marked unknown immediately (no 960 s wait).
            conn = sqlite3.connect(db_path, timeout=1.0)
            try:
                pending_rows = conn.execute(
                    "SELECT id FROM audit WHERE operation = 'galera_host_command' AND status = 'pending'"
                ).fetchall()
                unknown_rows = conn.execute(
                    "SELECT id, status, outcome, message, after FROM audit "
                    "WHERE operation = 'galera_host_command' ORDER BY id DESC"
                ).fetchall()
            finally:
                conn.close()
            self.assertEqual(pending_rows, [], "pending audit row remained after clean quit: %s" % pending_rows)
            new_rows = [r for r in unknown_rows if r[0] not in before_audit_ids]
            self.assertEqual(len(new_rows), 1, new_rows)
            row_id, row_status, row_outcome, row_msg, after_raw = new_rows[0]
            after = json.loads(after_raw)
            self.assertEqual(row_status, "unknown")
            self.assertEqual(row_outcome, "unknown")
            self.assertIn("quit", (row_msg or "").lower())
            self.assertIs(after.get("interrupted_by_shutdown"), True)
            self.assertIs(after.get("acknowledged_outcome_unknown"), False)

            # Restart a fresh backend against the same isolated HOME and verify
            # the unknown outcome blocks new commands until acknowledged at once.
            backend2 = _DesktopBackend(self.data_dir)
            backend2.start()
            audit_list = backend2.api("/api/audit/list")["records"]
            rec = next(r for r in audit_list if r["id"] == row_id)
            self.assertEqual(rec["status"], "unknown")
            self.assertIs(rec["outcome_unknown"], True)
            self.assertIs(rec["after"]["interrupted_by_shutdown"], True)

            restarted = backend2.api(RECOVERY + "collect", {"connection": group_conn})
            restarted_session = restarted["session"]
            row0 = next(r for r in restarted["nodes"] if r["profile_id"] == nodes[0]["id"])
            self.assertTrue(
                any("unknown" in t.lower() and "quit" in t.lower() for t in row0.get("limits") or ()),
                row0.get("limits"),
            )
            backend2.api(RECOVERY + "evidence", {"session": restarted_session, "node": nodes[0]["id"], "kind": "stopped"})
            backend2.api(RECOVERY + "evidence", {"session": restarted_session, "node": nodes[0]["id"], "kind": "still_off"})
            status, body, _ = backend2.post(RECOVERY + "review", {
                "session": restarted_session,
                "node": nodes[0]["id"],
                "row_id": "recover",
            })
            self.assertEqual(status, 400)
            self.assertIn("unknown outcome", body.lower())

            cleared = backend2.api(RECOVERY + "evidence", {
                "session": restarted_session,
                "node": nodes[0]["id"],
                "kind": "outcome_unknown",
            })
            cleared0 = next(r for r in cleared["nodes"] if r["profile_id"] == nodes[0]["id"])
            self.assertFalse(any("quit" in t.lower() for t in cleared0.get("limits") or ()))

            backend2.api("/api/settings/ui", {"set": {"galera_host_commands": "show"}})
            backend2.stop()
            backend2 = None
        finally:
            backend1.kill_if_running()
            if backend2 is not None:
                backend2.kill_if_running()
            try:
                matrix("exec-down", "galera-1")
            except Exception:  # noqa: BLE001
                pass
            if crashed:
                matrix("recover", "galera-1")
                # Wait for 3 Synced using a short-lived backend check.
                restore_backend = _DesktopBackend(self.data_dir)
                restore_backend.start()
                try:
                    profiles_by_name = {
                        p["name"]: p for p in restore_backend.api("/api/profiles/list")["items"]
                    }
                    self._wait_all_synced(
                        restore_backend,
                        [profiles_by_name["cluster-" + n] for n in NODES],
                    )
                finally:
                    restore_backend.stop()


if __name__ == "__main__":
    unittest.main()
