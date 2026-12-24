"""Live suite: Remote management phase 1 against real systemd containers.

Tests the read-only Remote management HTTP endpoints against two Ubuntu 24.04
systemd containers (MySQL 8.0 on 127.0.0.1:22281/33281 with performance_schema
ON, and MariaDB 10.11 on 127.0.0.1:22282/33282 with performance_schema OFF):

- Saves SSH connections (key auth) for ops and nosudo on each host and trusts
  their host keys through /api/ssh/hostkey/scan and /api/ssh/hostkey/trust.
- Saves both database profiles through /api/profiles/save in a throwaway HOME.
- Checks /api/remote/access/get same_host suggestions (matches host without
  port; excludes non-matching hosts).
- Links ops and checks /api/remote/service and /api/remote/check: state ready,
  canonical unit (mysql.service / mariadb.service, never an alias), service
  active with MainPID > 0, MySQL proof proved via performance_schema, MariaDB
  proof warning with the how-to detail, sudo ok, sudoers_line naming the
  canonical unit without --.
- Links nosudo instead: sudo denied.
- Changes the profile port and saves it: state invalid_link; restores port.
- Deletes the link: state no_link.
- Uses an untrusted SSH connection to the same host in a fresh throwaway HOME:
  state ssh_error with host_key unknown.
- Rejects invalid unit names (mysql.service;id, -H, >200 chars) with HTTP 400
  and verifies nothing is saved or run.
- Re-checks MainPID after all steps to prove nothing was restarted.

Run: scripts/live-tests.sh remote (or MYFLAMES_LIVE_LABS=1 with remote-lab up)
"""
import http.client
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lab  # noqa: E402
from _lab import REPO, conn_for, redact, require_live  # noqa: E402


HOSTS = (
    {
        "name": "mysql80",
        "ssh_port": 22281,
        "db_port": 33281,
        "canonical_unit": "mysql.service",
        "alias_unit": None,
        "expected_proof": "proved",
    },
    {
        "name": "mariadb1011",
        "ssh_port": 22282,
        "db_port": 33282,
        "canonical_unit": "mariadb.service",
        "alias_unit": "mysql.service",
        "expected_proof": "warning",
    },
)


def _remote_lab_dir():
    return os.environ.get("REMOTE_LAB") or os.path.join(REPO, "local", "remote-lab")


def _remote_creds_path():
    return os.environ.get("REMOTE_CREDS_FILE") or os.path.join(_remote_lab_dir(), "credentials.env")


def _load_remote_creds(path):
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
    if not user or not password:
        raise ValueError("MF_REMOTE_USER or MF_REMOTE_PASSWORD missing in %s" % path)
    return user, password


def _check_tcp(port):
    sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    sock.close()


def _check_lab_up():
    lab_dir = _remote_lab_dir()
    creds_path = _remote_creds_path()
    key_path = os.path.join(lab_dir, "id_ed25519")
    if not os.path.isfile(creds_path):
        raise unittest.SkipTest(
            "remote lab is not up (run: scripts/remote-lab.sh up): missing %s" % creds_path
        )
    if not os.path.isfile(key_path):
        raise unittest.SkipTest(
            "remote lab is not up (run: scripts/remote-lab.sh up): missing %s" % key_path
        )
    try:
        user, password = _load_remote_creds(creds_path)
    except (OSError, ValueError) as exc:
        raise unittest.SkipTest(
            "remote lab credentials unavailable (run: scripts/remote-lab.sh up): %s" % exc
        )
    for host in HOSTS:
        for port in (host["ssh_port"], host["db_port"]):
            try:
                _check_tcp(port)
            except OSError as exc:
                raise unittest.SkipTest(
                    "remote lab is not up (run: scripts/remote-lab.sh up): "
                    "127.0.0.1:%d unreachable (%s)" % (port, exc)
                )
    return key_path, user, password


def setUpModule():
    require_live()


class RemoteServiceLiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        require_live()
        cls.key_path, cls.db_user, cls.db_password = _check_lab_up()
        cls.home = tempfile.mkdtemp(prefix="mf-live-remote-")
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

            cls.ssh_by_host = {}
            cls.all_loopback_ssh_ids = []
            for host in HOSTS:
                name = host["name"]
                cls.ssh_by_host[name] = {}
                for user in ("ops", "nosudo"):
                    ssh_rec = cls._save_ssh_and_trust(
                        cls.server,
                        "remote-%s-%s" % (name, user),
                        "127.0.0.1",
                        host["ssh_port"],
                        user,
                        "key",
                        cls.key_path,
                    )
                    cls.ssh_by_host[name][user] = ssh_rec
                    cls.all_loopback_ssh_ids.append(ssh_rec["id"])

            other_ssh = cls._http_ok(cls.server, "/api/ssh/connections/save", {
                "connection": {
                    "name": "remote-other-host",
                    "host": "other-host.invalid",
                    "port": 22,
                    "user": "ops",
                    "auth": "agent",
                    "key_path": "",
                    "remote_dir": "",
                    "local_dir": "",
                }
            })["connection"]
            cls.other_host_ssh_id = other_ssh["id"]

            cls.profiles = {}
            for host in HOSTS:
                name = host["name"]
                cls.profiles[name] = cls._http_ok(cls.server, "/api/profiles/save", {
                    "id": None,
                    "value": cls._profile_value(name, host["db_port"]),
                    "password": cls.db_password,
                    "remember_password": True,
                })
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
    def _profile_value(cls, host_name, port):
        return {
            "name": "remote-%s" % host_name,
            "host": "127.0.0.1",
            "port": port,
            "user": cls.db_user,
            "ssl_mode": "PREFERRED",
            "ssl_ca": "",
            "type": "development",
            "read_only": False,
        }

    @classmethod
    def _http_post(cls, server, path, payload):
        conn = http.client.HTTPConnection(*server.server_address, timeout=120)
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
    def _save_ssh_and_trust(cls, server, name, host, port, user, auth, key_path):
        saved = cls._http_ok(server, "/api/ssh/connections/save", {
            "connection": {
                "name": name,
                "host": host,
                "port": port,
                "user": user,
                "auth": auth,
                "key_path": key_path,
                "remote_dir": "",
                "local_dir": "",
            }
        })["connection"]
        scan = cls._http_ok(server, "/api/ssh/hostkey/scan", {"id": saved["id"]})
        if not scan.get("token") or not scan.get("keys"):
            raise AssertionError("hostkey scan missing token/keys for %s: %s" % (name, cls._redact(scan)))
        for key in scan["keys"]:
            if not str(key.get("fingerprint") or "").startswith("SHA256:"):
                raise AssertionError("unexpected fingerprint for %s: %s" % (name, cls._redact(key)))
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

    def _current_revision(self, profile_id):
        access = self.ok("/api/remote/access/get", {"profile_id": profile_id})["access"]
        return access["revision"] if access else None

    def _assert_untrusted_host_key_ssh_error(self, host):
        """Verify in a clean throwaway HOME that an untrusted host key yields ssh_error."""
        fresh_home = tempfile.mkdtemp(prefix="mf-live-remote-untrusted-")
        fresh_server = None
        fresh_thread = None
        fresh_env = None
        try:
            os.chmod(fresh_home, 0o700)
            fresh_env = mock.patch.dict(os.environ, {
                "HOME": fresh_home,
                "USERPROFILE": fresh_home,
                "MYFLAMES_SECRET_BACKEND": "vault",
                "MYFLAMES_SSH_HOME": fresh_home,
            })
            fresh_env.start()
            os.environ.pop("MYFLAMES_VAULT_PASSPHRASE", None)

            from myflames.ui import WorkspaceServer
            fresh_server = WorkspaceServer(0)
            fresh_thread = threading.Thread(target=fresh_server.serve_forever, daemon=True)
            fresh_thread.start()

            ssh_rec = self._http_ok(fresh_server, "/api/ssh/connections/save", {
                "connection": {
                    "name": "untrusted-%s" % host["name"],
                    "host": "127.0.0.1",
                    "port": host["ssh_port"],
                    "user": "ops",
                    "auth": "key",
                    "key_path": self.key_path,
                    "remote_dir": "",
                    "local_dir": "",
                }
            })["connection"]
            profile = self._http_ok(fresh_server, "/api/profiles/save", {
                "id": None,
                "value": self._profile_value(host["name"], host["db_port"]),
                "password": self.db_password,
                "remember_password": True,
            })
            self._http_ok(fresh_server, "/api/remote/access/save", {
                "profile_id": profile["id"],
                "ssh_connection_id": ssh_rec["id"],
                "unit": host["canonical_unit"],
                "expect_revision": None,
            })
            report = self._http_ok(fresh_server, "/api/remote/service", {"connection": conn_for(profile)})
            self.assertEqual(report.get("state"), "ssh_error", self._redact(report))
            self.assertIsNotNone(report.get("ssh"))
            self.assertEqual(report["ssh"].get("host_key"), "unknown", self._redact(report))
            self.assertIn("not a trusted host yet", report.get("reason") or "", self._redact(report))
        finally:
            self._cleanup_resources(fresh_server, fresh_thread, fresh_env, fresh_home)

    def _exercise_host(self, host):
        name = host["name"]
        canonical = host["canonical_unit"]
        alias_unit = host["alias_unit"]
        db_port = host["db_port"]
        profile = self.profiles[name]
        ops_ssh = self.ssh_by_host[name]["ops"]
        nosudo_ssh = self.ssh_by_host[name]["nosudo"]

        # 1. /api/remote/access/get suggests SSH connections matching profile.host
        # (case-insensitive, host only, ignoring port) and excludes other hosts.
        initial_get = self.ok("/api/remote/access/get", {"profile_id": profile["id"]})
        self.assertIsNone(initial_get["access"])
        suggestions = initial_get["suggestions"]
        suggested_ids = sorted(item["ssh_connection_id"] for item in suggestions)
        self.assertEqual(suggested_ids, sorted(self.all_loopback_ssh_ids))
        self.assertNotIn(self.other_host_ssh_id, suggested_ids)
        self.assertTrue(all(item["reason"] == "same_host" for item in suggestions))

        # 2. Save link (ops, unit=None for systemd detection) and read /api/remote/service.
        saved = self.ok("/api/remote/access/save", {
            "profile_id": profile["id"],
            "ssh_connection_id": ops_ssh["id"],
            "unit": None,
            "expect_revision": None,
        })
        access = saved["access"]
        self.assertTrue(access["valid"])
        rev = access["revision"]

        report = self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(report.get("schema"), "remote-service-1.1")
        self.assertEqual(report.get("state"), "ready", self._redact(report))
        self.assertIs(report.get("systemd"), True)
        self.assertEqual((report.get("ssh") or {}).get("host_key"), "trusted")
        self.assertEqual(report.get("unit"), canonical)
        svc = report.get("service")
        self.assertIsNotNone(svc)
        self.assertEqual(svc.get("unit"), canonical)
        self.assertEqual(svc.get("load_state"), "loaded")
        self.assertEqual(svc.get("active_state"), "active")
        self.assertEqual(svc.get("sub_state"), "running")
        initial_pid = svc.get("main_pid")
        self.assertTrue(type(initial_pid) is int and initial_pid > 0, self._redact(svc))
        initial_restarts = svc.get("restarts")

        if alias_unit:
            # On MariaDB, mysqld.service and mysql.service are aliases for mariadb.service;
            # parse_show deduplicates to the single canonical unit.
            self.assertEqual(
                [u["unit"] for u in report.get("units") or ()],
                [canonical],
            )

        proof = report.get("proof") or {}
        checks = {c["id"]: c for c in proof.get("checks") or ()}
        self.assertEqual([c["id"] for c in proof.get("checks") or ()], ["pid", "start_time", "hostname"])
        self.assertIs(checks["start_time"]["ok"], True, self._redact(proof))
        self.assertIs(checks["hostname"]["ok"], True, self._redact(proof))
        if host["expected_proof"] == "proved":
            self.assertEqual(proof.get("status"), "proved", self._redact(proof))
            self.assertIs(checks["pid"]["ok"], True, self._redact(proof))
            self.assertIn("performance_schema", checks["pid"].get("detail") or "")
            self.assertIn(str(initial_pid), checks["pid"].get("detail") or "")
        else:
            self.assertEqual(proof.get("status"), "warning", self._redact(proof))
            self.assertIsNone(checks["pid"]["ok"], self._redact(proof))
            self.assertTrue(
                (proof.get("detail") or "").startswith(
                    "Enable performance_schema, or add ops to the group that can read "
                ),
                self._redact(proof),
            )
            self.assertIn(".pid", proof.get("detail") or "", self._redact(proof))

        sudo = report.get("sudo") or {}
        expected_sudoers_ops = (
            "ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart %s, "
            "/usr/bin/systemctl start %s, /usr/bin/systemctl stop %s, "
            "/usr/bin/systemctl start --no-block %s"
            % (canonical, canonical, canonical, canonical)
        )
        self.assertEqual(sudo.get("status"), "ok", self._redact(sudo))
        self.assertEqual(sudo.get("sudoers_line"), expected_sudoers_ops)
        self.assertNotIn(" -- ", sudo.get("sudoers_line") or "")

        # 3. /api/remote/check with profile_id gives the same proof and sudo result.
        check_report = self.ok("/api/remote/check", {"profile_id": profile["id"]})
        self.assertEqual(check_report.get("state"), "ready", self._redact(check_report))
        self.assertEqual(check_report.get("unit"), canonical)
        self.assertEqual((check_report.get("service") or {}).get("main_pid"), initial_pid)
        self.assertEqual(check_report.get("proof"), proof)
        self.assertEqual(check_report.get("sudo"), sudo)

        # 3b. On MariaDB, saving an alias unit (mysql.service) still resolves to
        # the canonical unit (mariadb.service) everywhere.
        if alias_unit:
            saved = self.ok("/api/remote/access/save", {
                "profile_id": profile["id"],
                "ssh_connection_id": ops_ssh["id"],
                "unit": alias_unit,
                "expect_revision": self._current_revision(profile["id"]),
            })
            rev = saved["access"]["revision"]
            alias_report = self.ok("/api/remote/service", {"connection": conn_for(profile)})
            self.assertEqual(alias_report.get("state"), "ready", self._redact(alias_report))
            self.assertEqual(alias_report.get("unit"), canonical)
            self.assertEqual((alias_report.get("service") or {}).get("unit"), canonical)
            self.assertEqual((alias_report.get("sudo") or {}).get("status"), "ok")
            self.assertEqual((alias_report.get("sudo") or {}).get("sudoers_line"), expected_sudoers_ops)

        # 4. Link nosudo instead: sudo status is denied.
        saved = self.ok("/api/remote/access/save", {
            "profile_id": profile["id"],
            "ssh_connection_id": nosudo_ssh["id"],
            "unit": canonical,
            "expect_revision": self._current_revision(profile["id"]),
        })
        rev = saved["access"]["revision"]
        nosudo_report = self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(nosudo_report.get("state"), "ready", self._redact(nosudo_report))
        self.assertEqual(nosudo_report.get("unit"), canonical)
        nosudo_sudo = nosudo_report.get("sudo") or {}
        self.assertEqual(nosudo_sudo.get("status"), "denied", self._redact(nosudo_sudo))
        self.assertEqual(
            nosudo_sudo.get("detail"),
            "nosudo cannot run systemctl restart %s through sudo without a password on this host." % canonical,
        )
        self.assertEqual(
            nosudo_sudo.get("sudoers_line"),
            "nosudo ALL=(root) NOPASSWD: /usr/bin/systemctl restart %s, "
            "/usr/bin/systemctl start %s, /usr/bin/systemctl stop %s, "
            "/usr/bin/systemctl start --no-block %s"
            % (canonical, canonical, canonical, canonical),
        )
        self.assertNotIn(" -- ", nosudo_sudo.get("sudoers_line") or "")

        # 5. Change the profile's port and save it: state invalid_link; then restore.
        changed_profile = self.ok("/api/profiles/save", {
            "id": profile["id"],
            "value": self._profile_value(name, db_port + 100),
            "password": self.db_password,
            "remember_password": True,
        })
        self.assertFalse(self.ok("/api/remote/access/get", {"profile_id": profile["id"]})["access"]["valid"])
        invalid_svc = self.ok("/api/remote/service", {"connection": conn_for(changed_profile)})
        self.assertEqual(invalid_svc.get("state"), "invalid_link", self._redact(invalid_svc))
        invalid_chk = self.ok("/api/remote/check", {"profile_id": profile["id"]})
        self.assertEqual(invalid_chk.get("state"), "invalid_link", self._redact(invalid_chk))

        profile = self.ok("/api/profiles/save", {
            "id": profile["id"],
            "value": self._profile_value(name, db_port),
            "password": self.db_password,
            "remember_password": True,
        })
        self.profiles[name] = profile
        self.assertTrue(self.ok("/api/remote/access/get", {"profile_id": profile["id"]})["access"]["valid"])

        # 6. Delete the link: state no_link.
        deleted = self.ok("/api/remote/access/delete", {
            "profile_id": profile["id"],
            "expect_revision": self._current_revision(profile["id"]),
        })
        self.assertEqual(deleted, {"deleted": True})
        no_link_svc = self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(no_link_svc.get("state"), "no_link")
        self.assertIsNone(no_link_svc.get("ssh"))
        no_link_chk = self.ok("/api/remote/check", {"profile_id": profile["id"]})
        self.assertEqual(no_link_chk.get("state"), "no_link")

        # 7. SSH connection to the same host with untrusted host key: state ssh_error.
        self._assert_untrusted_host_key_ssh_error(host)

        # 8. Invalid unit names answer 400 and save/run nothing.
        for bad_unit in ("mysql.service;id", "-H", "a" * 201, "a" * 201 + ".service"):
            status, body = self.post("/api/remote/access/save", {
                "profile_id": profile["id"],
                "ssh_connection_id": ops_ssh["id"],
                "unit": bad_unit,
                "expect_revision": None,
            })
            self.assertEqual(status, 400, "unit %r gave %d: %s" % (bad_unit, status, self._redact(body)))
            self.assertIsNone(self.ok("/api/remote/access/get", {"profile_id": profile["id"]})["access"])

        # 9. Re-link ops and verify MainPID and restarts are unchanged (nothing restarted).
        relinked = self.ok("/api/remote/access/save", {
            "profile_id": profile["id"],
            "ssh_connection_id": ops_ssh["id"],
            "unit": canonical,
            "expect_revision": None,
        })
        final_rev = relinked["access"]["revision"]
        final_report = self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(final_report.get("state"), "ready", self._redact(final_report))
        final_svc = final_report.get("service") or {}
        self.assertEqual(final_svc.get("active_state"), "active")
        self.assertEqual(final_svc.get("main_pid"), initial_pid)
        self.assertEqual(final_svc.get("restarts"), initial_restarts)
        self.ok("/api/remote/access/delete", {
            "profile_id": profile["id"],
            "expect_revision": self._current_revision(profile["id"]),
        })

    def test_01_mysql80_remote_service(self):
        self._exercise_host(HOSTS[0])

    def test_02_mariadb1011_remote_service(self):
        self._exercise_host(HOSTS[1])


if __name__ == "__main__":
    unittest.main()
