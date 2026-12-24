"""Live suite: Remote management Phase 3 cluster actions against real systemd clusters.

Drives POST /api/remote/action/plan and /api/remote/action/run through the real
WorkspaceServer HTTP handler against the 3-node systemd cluster labs managed by
scripts/remote-cluster-lab.sh:

- MariaDB 10.11 Galera (mf-rgal-1..3, SSH 22291-22293, DB 33291-33293, mariadb.service):
  - galera_rolling_restart: sequential 1-by-1 restart with Primary/Synced
    verification and changed MainPID on every node.
  - service_stop on one member, quorum refusal when a peer is down
    (service_stop, service_restart, galera_rolling_restart all refused), then
    galera_rejoin restoring 3/Primary/Synced.
  - Ordered full clean stop (3 -> 2 -> 1), missing_ack refusal,
    safe_to_bootstrap=0 refusal on node 2, sha256 checksums proving the app
    never edits grastate.dat, galera_bootstrap via galera_new_cluster on the
    highest-seqno safe_to_bootstrap=1 node (node 1), and galera_rejoin on
    peers 2 and 3 restoring 3/Primary/Synced.
- MySQL 8.4 InnoDB Cluster mfric (mf-ric-1..3, SSH 22294-22296, DB 33294-33296, mysqld.service):
  - ic_restart_member on a SECONDARY: PID changes, member returns ONLINE,
    no failover warning.
  - ic_restart_member on the PRIMARY: plan carries primary failover warning,
    a different member is elected PRIMARY, restarted member returns ONLINE.
  - Refusals: group_replication_start_on_boot=OFF (gr_start_on_boot_off),
    nosudo user (sudo_denied with sudoers_line), and quorum refusal with one
    member stopped (gr_quorum_loss / gr_unhealthy_member).

Run:
  scripts/live-tests.sh remote-galera
  scripts/live-tests.sh remote-ic
  scripts/live-tests.sh remote-clusters
"""
import hashlib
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
from _lab import REPO, redact, require_live, wait_for  # noqa: E402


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

GALERA_CLUSTER_ADDRESS = "gcomm://mf-rgal-1,mf-rgal-2,mf-rgal-3"
LAB_SCRIPT = os.path.join(REPO, "scripts", "remote-cluster-lab.sh")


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
        raise unittest.SkipTest(
            "skipped by MYFLAMES_REMOTE_CLUSTER_ONLY=%s"
            % os.environ.get("MYFLAMES_REMOTE_CLUSTER_ONLY")
        )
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


def _docker_exec(container, *args, env=None, timeout=60):
    cmd = ["docker", "exec"]
    if env:
        for k in env:
            cmd.extend(["-e", k])
    cmd.append(container)
    cmd.extend(args)
    run_env = dict(os.environ)
    if env:
        run_env.update(env)
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        env=run_env,
        check=False,
    )


def setUpModule():
    require_live()


class _RemoteClusterActionsBase(unittest.TestCase):
    LAB_NAME = ""
    GROUP_NAME = ""
    NODES = ()

    @classmethod
    def setUpClass(cls):
        require_live()
        cls.key_path, cls.db_user, cls.db_password, cls.root_password = _require_cluster_up(
            cls.LAB_NAME, cls.NODES
        )
        cls.home = tempfile.mkdtemp(prefix="mf-live-rcluster-act-%s-" % cls.LAB_NAME)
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

            cls.profiles = {}
            cls.profile_list = []
            cls.ssh_ops = {}
            cls.ssh_nosudo = {}
            for node in cls.NODES:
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
                cls.profiles[name] = prof
                cls.profile_list.append(prof)
                cls.ssh_ops[name] = cls._save_ssh_and_trust(
                    cls.server, "act-%s-ops" % name, node["ssh_port"], "ops", cls.key_path
                )
                cls.ssh_nosudo[name] = cls._save_ssh_and_trust(
                    cls.server, "act-%s-nosudo" % name, node["ssh_port"], "nosudo", cls.key_path
                )

            cls._http_ok(cls.server, "/api/profiles/groups/save", {
                "name": cls.GROUP_NAME,
                "profile_ids": [p["id"] for p in cls.profile_list],
            })
            by_id = {p["id"]: p for p in cls.server.store.list("profile")}
            cls.profile_list = [by_id[p["id"]] for p in cls.profile_list]
            cls.profiles = {p["name"]: p for p in cls.profile_list}

            for node in cls.NODES:
                name = node["name"]
                prof = cls.profiles[name]
                cls._http_ok(cls.server, "/api/remote/access/save", {
                    "profile_id": prof["id"],
                    "ssh_connection_id": cls.ssh_ops[name]["id"],
                    "unit": node["unit"],
                    "expect_revision": None,
                })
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

    @classmethod
    def _http_post(cls, server, path, payload):
        conn = http.client.HTTPConnection(*server.server_address, timeout=360)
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
        for secret in (cls.db_password, cls.root_password):
            if secret and secret in raw:
                raise AssertionError("%s leaked a lab password in its response" % path)
        return response.status, json.loads(raw)

    @classmethod
    def _http_ok(cls, server, path, payload):
        status, body = cls._http_post(server, path, payload)
        if status != 200:
            raise AssertionError("%s returned %d: %s" % (path, status, cls._redact(body)))
        return body

    @classmethod
    def _save_ssh_and_trust(cls, server, name, port, user, key_path):
        saved = cls._http_ok(server, "/api/ssh/connections/save", {
            "connection": {
                "name": name,
                "host": "127.0.0.1",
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

    def group_conn(self, profile_name=None):
        prof = self.profiles[profile_name] if profile_name else self.profile_list[0]
        return {
            "profile_id": prof["id"],
            "group_name": self.GROUP_NAME,
            "host": prof["host"],
            "port": prof["port"],
            "user": prof["user"],
            "ssl_mode": prof["ssl_mode"],
            "ssl_ca": prof.get("ssl_ca", ""),
            "type": prof["type"],
            "read_only": prof["read_only"],
            "name": prof["name"],
        }

    def sql(self, db_port, query):
        from myflames.connector import MySQLConnection
        conn = MySQLConnection(
            host="127.0.0.1",
            port=db_port,
            user=self.db_user,
            password=self.db_password,
            ssl_mode="PREFERRED",
        )
        return conn.query_rows(query)

    def _plan(self, action, target_name, active_name=None, options=None):
        prof = self.profiles[target_name]
        return self.post("/api/remote/action/plan", {
            "connection": self.group_conn(active_name or target_name),
            "profile_id": prof["id"],
            "action": action,
            "options": {} if options is None else options,
        })

    def _plan_ok(self, action, target_name, active_name=None, options=None):
        status, body = self._plan(action, target_name, active_name=active_name, options=options)
        self.assertEqual(status, 200, "plan %s on %s: %s" % (action, target_name, self._redact(body)))
        return body

    def _run_ok(self, planned, active_name=None, options=None, typed=None):
        return self.ok("/api/remote/action/run", {
            "connection": self.group_conn(active_name),
            "profile_id": planned["profile_id"],
            "action": planned["action"],
            "options": {} if options is None else options,
            "review_token": planned["review_token"],
            "typed": typed,
            "progress_id": planned["progress_id"],
        })

    def _link_ssh(self, node_name, ssh_rec, unit):
        prof = self.profiles[node_name]
        cur = self.ok("/api/remote/access/get", {"profile_id": prof["id"]})["access"]
        rev = cur["revision"] if cur else None
        return self.ok("/api/remote/access/save", {
            "profile_id": prof["id"],
            "ssh_connection_id": ssh_rec["id"],
            "unit": unit,
            "expect_revision": rev,
        })["access"]


class RemoteGaleraActionsLiveTest(_RemoteClusterActionsBase):
    LAB_NAME = "galera"
    GROUP_NAME = "rcluster-galera-actions"
    NODES = GALERA_NODES

    def _prove_all(self):
        reports = {}
        for node in self.NODES:
            name = node["name"]
            rep = self.ok("/api/remote/service", {"connection": self.group_conn(name)})
            self.assertEqual(rep.get("state"), "ready", self._redact(rep))
            self.assertEqual((rep.get("proof") or {}).get("status"), "proved", self._redact(rep))
            reports[name] = rep
        return reports

    def _record_galera_recovery_facts(self):
        for node in self.NODES:
            name = node["name"]
            prof = self.profiles[name]
            self.ok("/api/live/cluster/recovery/node", {
                "connection": self.group_conn(self.NODES[0]["name"]),
                "profile_id": prof["id"],
                "ssh_connection_id": self.ssh_ops[name]["id"],
                "sftp_state_dir": "/var/lib/mysql",
                "sudo": True,
            })
        rep = self.ok("/api/live/cluster/recovery/collect", {
            "connection": self.group_conn(self.NODES[0]["name"]),
        })
        session = rep["session"]
        for node in self.NODES:
            prof = self.profiles[node["name"]]
            self.ok("/api/live/cluster/recovery/evidence", {
                "session": session,
                "node": prof["id"],
                "kind": "install",
                "facts": {
                    "kind": "systemd",
                    "unit": "mariadb.service",
                    "os_user": "mysql",
                    "datadir": "/var/lib/mysql",
                    "state_dir": "/var/lib/mysql",
                    "config": {
                        "defaults_file": None,
                        "wsrep_new_cluster": False,
                        "wsrep_cluster_address": GALERA_CLUSTER_ADDRESS,
                        "bootstrap_matches": True,
                    },
                },
            })

    def _wsrep_status(self, db_port):
        rows = self.sql(
            db_port,
            "SHOW GLOBAL STATUS WHERE Variable_name IN "
            "('wsrep_cluster_size','wsrep_cluster_status','wsrep_local_state',"
            "'wsrep_local_state_comment','wsrep_ready')",
        )
        return {str(k): str(v) for k, v in rows}

    def _wait_galera_size(self, db_ports, expected_size, timeout=90):
        def ready():
            for port in db_ports:
                try:
                    st = self._wsrep_status(port)
                except Exception:
                    return False
                if (st.get("wsrep_cluster_size") != str(expected_size)
                        or st.get("wsrep_cluster_status") != "Primary"
                        or st.get("wsrep_local_state_comment") != "Synced"
                        or st.get("wsrep_ready") != "ON"):
                    return False
            return True
        wait_for(ready, until=bool, timeout=timeout, interval=2,
                 what="Galera size %d Primary Synced" % expected_size)

    def _grastate_info(self, container):
        proc = _docker_exec(container, "cat", "/var/lib/mysql/grastate.dat")
        self.assertEqual(proc.returncode, 0, "%s: failed reading grastate.dat: %s" % (container, proc.stderr))
        raw = proc.stdout
        digest = hashlib.sha256(raw).hexdigest()
        parsed = {}
        for line in raw.decode("utf-8", "replace").splitlines():
            if ":" in line and not line.lstrip().startswith("#"):
                k, _, v = line.partition(":")
                parsed[k.strip()] = v.strip()
        return digest, parsed

    def _ensure_galera_healthy(self):
        proc = subprocess.run(
            ["bash", LAB_SCRIPT, "check", "galera"],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode == 0:
            return
        for node in self.NODES:
            _docker_exec(node["name"], "systemctl", "stop", "mariadb.service", timeout=45)
        _docker_exec(
            "mf-rgal-1",
            "sh",
            "-c",
            "if [ -f /var/lib/mysql/grastate.dat ]; then "
            "sed -i 's/^safe_to_bootstrap:.*/safe_to_bootstrap: 1/' /var/lib/mysql/grastate.dat; fi",
        )
        _docker_exec("mf-rgal-1", "/usr/bin/galera_new_cluster", timeout=90)
        self._wait_galera_size([self.NODES[0]["db_port"]], 1, timeout=90)
        _docker_exec("mf-rgal-2", "systemctl", "start", "mariadb.service", timeout=90)
        self._wait_galera_size([self.NODES[0]["db_port"], self.NODES[1]["db_port"]], 2, timeout=90)
        _docker_exec("mf-rgal-3", "systemctl", "start", "mariadb.service", timeout=90)
        self._wait_galera_size([n["db_port"] for n in self.NODES], 3, timeout=90)

    def test_01_galera_rolling_restart(self):
        self._ensure_galera_healthy()
        before = self._prove_all()
        before_pids = {name: rep["service"]["main_pid"] for name, rep in before.items()}

        order_names = ["mf-rgal-2", "mf-rgal-3", "mf-rgal-1"]
        order_ids = [self.profiles[n]["id"] for n in order_names]
        planned = self._plan_ok(
            "galera_rolling_restart",
            target_name="mf-rgal-1",
            active_name="mf-rgal-1",
            options={"order": order_ids},
        )
        self.assertEqual(planned["schema"], "remote-action-plan-1.0")
        self.assertEqual(planned["action"], "galera_rolling_restart")
        self.assertIsNone(planned["typed_guard"])
        self.assertEqual([c["profile_id"] for c in planned["commands"]], order_ids)
        for cmd in planned["commands"]:
            self.assertEqual(cmd["argv"], ["sudo", "-n", "--", "systemctl", "restart", "mariadb.service"])

        res = self._run_ok(planned, active_name="mf-rgal-1", options={"order": order_ids}, typed=None)
        self.assertEqual(res["schema"], "remote-action-result-1.0")
        self.assertEqual(res["status"], "done", self._redact(res))
        self.assertEqual(res["outcome"], "ok", self._redact(res))
        self.assertEqual([s["profile_id"] for s in res["steps"]], order_ids)
        for step in res["steps"]:
            self.assertEqual(step["outcome"], "ok", self._redact(step))
            self.assertEqual(step["exit_code"], 0, self._redact(step))
            ver = step["verification"] or {}
            self.assertEqual(ver.get("state"), "verified", self._redact(step))
            self.assertEqual(ver.get("cluster_status"), "Primary", self._redact(step))
            self.assertEqual(ver.get("local_state"), 4, self._redact(step))
            self.assertEqual(ver.get("cluster_size"), 3, self._redact(step))

        after = self._prove_all()
        for name in order_names:
            self.assertNotEqual(
                after[name]["service"]["main_pid"],
                before_pids[name],
                "%s MainPID did not change during rolling restart" % name,
            )
        self._wait_galera_size([n["db_port"] for n in self.NODES], 3, timeout=60)

    def test_02_galera_stop_quorum_refusal_and_rejoin(self):
        self._ensure_galera_healthy()
        self._prove_all()
        self._record_galera_recovery_facts()
        try:
            # 1. Stop node 3 through /api/remote/action/plan and /run.
            stop_plan = self._plan_ok("service_stop", target_name="mf-rgal-3", active_name="mf-rgal-1")
            self.assertEqual(
                stop_plan["commands"][0]["argv"],
                ["sudo", "-n", "--", "systemctl", "stop", "mariadb.service"],
            )
            stop_res = self._run_ok(stop_plan, active_name="mf-rgal-1", typed=None)
            self.assertEqual(stop_res["status"], "done", self._redact(stop_res))
            self.assertEqual(stop_res["outcome"], "ok", self._redact(stop_res))
            self.assertEqual((stop_res["steps"][0]["verification"] or {}).get("state"), "verified")

            self._wait_galera_size([self.NODES[0]["db_port"], self.NODES[1]["db_port"]], 2, timeout=60)
            p1_pid = self.ok("/api/remote/service", {"connection": self.group_conn("mf-rgal-1")})["service"]["main_pid"]
            p2_pid = self.ok("/api/remote/service", {"connection": self.group_conn("mf-rgal-2")})["service"]["main_pid"]

            # 2. Quorum refusals while node 3 is down (2 equal-weight nodes left):
            # - On the topology connection: refused because peer mf-rgal-3 is unreachable.
            # - On mf-rgal-2 directly (standalone Service surface): refused by the
            #   Galera quorum-loss guard (remaining_weight*2 <= total_weight).
            for action in ("service_stop", "service_restart"):
                status, body = self._plan(action, target_name="mf-rgal-2", active_name="mf-rgal-1")
                self.assertEqual(status, 400, "%s with peer down: %s" % (action, self._redact(body)))
                self.assertIn(
                    body.get("code"),
                    ("galera_peer_unhealthy", "galera_quorum_loss"),
                    self._redact(body),
                )
                self.assertNotIn("review_token", body)

                standalone_conn = {
                    k: v for k, v in self.group_conn("mf-rgal-2").items() if k != "group_name"
                }
                status, body = self.post("/api/remote/action/plan", {
                    "connection": standalone_conn,
                    "profile_id": self.profiles["mf-rgal-2"]["id"],
                    "action": action,
                    "options": {},
                })
                self.assertEqual(status, 400, "standalone %s on 2-node Galera: %s" % (action, self._redact(body)))
                self.assertEqual(body.get("code"), "galera_quorum_loss", self._redact(body))
                self.assertNotIn("review_token", body)

            status, body = self._plan("galera_rolling_restart", target_name="mf-rgal-1", active_name="mf-rgal-1")
            self.assertEqual(status, 400, "rolling restart with peer down: %s" % self._redact(body))
            self.assertNotIn("review_token", body)

            self.assertEqual(
                self.ok("/api/remote/service", {"connection": self.group_conn("mf-rgal-1")})["service"]["main_pid"],
                p1_pid,
            )
            self.assertEqual(
                self.ok("/api/remote/service", {"connection": self.group_conn("mf-rgal-2")})["service"]["main_pid"],
                p2_pid,
            )

            # 3. Rejoin node 3 via galera_rejoin.
            rejoin_plan = self._plan_ok("galera_rejoin", target_name="mf-rgal-3", active_name="mf-rgal-1")
            self.assertEqual(
                rejoin_plan["commands"][0]["argv"],
                ["sudo", "-n", "--", "systemctl", "start", "--no-block", "mariadb.service"],
            )
            self.assertEqual(rejoin_plan["proof"]["mode"], "last_proved")
            self.assertEqual((rejoin_plan["cluster_impact"] or {}).get("primary_synced_peers"), 2)

            rejoin_res = self._run_ok(rejoin_plan, active_name="mf-rgal-1", typed=None)
            self.assertEqual(rejoin_res["status"], "done", self._redact(rejoin_res))
            self.assertEqual(rejoin_res["outcome"], "ok", self._redact(rejoin_res))
            ver = rejoin_res["steps"][0]["verification"] or {}
            self.assertEqual(ver.get("state"), "verified", self._redact(rejoin_res))
            self.assertEqual(ver.get("cluster_status"), "Primary")
            self.assertEqual(ver.get("local_state"), 4)
            self.assertEqual(ver.get("cluster_size"), 3)
            self._wait_galera_size([n["db_port"] for n in self.NODES], 3, timeout=60)
        finally:
            self._ensure_galera_healthy()

    def test_03_galera_ordered_full_stop_bootstrap_and_safe_zero_refusal(self):
        self._ensure_galera_healthy()
        self._prove_all()
        self._record_galera_recovery_facts()
        try:
            # 1. Ordered clean full stop: 3 -> 2 -> 1 so node 1 has safe_to_bootstrap=1.
            _docker_exec("mf-rgal-3", "systemctl", "stop", "mariadb.service", timeout=60)
            self._wait_galera_size([self.NODES[0]["db_port"], self.NODES[1]["db_port"]], 2, timeout=60)
            _docker_exec("mf-rgal-2", "systemctl", "stop", "mariadb.service", timeout=60)
            self._wait_galera_size([self.NODES[0]["db_port"]], 1, timeout=60)
            _docker_exec("mf-rgal-1", "systemctl", "stop", "mariadb.service", timeout=60)

            def all_stopped():
                for node in self.NODES:
                    res = _docker_exec(node["name"], "systemctl", "is-active", "mariadb.service")
                    if res.returncode == 0:
                        return False
                return True
            wait_for(all_stopped, until=bool, timeout=60, interval=1, what="all 3 Galera nodes stopped")

            before_hashes = {}
            before_parsed = {}
            for node in self.NODES:
                digest, parsed = self._grastate_info(node["name"])
                before_hashes[node["name"]] = digest
                before_parsed[node["name"]] = parsed

            self.assertEqual(before_parsed["mf-rgal-1"].get("safe_to_bootstrap"), "1", before_parsed)
            self.assertEqual(before_parsed["mf-rgal-2"].get("safe_to_bootstrap"), "0", before_parsed)
            self.assertEqual(before_parsed["mf-rgal-3"].get("safe_to_bootstrap"), "0", before_parsed)

            # 2. Plan without ack succeeds with requires_ack, and run without ack is refused missing_ack.
            no_ack_plan = self._plan_ok(
                "galera_bootstrap",
                target_name="mf-rgal-1",
                active_name="mf-rgal-1",
                options={},
            )
            self.assertEqual((no_ack_plan["cluster_impact"] or {}).get("requires_ack"), "no_separate_bootstrap")
            no_ack_res = self._run_ok(no_ack_plan, active_name="mf-rgal-1", options={}, typed=None)
            self.assertEqual(no_ack_res["status"], "refused", self._redact(no_ack_res))
            self.assertEqual(no_ack_res["outcome"], "missing_ack", self._redact(no_ack_res))
            self.assertEqual(no_ack_res["steps"][0]["outcome"], "not_sent", self._redact(no_ack_res))
            for node in self.NODES:
                after_digest, _ = self._grastate_info(node["name"])
                self.assertEqual(
                    after_digest,
                    before_hashes[node["name"]],
                    "%s grastate.dat changed after missing_ack refusal" % node["name"],
                )

            # 3. Bootstrap on a lower-seqno peer (mf-rgal-2) is refused.
            status, body = self._plan(
                "galera_bootstrap",
                target_name="mf-rgal-2",
                active_name="mf-rgal-1",
                options={"ack": True},
            )
            self.assertEqual(status, 400, self._redact(body))
            self.assertIn(
                body.get("code"),
                ("galera_not_highest_seqno", "galera_safe_to_bootstrap_zero"),
                self._redact(body),
            )
            self.assertNotIn("review_token", body)

            # 3b. Flip safe_to_bootstrap=0 on the highest-seqno node (mf-rgal-1)
            # to verify the safe_to_bootstrap=0 refusal and prove the app never
            # edits grastate.dat (compare sha256 checksums before and after).
            orig_rgal1_raw = _docker_exec("mf-rgal-1", "cat", "/var/lib/mysql/grastate.dat").stdout
            try:
                _docker_exec(
                    "mf-rgal-1",
                    "sed",
                    "-i",
                    "s/^safe_to_bootstrap:.*/safe_to_bootstrap: 0/",
                    "/var/lib/mysql/grastate.dat",
                )
                zero_hashes = {}
                for node in self.NODES:
                    zero_hashes[node["name"]], parsed = self._grastate_info(node["name"])
                    if node["name"] == "mf-rgal-1":
                        self.assertEqual(parsed.get("safe_to_bootstrap"), "0", parsed)

                status, body = self._plan(
                    "galera_bootstrap",
                    target_name="mf-rgal-1",
                    active_name="mf-rgal-1",
                    options={"ack": True},
                )
                self.assertEqual(status, 400, self._redact(body))
                self.assertEqual(body.get("code"), "galera_safe_to_bootstrap_zero", self._redact(body))
                self.assertNotIn("review_token", body)

                for node in self.NODES:
                    after_digest, _ = self._grastate_info(node["name"])
                    self.assertEqual(
                        after_digest,
                        zero_hashes[node["name"]],
                        "%s grastate.dat changed after safe_to_bootstrap=0 refusal" % node["name"],
                    )
            finally:
                # Restore mf-rgal-1 grastate.dat to its exact pre-flip bytes (safe_to_bootstrap: 1).
                proc = subprocess.run(
                    ["docker", "exec", "-i", "mf-rgal-1", "sh", "-c",
                     "cat > /var/lib/mysql/grastate.dat && chown mysql:mysql /var/lib/mysql/grastate.dat"],
                    input=orig_rgal1_raw,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

            for node in self.NODES:
                restored_digest, _ = self._grastate_info(node["name"])
                self.assertEqual(restored_digest, before_hashes[node["name"]])

            # 4. Plan galera_bootstrap on node 1 (highest seqno, safe_to_bootstrap=1) with ack.
            boot_plan = self._plan_ok(
                "galera_bootstrap",
                target_name="mf-rgal-1",
                active_name="mf-rgal-1",
                options={"ack": True},
            )
            self.assertEqual(boot_plan["schema"], "remote-action-plan-1.0")
            self.assertEqual(boot_plan["action"], "galera_bootstrap")
            self.assertEqual(boot_plan["commands"][0]["argv"], ["sudo", "-n", "--", "galera_new_cluster"])
            self.assertIs((boot_plan["cluster_impact"] or {}).get("safe_to_bootstrap"), True)
            self.assertEqual((boot_plan["cluster_impact"] or {}).get("requires_ack"), "no_separate_bootstrap")

            # Verify grastate.dat checksums on all 3 nodes are still unchanged by plan.
            for node in self.NODES:
                after_digest, _ = self._grastate_info(node["name"])
                self.assertEqual(
                    after_digest,
                    before_hashes[node["name"]],
                    "%s grastate.dat changed after galera_bootstrap plan" % node["name"],
                )

            # 5. Execute galera_bootstrap on node 1.
            boot_res = self._run_ok(boot_plan, active_name="mf-rgal-1", options={"ack": True}, typed=None)
            self.assertEqual(boot_res["status"], "done", self._redact(boot_res))
            self.assertEqual(boot_res["outcome"], "ok", self._redact(boot_res))
            ver = boot_res["steps"][0]["verification"] or {}
            self.assertEqual(ver.get("state"), "verified", self._redact(boot_res))
            self.assertEqual(ver.get("cluster_status"), "Primary")
            self.assertEqual(ver.get("local_state"), 4)
            self.assertEqual(ver.get("cluster_size"), 1)

            # Untouched stopped peers must still have identical grastate.dat checksums.
            for peer_name in ("mf-rgal-2", "mf-rgal-3"):
                after_digest, _ = self._grastate_info(peer_name)
                self.assertEqual(
                    after_digest,
                    before_hashes[peer_name],
                    "%s grastate.dat changed during node 1 bootstrap" % peer_name,
                )

            # 6. Rejoin peers 2 and 3 via galera_rejoin to restore 3/Primary/Synced.
            for peer_name, want_size in (("mf-rgal-2", 2), ("mf-rgal-3", 3)):
                rj_plan = self._plan_ok("galera_rejoin", target_name=peer_name, active_name="mf-rgal-1")
                rj_res = self._run_ok(rj_plan, active_name="mf-rgal-1", typed=None)
                self.assertEqual(rj_res["status"], "done", self._redact(rj_res))
                self.assertEqual(rj_res["outcome"], "ok", self._redact(rj_res))
                rj_ver = rj_res["steps"][0]["verification"] or {}
                self.assertEqual(rj_ver.get("state"), "verified", self._redact(rj_res))
                self.assertEqual(rj_ver.get("cluster_status"), "Primary")
                self.assertEqual(rj_ver.get("local_state"), 4)
                self.assertEqual(rj_ver.get("cluster_size"), want_size)

            self._wait_galera_size([n["db_port"] for n in self.NODES], 3, timeout=60)
        finally:
            self._ensure_galera_healthy()


class RemoteICActionsLiveTest(_RemoteClusterActionsBase):
    LAB_NAME = "ic"
    GROUP_NAME = "rcluster-ic-actions"
    NODES = IC_NODES

    def _ic_root_sql(self, container, query):
        proc = _docker_exec(
            container,
            "mysql",
            "-uroot",
            "--batch",
            "--skip-column-names",
            "-e",
            query,
            env={"MYSQL_PWD": self.root_password},
            timeout=30,
        )
        if proc.returncode != 0:
            raise AssertionError(
                "%s root SQL failed (%d): %s"
                % (container, proc.returncode, self._redact(proc.stderr.decode("utf-8", "replace")))
            )
        return proc.stdout.decode("utf-8", "replace").strip()

    def _gr_members(self, db_port):
        rows = self.sql(
            db_port,
            "SELECT MEMBER_HOST, MEMBER_STATE, MEMBER_ROLE "
            "FROM performance_schema.replication_group_members ORDER BY MEMBER_HOST",
        )
        return {str(r[0]): {"state": str(r[1]), "role": str(r[2])} for r in rows}

    def _find_roles(self):
        for node in self.NODES:
            try:
                members = self._gr_members(node["db_port"])
            except Exception:
                continue
            primaries = [h for h, info in members.items() if info["role"] == "PRIMARY" and info["state"] == "ONLINE"]
            secondaries = [h for h, info in members.items() if info["role"] == "SECONDARY" and info["state"] == "ONLINE"]
            if len(primaries) == 1:
                return primaries[0], sorted(secondaries), members
        raise AssertionError("No ONLINE PRIMARY found across InnoDB Cluster nodes")

    def _wait_all_online(self, timeout=120):
        def ready():
            for node in self.NODES:
                try:
                    members = self._gr_members(node["db_port"])
                except Exception:
                    return False
                if len(members) != 3 or not all(info["state"] == "ONLINE" for info in members.values()):
                    return False
                if sum(1 for info in members.values() if info["role"] == "PRIMARY") != 1:
                    return False
            return True
        wait_for(ready, until=bool, timeout=timeout, interval=2, what="3 ONLINE InnoDB Cluster members")

    def _ensure_ic_healthy(self):
        for node in self.NODES:
            _docker_exec(node["name"], "systemctl", "start", "mysqld.service", timeout=60)
        for node in self.NODES:
            try:
                self._ic_root_sql(node["name"], "SET GLOBAL group_replication_start_on_boot = ON")
            except Exception:
                pass
        self._wait_all_online(timeout=120)

    def test_01_ic_secondary_restart(self):
        self._ensure_ic_healthy()
        primary, secondaries, _ = self._find_roles()
        self.assertEqual(len(secondaries), 2)
        target = secondaries[0]

        before_rep = self.ok("/api/remote/service", {"connection": self.group_conn(target)})
        self.assertEqual(before_rep.get("state"), "ready", self._redact(before_rep))
        self.assertEqual((before_rep.get("proof") or {}).get("status"), "proved", self._redact(before_rep))
        before_pid = before_rep["service"]["main_pid"]

        planned = self._plan_ok("ic_restart_member", target_name=target, active_name=primary)
        self.assertEqual(planned["schema"], "remote-action-plan-1.0")
        self.assertEqual(planned["action"], "ic_restart_member")
        self.assertEqual(
            planned["commands"][0]["argv"],
            ["sudo", "-n", "--", "systemctl", "restart", "mysqld.service"],
        )
        impact = planned["cluster_impact"] or {}
        self.assertEqual(impact.get("member_role"), "SECONDARY")
        self.assertIs(impact.get("primary_failover"), False)
        self.assertFalse(any("failover" in w.lower() for w in planned.get("warnings") or ()))

        res = self._run_ok(planned, active_name=primary, typed=None)
        self.assertEqual(res["status"], "done", self._redact(res))
        self.assertEqual(res["outcome"], "ok", self._redact(res))
        ver = res["steps"][0]["verification"] or {}
        self.assertEqual(ver.get("state"), "verified", self._redact(res))
        self.assertEqual(ver.get("member_state"), "ONLINE")

        after_rep = self.ok("/api/remote/service", {"connection": self.group_conn(target)})
        self.assertNotEqual(after_rep["service"]["main_pid"], before_pid, "Secondary MainPID did not change")
        self._wait_all_online(timeout=90)
        new_primary, _, _ = self._find_roles()
        self.assertEqual(new_primary, primary, "Primary unexpectedly changed during secondary restart")

    def test_02_ic_primary_restart_with_failover(self):
        self._ensure_ic_healthy()
        primary, secondaries, _ = self._find_roles()
        self.assertEqual(len(secondaries), 2)

        before_rep = self.ok("/api/remote/service", {"connection": self.group_conn(primary)})
        before_pid = before_rep["service"]["main_pid"]

        planned = self._plan_ok("ic_restart_member", target_name=primary, active_name=secondaries[0])
        impact = planned["cluster_impact"] or {}
        self.assertEqual(impact.get("member_role"), "PRIMARY")
        self.assertIs(impact.get("primary_failover"), True)
        warnings = planned.get("warnings") or []
        self.assertTrue(any("failover" in w.lower() for w in warnings), warnings)

        res = self._run_ok(planned, active_name=secondaries[0], typed=None)
        self.assertEqual(res["status"], "done", self._redact(res))
        self.assertEqual(res["outcome"], "ok", self._redact(res))
        ver = res["steps"][0]["verification"] or {}
        self.assertEqual(ver.get("state"), "verified", self._redact(res))
        self.assertEqual(ver.get("member_state"), "ONLINE")

        after_rep = self.ok("/api/remote/service", {"connection": self.group_conn(primary)})
        self.assertNotEqual(after_rep["service"]["main_pid"], before_pid, "Primary MainPID did not change")
        self._wait_all_online(timeout=120)
        new_primary, _, members = self._find_roles()
        self.assertNotEqual(new_primary, primary, "Expected a new PRIMARY to be elected on primary restart")
        self.assertEqual(members[primary]["state"], "ONLINE")
        self.assertEqual(members[primary]["role"], "SECONDARY")

    def test_03_ic_quorum_start_on_boot_and_nosudo_refusals(self):
        self._ensure_ic_healthy()
        primary, secondaries, _ = self._find_roles()
        sec_a, sec_b = secondaries[0], secondaries[1]
        sec_a_pid = self.ok("/api/remote/service", {"connection": self.group_conn(sec_a)})["service"]["main_pid"]

        # 1. group_replication_start_on_boot=OFF refusal.
        try:
            self._ic_root_sql(sec_a, "SET GLOBAL group_replication_start_on_boot = OFF")
            status, body = self._plan("ic_restart_member", target_name=sec_a, active_name=primary)
            self.assertEqual(status, 400, self._redact(body))
            self.assertEqual(body.get("code"), "gr_start_on_boot_off", self._redact(body))
            self.assertNotIn("review_token", body)
        finally:
            self._ic_root_sql(sec_a, "SET GLOBAL group_replication_start_on_boot = ON")

        # 2. nosudo user refusal.
        try:
            self._link_ssh(sec_a, self.ssh_nosudo[sec_a], "mysqld.service")
            status, body = self._plan("ic_restart_member", target_name=sec_a, active_name=primary)
            self.assertEqual(status, 400, self._redact(body))
            self.assertEqual(body.get("code"), "sudo_denied", self._redact(body))
            self.assertNotIn("review_token", body)
            self.assertIn("nosudo", body.get("sudoers_line") or "")
            self.assertIn("mysqld.service", body.get("sudoers_line") or "")
            self.assertNotIn(" -- ", body.get("sudoers_line") or "")
        finally:
            self._link_ssh(sec_a, self.ssh_ops[sec_a], "mysqld.service")

        # 3. Quorum refusal when one member (sec_b) is stopped.
        try:
            _docker_exec(sec_b, "systemctl", "stop", "mysqld.service", timeout=60)
            primary_port = next(n["db_port"] for n in self.NODES if n["name"] == primary)

            def two_online():
                try:
                    members = self._gr_members(primary_port)
                except Exception:
                    return False
                return sum(1 for info in members.values() if info["state"] == "ONLINE") == 2

            wait_for(two_online, until=bool, timeout=60, interval=2, what="2 ONLINE members after stopping one")

            status, body = self._plan("ic_restart_member", target_name=sec_a, active_name=primary)
            self.assertEqual(status, 400, self._redact(body))
            self.assertIn(body.get("code"), ("gr_quorum_loss", "gr_unhealthy_member"), self._redact(body))
            self.assertNotIn("review_token", body)
        finally:
            _docker_exec(sec_b, "systemctl", "start", "mysqld.service", timeout=60)
            self._wait_all_online(timeout=120)

        # Verify sec_a was never restarted during any of the three refusals.
        after_pid = self.ok("/api/remote/service", {"connection": self.group_conn(sec_a)})["service"]["main_pid"]
        self.assertEqual(after_pid, sec_a_pid)


if __name__ == "__main__":
    unittest.main()
