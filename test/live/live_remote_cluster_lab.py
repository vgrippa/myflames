"""Live smoke suite for the systemd cluster labs (Galera and InnoDB Cluster).

Verifies that scripts/remote-cluster-lab.sh brings up healthy 3-node systemd
clusters ready for Remote management phases 2-3:

- Galera (mf-rgal-1..3, SSH 22291-22293, DB 33291-33293, unit mariadb.service):
  each node answers SQL over TCP with performance_schema ON and Galera
  wsrep_cluster_size=3, Primary, Synced; systemctl show works over SSH;
  sudo -n -l -l -- systemctl restart/start/stop mariadb.service and
  sudo -n -l -l -- galera_new_cluster list NOPASSWD (!authenticate) for ops
  and fail for nosudo; ops can read /var/lib/mysql/grastate.dat over SFTP;
  and the Phase 1 Remote management HTTP checks (/api/remote/service and
  /api/remote/check) pass against mf-rgal-1 (ready, proved, sudo ok for ops,
  sudo denied for nosudo, unchanged MainPID).
- InnoDB Cluster mfric (mf-ric-1..3, SSH 22294-22296, DB 33294-33296, unit
  mysqld.service): each node answers SQL over TCP as MySQL 8.4 with
  gtid_mode=ON, enforce_gtid_consistency=ON, performance_schema=ON,
  group_replication_start_on_boot=ON, and 3 ONLINE members (1 PRIMARY, 2
  SECONDARY); systemctl show works over SSH; sudo -n -l -l -- systemctl
  restart/start/stop mysqld.service lists NOPASSWD (!authenticate) for ops
  and fails for nosudo; mysqlsh is available on the node; and the Phase 1
  Remote management HTTP checks pass against mf-ric-1 (ready, proved, sudo ok
  for ops, sudo denied for nosudo, unchanged MainPID).

Run:
  scripts/live-tests.sh remote-galera
  scripts/live-tests.sh remote-ic
  scripts/live-tests.sh remote-clusters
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
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lab  # noqa: E402
from _lab import REPO, conn_for, redact, require_live  # noqa: E402


GALERA_NODES = (
    {"name": "mf-rgal-1", "ssh_port": 22291, "db_port": 33291, "unit": "mariadb.service"},
    {"name": "mf-rgal-2", "ssh_port": 22292, "db_port": 33292, "unit": "mariadb.service"},
    {"name": "mf-rgal-3", "ssh_port": 22293, "db_port": 33293, "unit": "mariadb.service"},
)

IC_NODES = (
    {"name": "mf-ric-1", "ssh_port": 22294, "db_port": 33294, "unit": "mysqld.service"},
    {"name": "mf-ric-2", "ssh_port": 22295, "db_port": 33295, "unit": "mysqld.service"},
    {"name": "mf-ric-3", "ssh_port": 22296, "db_port": 33296, "unit": "mysqld.service"},
)


def _lab_dir():
    return os.environ.get("REMOTE_CLUSTER_LAB") or os.path.join(REPO, "local", "remote-cluster-lab")


def _creds_path():
    return os.environ.get("REMOTE_CLUSTER_CREDS_FILE") or os.path.join(_lab_dir(), "credentials.env")


def _load_creds(path):
    values = {}
    with open(path, encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            values[key.strip()] = val.strip().strip("'\"")
    user = values.get("MF_REMOTE_USER") or ""
    password = values.get("MF_REMOTE_PASSWORD") or ""
    root_password = values.get("MF_ROOT_PASSWORD") or ""
    if not user or not password:
        raise ValueError("MF_REMOTE_USER or MF_REMOTE_PASSWORD missing in %s" % path)
    return user, password, root_password


def _selected_labs():
    raw = (os.environ.get("MYFLAMES_REMOTE_CLUSTER_ONLY") or "").strip()
    if not raw:
        return {"galera", "ic"}
    return set(raw.replace(",", " ").split())


def _check_tcp(port):
    sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    sock.close()


def _require_cluster_up(lab_name, nodes):
    if lab_name not in _selected_labs():
        raise unittest.SkipTest("skipped by MYFLAMES_REMOTE_CLUSTER_ONLY=%s"
                                % os.environ.get("MYFLAMES_REMOTE_CLUSTER_ONLY"))
    lab_dir = _lab_dir()
    creds_path = _creds_path()
    key_path = os.path.join(lab_dir, "id_ed25519")
    if not os.path.isfile(creds_path) or not os.path.isfile(key_path):
        raise unittest.SkipTest(
            "remote %s lab is not up (run: scripts/remote-cluster-lab.sh up %s)" % (lab_name, lab_name)
        )
    try:
        user, password, root_password = _load_creds(creds_path)
    except (OSError, ValueError) as exc:
        raise unittest.SkipTest("remote cluster credentials unavailable: %s" % exc)
    for node in nodes:
        for port in (node["ssh_port"], node["db_port"]):
            try:
                _check_tcp(port)
            except OSError as exc:
                raise unittest.SkipTest(
                    "remote %s lab is not up (run: scripts/remote-cluster-lab.sh up %s): "
                    "127.0.0.1:%d unreachable (%s)" % (lab_name, lab_name, port, exc)
                )
    return key_path, user, password, root_password


def _ssh_exec(key_path, port, user, remote_cmd):
    return subprocess.run(
        [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR",
            "-o", "ConnectTimeout=5",
            "-i", key_path,
            "-p", str(port),
            "%s@127.0.0.1" % user,
            remote_cmd,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=20,
        check=False,
    )


def setUpModule():
    require_live()


class _RemoteClusterSmokeBase(unittest.TestCase):
    LAB_NAME = ""
    NODES = ()

    @classmethod
    def setUpClass(cls):
        require_live()
        cls.key_path, cls.db_user, cls.db_password, cls.root_password = _require_cluster_up(
            cls.LAB_NAME, cls.NODES
        )
        cls.home = tempfile.mkdtemp(prefix="mf-live-rcluster-%s-" % cls.LAB_NAME)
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
        except BaseException:
            cls._cleanup(cls.server, cls.thread, cls.env, cls.home)
            raise

    @classmethod
    def tearDownClass(cls):
        cls._cleanup(
            getattr(cls, "server", None),
            getattr(cls, "thread", None),
            getattr(cls, "env", None),
            getattr(cls, "home", None),
        )

    @classmethod
    def _cleanup(cls, server, thread, env, home):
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
        for secret in (getattr(cls, "db_password", ""), getattr(cls, "root_password", "")):
            if secret:
                text = str(text).replace(secret, "[redacted]")
        return text

    def _sql(self, db_port, sql):
        from myflames.connector import MySQLConnection
        conn = MySQLConnection(
            host="127.0.0.1",
            port=db_port,
            user=self.db_user,
            password=self.db_password,
            ssl_mode="PREFERRED",
        )
        return conn.query_rows(sql)

    def _http_post(self, path, payload):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=120)
        try:
            conn.request(
                "POST",
                path,
                body=json.dumps(payload),
                headers={
                    "Content-Type": "application/json",
                    "X-Myflames-Token": self.server.token,
                    "Origin": self.server.origin,
                    "Cookie": self.server.cookie_name + "=" + self.server.session_secret,
                },
            )
            response = conn.getresponse()
            raw = response.read().decode("utf-8")
        finally:
            conn.close()
        for secret in (self.db_password, self.root_password):
            if secret and secret in raw:
                raise AssertionError("%s leaked a lab password in its response" % path)
        return response.status, json.loads(raw)

    def _ok(self, path, payload):
        status, body = self._http_post(path, payload)
        self.assertEqual(status, 200, "%s: %s" % (path, self._redact(body)))
        return body

    def _current_revision(self, profile_id):
        access = self._ok("/api/remote/access/get", {"profile_id": profile_id})["access"]
        return access["revision"] if access else None

    def _save_ssh_and_trust(self, name, port, user):
        saved = self._ok("/api/ssh/connections/save", {
            "connection": {
                "name": name,
                "host": "127.0.0.1",
                "port": port,
                "user": user,
                "auth": "key",
                "key_path": self.key_path,
                "remote_dir": "",
                "local_dir": "",
            }
        })["connection"]
        scan = self._ok("/api/ssh/hostkey/scan", {"id": saved["id"]})
        self.assertTrue(scan.get("token") and scan.get("keys"), self._redact(scan))
        trusted = self._ok("/api/ssh/hostkey/trust", {"token": scan["token"]})
        self.assertTrue(trusted.get("trusted"), self._redact(trusted))
        return saved

    def _assert_systemd_and_sudo(self, node, extra_sudo=()):
        unit = node["unit"]
        port = node["ssh_port"]

        show = _ssh_exec(
            self.key_path,
            port,
            "ops",
            "systemctl show --property=Id,LoadState,ActiveState,SubState,MainPID -- %s" % unit,
        )
        self.assertEqual(show.returncode, 0, "%s systemctl show failed: %s" % (node["name"], show.stdout))
        props = {}
        for line in show.stdout.splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                props[k.strip()] = v.strip()
        self.assertEqual(props.get("Id"), unit, props)
        self.assertEqual(props.get("LoadState"), "loaded", props)
        self.assertEqual(props.get("ActiveState"), "active", props)
        self.assertEqual(props.get("SubState"), "running", props)
        self.assertTrue(props.get("MainPID", "").isdigit() and int(props["MainPID"]) > 0, props)

        for verb in ("restart", "start", "stop", "start --no-block"):
            res = _ssh_exec(
                self.key_path,
                port,
                "ops",
                "sudo -n -l -l -- systemctl %s %s" % (verb, unit),
            )
            self.assertEqual(res.returncode, 0, "%s ops sudo %s failed: %s" % (node["name"], verb, res.stdout))
            self.assertIn("!authenticate", res.stdout, "%s ops sudo %s missing NOPASSWD: %s" % (node["name"], verb, res.stdout))
            self.assertIn("systemctl %s %s" % (verb, unit), res.stdout)

        for extra_cmd in extra_sudo:
            res = _ssh_exec(self.key_path, port, "ops", "sudo -n -l -l -- %s" % extra_cmd)
            self.assertEqual(res.returncode, 0, "%s ops sudo %s failed: %s" % (node["name"], extra_cmd, res.stdout))
            self.assertIn("!authenticate", res.stdout, "%s ops sudo %s missing NOPASSWD: %s" % (node["name"], extra_cmd, res.stdout))

        denied = _ssh_exec(self.key_path, port, "nosudo", "sudo -n -l -l -- systemctl restart %s" % unit)
        self.assertNotEqual(denied.returncode, 0, "%s nosudo unexpectedly passed sudo check" % node["name"])

    def _assert_phase1_remote_management(self, node):
        """Run the Phase 1 Remote management check (live_remote_service pattern) on one node."""
        unit = node["unit"]
        ops_ssh = self._save_ssh_and_trust("rcluster-%s-ops" % node["name"], node["ssh_port"], "ops")
        nosudo_ssh = self._save_ssh_and_trust("rcluster-%s-nosudo" % node["name"], node["ssh_port"], "nosudo")
        profile = self._ok("/api/profiles/save", {
            "id": None,
            "value": {
                "name": "rcluster-%s" % node["name"],
                "host": "127.0.0.1",
                "port": node["db_port"],
                "user": self.db_user,
                "ssl_mode": "PREFERRED",
                "ssl_ca": "",
                "type": "development",
                "read_only": False,
            },
            "password": self.db_password,
            "remember_password": True,
        })

        saved = self._ok("/api/remote/access/save", {
            "profile_id": profile["id"],
            "ssh_connection_id": ops_ssh["id"],
            "unit": None,
            "expect_revision": None,
        })
        rev = saved["access"]["revision"]
        self.assertTrue(saved["access"]["valid"])

        report = self._ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(report.get("schema"), "remote-service-1.1")
        self.assertEqual(report.get("state"), "ready", self._redact(report))
        self.assertIs(report.get("systemd"), True)
        self.assertEqual((report.get("ssh") or {}).get("host_key"), "trusted")
        self.assertEqual(report.get("unit"), unit)
        svc = report.get("service") or {}
        self.assertEqual(svc.get("unit"), unit)
        self.assertEqual(svc.get("load_state"), "loaded")
        self.assertEqual(svc.get("active_state"), "active")
        self.assertEqual(svc.get("sub_state"), "running")
        initial_pid = svc.get("main_pid")
        initial_restarts = svc.get("restarts")
        self.assertTrue(type(initial_pid) is int and initial_pid > 0, self._redact(svc))

        proof = report.get("proof") or {}
        self.assertEqual(proof.get("status"), "proved", self._redact(proof))
        checks = {c["id"]: c for c in proof.get("checks") or ()}
        self.assertIs(checks["pid"]["ok"], True, self._redact(proof))
        self.assertIs(checks["start_time"]["ok"], True, self._redact(proof))
        self.assertIs(checks["hostname"]["ok"], True, self._redact(proof))

        sudo = report.get("sudo") or {}
        self.assertEqual(sudo.get("status"), "ok", self._redact(sudo))
        self.assertNotIn(" -- ", sudo.get("sudoers_line") or "")

        check_report = self._ok("/api/remote/check", {"profile_id": profile["id"]})
        self.assertEqual(check_report.get("state"), "ready", self._redact(check_report))
        self.assertEqual(check_report.get("unit"), unit)
        self.assertEqual(check_report.get("proof"), proof)
        self.assertEqual(check_report.get("sudo"), sudo)

        saved = self._ok("/api/remote/access/save", {
            "profile_id": profile["id"],
            "ssh_connection_id": nosudo_ssh["id"],
            "unit": unit,
            "expect_revision": self._current_revision(profile["id"]),
        })
        rev = saved["access"]["revision"]
        nosudo_report = self._ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(nosudo_report.get("state"), "ready", self._redact(nosudo_report))
        self.assertEqual((nosudo_report.get("sudo") or {}).get("status"), "denied", self._redact(nosudo_report))

        final_svc = nosudo_report.get("service") or {}
        self.assertEqual(final_svc.get("main_pid"), initial_pid)
        self.assertEqual(final_svc.get("restarts"), initial_restarts)

        self._ok("/api/remote/access/delete", {
            "profile_id": profile["id"],
            "expect_revision": self._current_revision(profile["id"]),
        })


class RemoteGaleraLabSmokeTest(_RemoteClusterSmokeBase):
    LAB_NAME = "galera"
    NODES = GALERA_NODES

    def test_01_all_nodes_sql_galera_systemd_and_sudo(self):
        uuids = set()
        for node in self.NODES:
            rows = self._sql(node["db_port"], "SELECT 1, @@performance_schema, @@hostname, @@version")
            self.assertEqual(len(rows), 1)
            self.assertEqual(str(rows[0][0]), "1")
            self.assertEqual(str(rows[0][1]), "1", "%s: performance_schema must be ON" % node["name"])
            self.assertEqual(str(rows[0][2]), node["name"])
            self.assertIn("MariaDB", str(rows[0][3]))

            status = dict(
                self._sql(
                    node["db_port"],
                    "SHOW GLOBAL STATUS WHERE Variable_name IN "
                    "('wsrep_cluster_size','wsrep_cluster_status','wsrep_local_state_comment',"
                    "'wsrep_ready','wsrep_cluster_state_uuid')",
                )
            )
            self.assertEqual(status.get("wsrep_cluster_size"), "3", "%s: %s" % (node["name"], status))
            self.assertEqual(status.get("wsrep_cluster_status"), "Primary", "%s: %s" % (node["name"], status))
            self.assertEqual(status.get("wsrep_local_state_comment"), "Synced", "%s: %s" % (node["name"], status))
            self.assertEqual(status.get("wsrep_ready"), "ON", "%s: %s" % (node["name"], status))
            uuids.add(status.get("wsrep_cluster_state_uuid"))

            opts = self._sql(node["db_port"], "SELECT @@global.wsrep_provider_options")[0][0]
            self.assertIn("pc.recovery = true", str(opts).lower())

            self._assert_systemd_and_sudo(node, extra_sudo=("/usr/bin/galera_new_cluster",))

            # ops is in group mysql so SFTP can read grastate.dat without sudo.
            grastate = _ssh_exec(self.key_path, node["ssh_port"], "ops", "test -r /var/lib/mysql/grastate.dat")
            self.assertEqual(grastate.returncode, 0, "%s: ops cannot read /var/lib/mysql/grastate.dat" % node["name"])

        self.assertEqual(len(uuids), 1, "Galera nodes report divergent cluster UUIDs: %s" % uuids)

    def test_02_phase1_remote_management_check(self):
        self._assert_phase1_remote_management(self.NODES[0])


class RemoteICLabSmokeTest(_RemoteClusterSmokeBase):
    LAB_NAME = "ic"
    NODES = IC_NODES

    def test_01_all_nodes_sql_ic_systemd_sudo_and_mysqlsh(self):
        primaries = set()
        for node in self.NODES:
            rows = self._sql(
                node["db_port"],
                "SELECT 1, @@version, @@gtid_mode, @@enforce_gtid_consistency, "
                "@@performance_schema, @@global.group_replication_start_on_boot, @@hostname",
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(str(rows[0][0]), "1")
            self.assertTrue(str(rows[0][1]).startswith("8.4."), "%s unexpected version: %s" % (node["name"], rows[0][1]))
            self.assertEqual(str(rows[0][2]), "ON")
            self.assertEqual(str(rows[0][3]), "ON")
            self.assertEqual(str(rows[0][4]), "1")
            self.assertEqual(str(rows[0][5]), "1")
            self.assertEqual(str(rows[0][6]), node["name"])

            members = self._sql(
                node["db_port"],
                "SELECT MEMBER_HOST, MEMBER_STATE, MEMBER_ROLE "
                "FROM performance_schema.replication_group_members ORDER BY MEMBER_HOST",
            )
            self.assertEqual(len(members), 3, "%s members: %s" % (node["name"], members))
            self.assertTrue(all(str(m[1]) == "ONLINE" for m in members), "%s members: %s" % (node["name"], members))
            node_primaries = [str(m[0]) for m in members if str(m[2]) == "PRIMARY"]
            self.assertEqual(len(node_primaries), 1, "%s primaries: %s" % (node["name"], members))
            primaries.add(node_primaries[0])

            self._assert_systemd_and_sudo(node)

            sh_ver = _ssh_exec(self.key_path, node["ssh_port"], "ops", "mysqlsh --version")
            self.assertEqual(sh_ver.returncode, 0, "%s mysqlsh unavailable: %s" % (node["name"], sh_ver.stdout))
            self.assertIn("8.4", sh_ver.stdout)

        self.assertEqual(len(primaries), 1, "IC nodes disagree on primary: %s" % primaries)

    def test_02_phase1_remote_management_check(self):
        self._assert_phase1_remote_management(self.NODES[0])


if __name__ == "__main__":
    unittest.main()
