"""Live suite: Remote management Phase 2 systemd service actions against real containers.

Drives POST /api/remote/action/plan and /api/remote/action/run through the real
WorkspaceServer HTTP handler against the standalone systemd lab containers
(scripts/remote-lab.sh: mf-remote-mysql80 on 127.0.0.1:22281/33281 with
performance_schema ON and mysql.service; mf-remote-mariadb1011 on
127.0.0.1:22282/33282 with performance_schema OFF and mariadb.service):

- MySQL 8.0 (proved):
  - service_restart: PID and start time change, SQL answers, re-proved live,
    audit recorded.
  - Replayed review token: refused with status='refused', outcome='review',
    step outcome='not_sent', MainPID unchanged.
  - service_stop: service becomes inactive (MainPID 0) and SQL does not answer.
  - service_start: planned via persisted last_proved, service returns active
    with MainPID > 0, SQL answers, re-proved live.
  - Production profile typed_guard: wrong typed value refused without running.
  - Read-only connection: plan refused with HTTP 400 code='read_only' and no
    review token; MainPID unchanged.
  - nosudo user: plan refused with HTTP 400 code='sudo_denied' with suggested
    sudoers_line and no review token; MainPID unchanged.
- MariaDB 10.11 (performance_schema OFF -> warning proof):
  - service_restart and service_stop plans refused with HTTP 400
    code='proof_warning' and no review token; MainPID unchanged.

Run: scripts/live-tests.sh remote (or MYFLAMES_LIVE_LABS=1 with remote-lab up)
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
from _lab import REPO, conn_for, redact, require_live  # noqa: E402

MYSQL_HOST = {
    "name": "mysql80",
    "container": "mf-remote-mysql80",
    "ssh_port": 22281,
    "db_port": 33281,
    "unit": "mysql.service",
}

MARIADB_HOST = {
    "name": "mariadb1011",
    "container": "mf-remote-mariadb1011",
    "ssh_port": 22282,
    "db_port": 33282,
    "unit": "mariadb.service",
}

HOSTS = (MYSQL_HOST, MARIADB_HOST)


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


class RemoteServiceActionsLiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        require_live()
        cls.key_path, cls.db_user, cls.db_password = _check_lab_up()
        cls.home = tempfile.mkdtemp(prefix="mf-live-remote-actions-")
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
            cls.profiles = {}
            for host in HOSTS:
                name = host["name"]
                cls.ssh_by_host[name] = {}
                for user in ("ops", "nosudo"):
                    cls.ssh_by_host[name][user] = cls._save_ssh_and_trust(
                        cls.server,
                        "actions-%s-%s" % (name, user),
                        "127.0.0.1",
                        host["ssh_port"],
                        user,
                        cls.key_path,
                    )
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
        # Ensure mysql.service is running if a test failed while stopped.
        try:
            subprocess.run(
                ["docker", "exec", MYSQL_HOST["container"], "systemctl", "start", MYSQL_HOST["unit"]],
                capture_output=True,
                timeout=30,
                check=False,
            )
        except Exception:
            pass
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
    def _profile_value(cls, host_name, port, conn_type="development", read_only=False):
        return {
            "name": "actions-%s" % host_name,
            "host": "127.0.0.1",
            "port": port,
            "user": cls.db_user,
            "ssl_mode": "PREFERRED",
            "ssl_ca": "",
            "type": conn_type,
            "read_only": read_only,
        }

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

    def _link(self, host_name, user, unit=None):
        profile = self.profiles[host_name]
        ssh_rec = self.ssh_by_host[host_name][user]
        cur = self.ok("/api/remote/access/get", {"profile_id": profile["id"]})["access"]
        rev = cur["revision"] if cur else None
        return self.ok("/api/remote/access/save", {
            "profile_id": profile["id"],
            "ssh_connection_id": ssh_rec["id"],
            "unit": unit,
            "expect_revision": rev,
        })["access"]

    def _plan_payload(self, profile, action):
        return {
            "connection": conn_for(profile),
            "profile_id": profile["id"],
            "action": action,
            "options": {},
        }

    def _run_payload(self, profile, planned, typed=None):
        return {
            "connection": conn_for(profile),
            "profile_id": profile["id"],
            "action": planned["action"],
            "options": {},
            "review_token": planned["review_token"],
            "typed": typed,
            "progress_id": planned["progress_id"],
        }

    def _sql_answers(self, db_port):
        from myflames.connector import ConnectorError, MySQLConnection
        try:
            conn = MySQLConnection(
                host="127.0.0.1",
                port=db_port,
                user=self.db_user,
                password=self.db_password,
                ssl_mode="PREFERRED",
                connect_timeout=3,
            )
            rows = conn.query_rows("SELECT 1")
            return bool(rows and str(rows[0][0]) == "1")
        except (ConnectorError, OSError):
            return False

    def test_01_mysql80_restart_replay_stop_start_and_refusals(self):
        name = MYSQL_HOST["name"]
        unit = MYSQL_HOST["unit"]
        db_port = MYSQL_HOST["db_port"]
        profile = self.profiles[name]

        # 1. Link ops and verify remote-service-1.1 report establishes last_proved.
        self._link(name, "ops", unit=None)
        initial_report = self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(initial_report.get("schema"), "remote-service-1.1")
        self.assertEqual(initial_report.get("state"), "ready", self._redact(initial_report))
        self.assertEqual(initial_report.get("unit"), unit)
        self.assertEqual((initial_report.get("proof") or {}).get("status"), "proved", self._redact(initial_report))
        self.assertTrue((initial_report.get("last_proved") or {}).get("valid"), self._redact(initial_report))
        verbs = (initial_report.get("sudo") or {}).get("verbs") or {}
        for verb in ("restart", "start", "stop"):
            self.assertEqual((verbs.get(verb) or {}).get("status"), "ok", self._redact(verbs))

        initial_svc = initial_report["service"]
        initial_pid = initial_svc["main_pid"]
        initial_started = initial_svc["started_at"]
        self.assertTrue(isinstance(initial_pid, int) and initial_pid > 0)
        self.assertTrue(initial_started)

        # 2. Restart through /api/remote/action/plan and /run.
        restart_plan = self.ok("/api/remote/action/plan", self._plan_payload(profile, "service_restart"))
        self.assertEqual(restart_plan["schema"], "remote-action-plan-1.0")
        self.assertEqual(restart_plan["action"], "service_restart")
        self.assertEqual(restart_plan["unit"], unit)
        self.assertEqual(
            restart_plan["commands"][0]["argv"],
            ["sudo", "-n", "--", "systemctl", "restart", unit],
        )
        self.assertEqual(restart_plan["proof"]["mode"], "live")
        self.assertEqual(restart_plan["proof"]["status"], "proved")
        self.assertEqual(restart_plan["sudo"]["status"], "ok")
        self.assertEqual(restart_plan["sudo"]["verb"], "restart")
        self.assertIsNone(restart_plan["typed_guard"])

        restart_run_payload = self._run_payload(profile, restart_plan, typed=None)
        restart_res = self.ok("/api/remote/action/run", restart_run_payload)
        self.assertEqual(restart_res["schema"], "remote-action-result-1.0")
        self.assertEqual(restart_res["status"], "done", self._redact(restart_res))
        self.assertEqual(restart_res["outcome"], "ok", self._redact(restart_res))
        self.assertEqual(restart_res["steps"][0]["outcome"], "ok")
        self.assertEqual(restart_res["steps"][0]["exit_code"], 0)
        self.assertEqual((restart_res["steps"][0]["verification"] or {}).get("state"), "verified")
        self.assertIsNotNone(restart_res["audit_id"])

        after_restart = restart_res["after_report"] or self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(after_restart.get("schema"), "remote-service-1.1")
        self.assertEqual((after_restart.get("proof") or {}).get("status"), "proved", self._redact(after_restart))
        restarted_svc = after_restart["service"]
        restarted_pid = restarted_svc["main_pid"]
        restarted_started = restarted_svc["started_at"]
        self.assertEqual(restarted_svc["active_state"], "active")
        self.assertNotEqual(restarted_pid, initial_pid, "MainPID did not change across restart")
        self.assertNotEqual(restarted_started, initial_started, "started_at did not change across restart")
        self.assertTrue(self._sql_answers(db_port))

        # 3. Replaying the consumed review token is refused without touching the service.
        replay_res = self.ok("/api/remote/action/run", restart_run_payload)
        self.assertEqual(replay_res["status"], "refused", self._redact(replay_res))
        self.assertEqual(replay_res["outcome"], "review", self._redact(replay_res))
        self.assertEqual(replay_res["steps"][0]["outcome"], "not_sent")
        after_replay = self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(after_replay["service"]["main_pid"], restarted_pid)

        # 4. Stop through /api/remote/action/plan and /run: inactive and SQL down.
        stop_plan = self.ok("/api/remote/action/plan", self._plan_payload(profile, "service_stop"))
        self.assertEqual(
            stop_plan["commands"][0]["argv"],
            ["sudo", "-n", "--", "systemctl", "stop", unit],
        )
        self.assertEqual(stop_plan["sudo"]["verb"], "stop")
        stop_res = self.ok("/api/remote/action/run", self._run_payload(profile, stop_plan, typed=None))
        self.assertEqual(stop_res["status"], "done", self._redact(stop_res))
        self.assertEqual(stop_res["outcome"], "ok", self._redact(stop_res))
        self.assertEqual(stop_res["steps"][0]["outcome"], "ok")
        self.assertEqual((stop_res["steps"][0]["verification"] or {}).get("state"), "verified")

        stopped_report = stop_res["after_report"] or self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertIn(stopped_report["service"]["active_state"], ("inactive", "failed"))
        self.assertEqual(stopped_report["service"]["main_pid"], 0)
        self.assertFalse(self._sql_answers(db_port), "SQL still answered after service_stop")

        # 5. Start through /api/remote/action/plan and /run: uses persisted last_proved,
        # returns active with SQL answering and live proof re-established.
        start_plan = self.ok("/api/remote/action/plan", self._plan_payload(profile, "service_start"))
        self.assertEqual(
            start_plan["commands"][0]["argv"],
            ["sudo", "-n", "--", "systemctl", "start", unit],
        )
        self.assertEqual(start_plan["proof"]["mode"], "last_proved")
        self.assertEqual(start_plan["proof"]["status"], "proved")
        self.assertEqual(start_plan["sudo"]["verb"], "start")

        start_res = self.ok("/api/remote/action/run", self._run_payload(profile, start_plan, typed=None))
        self.assertEqual(start_res["status"], "done", self._redact(start_res))
        self.assertEqual(start_res["outcome"], "ok", self._redact(start_res))
        self.assertEqual(start_res["steps"][0]["outcome"], "ok")
        self.assertEqual((start_res["steps"][0]["verification"] or {}).get("state"), "verified")

        started_report = start_res["after_report"] or self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(started_report["service"]["active_state"], "active")
        self.assertEqual(started_report["service"]["sub_state"], "running")
        started_pid = started_report["service"]["main_pid"]
        self.assertTrue(isinstance(started_pid, int) and started_pid > 0)
        self.assertNotEqual(started_pid, restarted_pid)
        self.assertEqual((started_report.get("proof") or {}).get("status"), "proved", self._redact(started_report))
        self.assertTrue(self._sql_answers(db_port))

        # 6. Production profile requires typed_guard matching profile name.
        prod_profile = self.ok("/api/profiles/save", {
            "id": profile["id"],
            "value": self._profile_value(name, db_port, conn_type="production", read_only=False),
            "password": self.db_password,
            "remember_password": True,
        })
        self.profiles[name] = prod_profile
        prod_plan = self.ok("/api/remote/action/plan", self._plan_payload(prod_profile, "service_restart"))
        self.assertEqual(prod_plan["typed_guard"], prod_profile["name"])
        wrong_typed = self.ok("/api/remote/action/run", self._run_payload(prod_profile, prod_plan, typed="wrong-name"))
        self.assertEqual(wrong_typed["status"], "refused", self._redact(wrong_typed))
        self.assertEqual(wrong_typed["outcome"], "typed_guard", self._redact(wrong_typed))
        self.assertEqual(wrong_typed["steps"][0]["outcome"], "not_sent")
        self.post("/api/review/revoke", {"token": prod_plan["review_token"]})

        # 7. Read-only connection is refused at plan with HTTP 400 and no token.
        ro_profile = self.ok("/api/profiles/save", {
            "id": profile["id"],
            "value": self._profile_value(name, db_port, conn_type="development", read_only=True),
            "password": self.db_password,
            "remember_password": True,
        })
        self.profiles[name] = ro_profile
        for action in ("service_restart", "service_stop"):
            status, body = self.post("/api/remote/action/plan", self._plan_payload(ro_profile, action))
            self.assertEqual(status, 400, self._redact(body))
            self.assertEqual(body.get("code"), "read_only", self._redact(body))
            self.assertNotIn("review_token", body)

        # Restore writable development profile.
        profile = self.ok("/api/profiles/save", {
            "id": profile["id"],
            "value": self._profile_value(name, db_port, conn_type="development", read_only=False),
            "password": self.db_password,
            "remember_password": True,
        })
        self.profiles[name] = profile

        # 8. nosudo user is refused at plan with HTTP 400 code='sudo_denied' and sudoers_line.
        self._link(name, "nosudo", unit=unit)
        for action in ("service_restart", "service_stop"):
            status, body = self.post("/api/remote/action/plan", self._plan_payload(profile, action))
            self.assertEqual(status, 400, self._redact(body))
            self.assertEqual(body.get("code"), "sudo_denied", self._redact(body))
            self.assertNotIn("review_token", body)
            self.assertIn("nosudo", body.get("sudoers_line") or "")
            self.assertIn(unit, body.get("sudoers_line") or "")
            self.assertNotIn(" -- ", body.get("sudoers_line") or "")

        # Verify MainPID never changed across typed-guard, read-only, and nosudo refusals.
        self._link(name, "ops", unit=unit)
        final_report = self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(final_report["service"]["main_pid"], started_pid)

    def test_02_mariadb1011_warning_proof_refusal(self):
        name = MARIADB_HOST["name"]
        unit = MARIADB_HOST["unit"]
        profile = self.profiles[name]

        self._link(name, "ops", unit=None)
        report = self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(report.get("state"), "ready", self._redact(report))
        self.assertEqual(report.get("unit"), unit)
        self.assertEqual((report.get("proof") or {}).get("status"), "warning", self._redact(report))
        initial_pid = report["service"]["main_pid"]
        self.assertTrue(isinstance(initial_pid, int) and initial_pid > 0)

        for action in ("service_restart", "service_stop"):
            status, body = self.post("/api/remote/action/plan", self._plan_payload(profile, action))
            self.assertEqual(status, 400, self._redact(body))
            self.assertEqual(body.get("code"), "proof_warning", self._redact(body))
            self.assertNotIn("review_token", body)

        after = self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(after["service"]["main_pid"], initial_pid)

    def test_03_failed_verification_does_not_record_last_proved(self):
        name = MYSQL_HOST["name"]
        unit = MYSQL_HOST["unit"]
        db_port = MYSQL_HOST["db_port"]
        profile = self.profiles[name]
        ops_ssh = self.ssh_by_host[name]["ops"]

        # Start with a clean link whose last_proved is None.
        cur = self.ok("/api/remote/access/get", {"profile_id": profile["id"]})["access"]
        if cur is not None:
            self.ok("/api/remote/access/delete", {
                "profile_id": profile["id"],
                "expect_revision": cur["revision"],
            })
        self.ok("/api/remote/access/save", {
            "profile_id": profile["id"],
            "ssh_connection_id": ops_ssh["id"],
            "unit": unit,
            "expect_revision": None,
        })
        self.assertIsNone(self.server.store.remote_access_get(profile["id"])["last_proved"])

        planned = self.ok("/api/remote/action/plan", self._plan_payload(profile, "service_restart"))
        self.assertIsNone(self.server.store.remote_access_get(profile["id"])["last_proved"])
        before_audit_ids = {rec["id"] for rec in self.server.store.audit_records()}

        run_result = {}
        run_error = []

        def do_run():
            try:
                run_result["status"], run_result["body"] = self.post(
                    "/api/remote/action/run",
                    self._run_payload(profile, planned, typed=None),
                )
            except BaseException as exc:
                run_error.append(exc)

        worker = threading.Thread(target=do_run, daemon=True)
        try:
            worker.start()

            # Wait until on_spawn stamps spawned_at on the pending audit row,
            # while the real systemctl restart mysql.service is executing.
            spawned = False
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline and worker.is_alive():
                for rec in self.server.store.audit_records():
                    if rec["id"] in before_audit_ids:
                        continue
                    target = rec.get("target") or {}
                    if target.get("action") == "service_restart" and target.get("spawned_at"):
                        spawned = True
                        break
                if spawned:
                    break
                time.sleep(0.02)
            self.assertTrue(spawned, "service_restart did not record spawned_at within 30s")

            # Mutate a non-transport SSH metadata field (remote_dir) while the
            # real restart is in flight so verification poll_guard fails on
            # ssh_record_hash drift without clearing last_proved via transport edit.
            self.ok("/api/ssh/connections/save", {
                "connection": {
                    "id": ops_ssh["id"],
                    "name": ops_ssh["name"],
                    "host": "127.0.0.1",
                    "port": MYSQL_HOST["ssh_port"],
                    "user": "ops",
                    "auth": "key",
                    "key_path": self.key_path,
                    "remote_dir": "/tmp",
                    "local_dir": "",
                }
            })

            worker.join(timeout=180)
            self.assertFalse(worker.is_alive(), "service_restart run thread did not finish")
            if run_error:
                raise run_error[0]

            self.assertEqual(run_result["status"], 200, self._redact(run_result.get("body")))
            body = run_result["body"]
            # A failed verification is a failed result (the command itself exited 0).
            self.assertEqual(body["status"], "failed", self._redact(body))
            self.assertEqual(body["outcome"], "failed", self._redact(body))
            self.assertEqual(body["steps"][0]["outcome"], "ok", self._redact(body))
            self.assertEqual(body["steps"][0]["exit_code"], 0, self._redact(body))
            ver = body["steps"][0]["verification"] or {}
            self.assertEqual(ver.get("state"), "failed", self._redact(body))
            self.assertIsNone(body.get("after_report"), self._redact(body))
            self.assertIsNone(
                self.server.store.remote_access_get(profile["id"])["last_proved"],
                "failed verification must never record last_proved",
            )
        finally:
            self.ok("/api/ssh/connections/save", {
                "connection": {
                    "id": ops_ssh["id"],
                    "name": ops_ssh["name"],
                    "host": "127.0.0.1",
                    "port": MYSQL_HOST["ssh_port"],
                    "user": "ops",
                    "auth": "key",
                    "key_path": self.key_path,
                    "remote_dir": "",
                    "local_dir": "",
                }
            })
            # Wait for mysql.service to finish coming back up after the restart.
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline and not self._sql_answers(db_port):
                time.sleep(0.5)
            self.assertTrue(self._sql_answers(db_port), "mysql80 SQL did not recover after restart")

    def test_04_ssh_port_edit_clears_proof_and_refuses_actions(self):
        name = MYSQL_HOST["name"]
        unit = MYSQL_HOST["unit"]
        profile = self.profiles[name]
        ops_ssh = self.ssh_by_host[name]["ops"]

        # 1. Establish live proof and saved last_proved on the real mysql80 SSH port.
        self._link(name, "ops", unit=unit)
        before_report = self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(before_report.get("state"), "ready", self._redact(before_report))
        self.assertEqual((before_report.get("proof") or {}).get("status"), "proved", self._redact(before_report))
        self.assertTrue((before_report.get("last_proved") or {}).get("valid"), self._redact(before_report))
        initial_pid = before_report["service"]["main_pid"]
        rev_before = self.ok("/api/remote/access/get", {"profile_id": profile["id"]})["access"]["revision"]

        # 2. Plan service_restart before editing the SSH connection's port.
        planned = self.ok("/api/remote/action/plan", self._plan_payload(profile, "service_restart"))

        try:
            # 3. Edit the SSH connection's port to the MariaDB container's trusted SSH port.
            self.ok("/api/ssh/connections/save", {
                "connection": {
                    "id": ops_ssh["id"],
                    "name": ops_ssh["name"],
                    "host": "127.0.0.1",
                    "port": MARIADB_HOST["ssh_port"],
                    "user": "ops",
                    "auth": "key",
                    "key_path": self.key_path,
                    "remote_dir": "",
                    "local_dir": "",
                }
            })

            # Editing the SSH transport clears saved last_proved and bumps revision.
            after_edit = self.server.store.remote_access_get(profile["id"])
            self.assertIsNone(after_edit["last_proved"])
            self.assertGreater(after_edit["revision"], rev_before)

            # The previously planned review token is refused without sending anything.
            run_res = self.ok("/api/remote/action/run", self._run_payload(profile, planned, typed=None))
            self.assertEqual(run_res["status"], "refused", self._redact(run_res))
            self.assertEqual(run_res["steps"][0]["outcome"], "not_sent", self._redact(run_res))

            # Reading /api/remote/service against the edited SSH port cannot prove the
            # wrong host and never records last_proved; planning actions refuses.
            wrong_report = self.ok("/api/remote/service", {"connection": conn_for(profile)})
            self.assertNotEqual((wrong_report.get("proof") or {}).get("status"), "proved", self._redact(wrong_report))
            self.assertIsNone(self.server.store.remote_access_get(profile["id"])["last_proved"])
            for action in ("service_restart", "service_stop"):
                status, body = self.post("/api/remote/action/plan", self._plan_payload(profile, action))
                self.assertEqual(status, 400, self._redact(body))
                self.assertNotIn("review_token", body)
        finally:
            # Restore the original SSH port and re-link.
            self.ok("/api/ssh/connections/save", {
                "connection": {
                    "id": ops_ssh["id"],
                    "name": ops_ssh["name"],
                    "host": "127.0.0.1",
                    "port": MYSQL_HOST["ssh_port"],
                    "user": "ops",
                    "auth": "key",
                    "key_path": self.key_path,
                    "remote_dir": "",
                    "local_dir": "",
                }
            })
            self._link(name, "ops", unit=unit)

        restored = self.ok("/api/remote/service", {"connection": conn_for(profile)})
        self.assertEqual(restored.get("state"), "ready", self._redact(restored))
        self.assertEqual((restored.get("proof") or {}).get("status"), "proved", self._redact(restored))
        self.assertTrue((restored.get("last_proved") or {}).get("valid"), self._redact(restored))
        self.assertEqual(restored["service"]["main_pid"], initial_pid)


if __name__ == "__main__":
    unittest.main()
