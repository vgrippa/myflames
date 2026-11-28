"""Run the replica-creation guard as Python, without opening a database.

Only the external transport and Shell API are synthetic. The real guard,
private credential files, reviewed-write refusal and output adapters run.
"""
import copy
import json
import os
import stat
import subprocess
import sys
import types
import unittest
from unittest import mock

import test_cluster_shell as fixtures
from myflames import cluster, cluster_shell, reviewed_writes


SHELL = dict(fixtures.SHELL, version="9.7.1", version_tuple=[9, 7, 1])
SPARE_UUID = "bbbbbbbb-cccc-dddd-eeee-000000000001"


class ReplicaTargetGuardTests(unittest.TestCase):
    def setUp(self):
        self.identity, self.status = fixtures.TestShellWriter._clusterset_guard_fixture()
        self.identity["target_instance"] = {"address": "spare:3310", "server_uuid": SPARE_UUID}
        self.password = "private-quote'\\\"-slash/\u00e9-secret"
        self.conn = types.SimpleNamespace(host="reviewed-primary", port=3306, user="admin",
                                          password=self.password, ssl_mode="VERIFY_CA", ssl_ca="/saved/ca.pem")

    def execute(self, method="clone", variant="match", address="spare:3310"):
        identity = copy.deepcopy(self.identity)
        identity["target_instance"]["address"] = address
        statement = (cluster._shell_create_replica_cluster(
            address, "newcluster", {"recoveryMethod": method}, SHELL["version_tuple"]) +
            cluster.CLUSTER_SHELL_ACTION_TAG)
        plan = {"action": "create_replica_cluster:spare", "via": "mysqlsh", "statements": [statement],
                "expect": {"engine": "mysql", "server_identity": identity}}
        config = {"identity": identity, "status": self.status, "variant": variant,
                  "target_uuid": SPARE_UUID,
                  "source_options": {"scheme": "mysql", "host": "reviewed-primary", "port": 3306,
                                     "user": "admin", "socket": "/source/mysql.sock", "schema": "source_schema",
                                     "ssl-mode": "VERIFY_CA", "ssl-ca": "/saved/ca.pem",
                                     "ssl-cert": "/saved/client.pem", "ssl-key": "/saved/client.key"}}
        harness = r'''
import json, sys, traceback
config = json.loads(CONFIG)
calls, events = [], []
class LegacyDict(object):
    def __init__(self, data):
        self._d = {k: LegacyDict(v) if isinstance(v, dict) else v for k, v in data.items()}
    def items(self): return self._d.items()
    def keys(self): return self._d.keys()
    def get(self, k, default=None): return self._d.get(k, default)
    def __contains__(self, k): return k in self._d
    def __getitem__(self, k): return self._d[k]
class Result(object):
    def __init__(self, one=None, rows=None):
        self._one, self._rows = one, rows
    def fetch_one(self): return self._one
    def fetch_all(self): return self._rows
class Session(object):
    uri = "source-session-uri"
    def run_sql(self, sql):
        events.append("source-sql")
        if sql == "SELECT @@global.server_uuid":
            return Result(one=[config["identity"]["server_uuid"]])
        if sql == "SELECT domain_name, CAST(view_id AS CHAR) FROM mysql_innodb_cluster_metadata.v2_cs_clustersets":
            return Result(rows=[[config["identity"]["adminapi"]["name"], config["identity"]["adminapi"]["view_id"]]])
        raise RuntimeError("unexpected source SQL")
class ClusterSetObj(object):
    def status(self, options=None):
        events.append("status")
        return LegacyDict(config["status"]) if isinstance(config["status"], dict) else config["status"]
    def create_replica_cluster(self, *args):
        events.append("action")
        calls.append(["action", list(args)])
class Dba(object):
    def get_cluster_set(self):
        events.append("object")
        return ClusterSetObj()
class TargetSession(object):
    def run_sql(self, sql):
        events.append("target-sql")
        calls.append(["target-sql", sql])
        if sql != "SELECT @@global.server_uuid":
            raise RuntimeError("unexpected target SQL")
        if config["variant"] == "read-error":
            raise RuntimeError("lost connection")
        variant = config["variant"]
        if variant == "missing":
            return Result(one=None)
        if variant == "empty":
            return Result(one=[])
        if variant == "wrong":
            return Result(one=["99999999-2222-3333-4444-555555555555"])
        return Result(one=[config["target_uuid"]])
    def close(self):
        events.append("close")
        if config["variant"] == "close-error":
            raise RuntimeError("close failed")
class Shell(object):
    def parse_uri(self, uri):
        if uri != Session.uri:
            raise RuntimeError("wrong session URI")
        return LegacyDict(config["source_options"])
    def open_session(self, options, password):
        events.append("open")
        calls.append(["open", dict(options)])
        if not isinstance(password, str) or not password:
            raise RuntimeError("missing password")
        if config["variant"] == "open-error":
            raise RuntimeError("cannot connect")
        return TargetSession()
failure = None
code = sys.stdin.read()
env = {"session": Session(), "dba": Dba(), "shell": Shell()}
exit_code = 0
try:
    exec(compile(code, "<string>", "exec"), env)
except Exception as err:
    failure = "%s: %s" % (type(err).__name__, err)
    traceback.print_exception(type(err), err, err.__traceback__.tb_next, file=sys.stderr)
    exit_code = 1
sys.stdout.write(json.dumps({"calls": calls, "events": events, "failure": failure}))
sys.exit(exit_code)
'''.replace("CONFIG", repr(json.dumps(config)))
        paths, traces = [], []

        def run(argv, timeout, **options):
            path = options["env"]["MYFLAMES_SHELL_PASSWORD_FILE"]
            paths.append(path)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), self.password)
            self.assertNotIn(self.password, json.dumps(argv) + json.dumps(options["env"]))
            self.assertNotIn(self.password, options["input"].decode("utf-8"))
            proc = subprocess.run([sys.executable, "-c", harness], input=options["input"], env=options["env"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
            # A passed guard prints its per-run value before the harness JSON,
            # which is always the last line.
            traces.append(json.loads(proc.stdout.decode("utf-8").splitlines()[-1]))
            return proc

        after = mock.Mock(return_value={})
        with mock.patch("myflames.connector.checked_shell_program", return_value=SHELL["path"]), \
                mock.patch("myflames.connector._run_bounded", side_effect=run):
            writer = cluster_shell.ShellWriter(self.conn, SHELL)
            result = reviewed_writes.execute(writer, plan, lambda: copy.deepcopy(plan), "test", read_after=after)
        self.assertEqual(len(traces), 1, result)
        self.assertEqual(len(paths), 1)
        for path in paths:
            self.assertFalse(os.path.exists(path), "private credentials removed after success or refusal")
            self.assertFalse(os.path.exists(os.path.dirname(path)))
        self.assertNotIn(self.password, str(writer.stdout) + str(writer.stderr) + json.dumps(result))
        script = "\n".join(reviewed_writes.session_guard(plan) + plan["statements"])
        self.assertEqual(cluster_shell._clusterset_identity(script, full=True), identity)
        return result, traces[0], after, plan

    def test_matching_target_closes_probe_immediately_before_both_recovery_methods(self):
        for method in ("clone", "incremental"):
            for address in ("spare:3310", "[2001:db8::42]:3311"):
                with self.subTest(method=method, address=address):
                    result, trace, _, plan = self.execute(method, address=address)
                    self.assertEqual(result["status"], "done", result)
                    self.assertIsNone(trace["failure"])
                    self.assertEqual(trace["events"], ["source-sql", "object", "status", "source-sql",
                                                        "open", "target-sql", "close", "action"])
                    options = trace["calls"][0][1]
                    host, port = cluster._split_address(address)
                    self.assertEqual(options, {"scheme": "mysql", "host": host, "port": port, "user": "admin",
                                               "ssl-mode": "VERIFY_CA", "ssl-ca": "/saved/ca.pem",
                                               "ssl-cert": "/saved/client.pem", "ssl-key": "/saved/client.key"})
                    self.assertEqual(trace["calls"][-1], ["action", [address, "newcluster",
                                                     {"recoveryMethod": method, "recoveryProgress": 1}]])
                    self.assertEqual(result["sent"], plan["statements"])

    def test_changed_or_unreadable_target_refuses_and_sends_no_action(self):
        for method in ("clone", "incremental"):
            for variant in ("wrong", "missing", "empty", "open-error", "read-error", "close-error"):
                with self.subTest(method=method, variant=variant):
                    result, trace, after, plan = self.execute(method, variant)
                    self.assertEqual((result["status"], result["outcome"]), ("refused", "identity_mismatch"), result)
                    self.assertEqual((result["sent"], result["not_sent"]), ([], plan["statements"]))
                    self.assertIn(cluster_shell.IDENTITY_MISMATCH_MARKER, trace["failure"])
                    self.assertNotIn("action", trace["events"])
                    self.assertEqual(trace["events"].count("close"), 0 if variant == "open-error" else 1)
                    after.assert_not_called()

    def test_tampering_with_bound_target_refuses_before_credentials_or_process(self):
        guard = cluster_shell.target_session_guard(self.identity)[0]
        for edited in (guard.replace(SPARE_UUID, "99999999-2222-3333-4444-555555555555", 1),
                       guard.replace('"spare:3310"', '"victim:3310"', 1),
                       guard.replace('myflames_target.close()', '')):
            with self.subTest(edited=edited), \
                    mock.patch("myflames.lifecycle._credentials") as credentials, \
                    mock.patch("myflames.connector._run_bounded") as run:
                with self.assertRaises(reviewed_writes.Refusal):
                    cluster_shell.ShellWriter(self.conn, SHELL).run_write(edited + "\nnever_send()")
                credentials.assert_not_called()
                run.assert_not_called()

    def test_target_validation_rejects_injected_options_and_malformed_endpoint(self):
        for target in ({"address": "spare:3310", "server_uuid": SPARE_UUID, "password": "injected"},
                       {"address": "spare:65536", "server_uuid": SPARE_UUID},
                       {"address": "spare:3310'; write() #", "server_uuid": SPARE_UUID},
                       {"address": "spare:3310", "server_uuid": "not-a-uuid"}):
            with self.subTest(target=target):
                identity = dict(self.identity, target_instance=target)
                with self.assertRaises(ValueError):
                    cluster_shell.target_session_guard(identity)


class ConfigurationTransportTests(unittest.TestCase):
    def test_real_shell_writer_validates_raw_configuration_before_redacting_output_and_progress(self):
        for password in ("status", "ok", "MYFLAMES_CONFIG", "=", '"', "{", "escaped-quote'\\\"/\u00e9"):
            with self.subTest(password=password):
                conn = types.SimpleNamespace(host="spare", port=3306, user="admin", password=password)
                raw = ("MYFLAMES_CONFIG=" + json.dumps({"status": "ok", "detail": password}) + "\n").encode("utf-8")
                progress = reviewed_writes.Progress(1)

                def run(argv, timeout, **options):
                    token = options["env"][cluster_shell.GUARD_OK_ENV].encode("ascii")
                    stream = token + b"\n" + raw
                    for offset in range(0, len(stream), 3):
                        options["on_output"]("stdout", stream[offset:offset + 3])
                    return subprocess.CompletedProcess(argv, 0, stream, b"")

                with mock.patch("myflames.connector.checked_shell_program", return_value=SHELL["path"]), \
                        mock.patch("myflames.connector._run_bounded", side_effect=run):
                    writer = cluster_shell.ShellWriter(conn, SHELL, progress=progress)
                    output = writer.run_write(
                        cluster_shell._GUARD_ACK_EXPR + "\n"
                        'print("MYFLAMES_CONFIG=" + __import__("json").dumps('
                        'dba.check_instance_configuration(), allow_nan=False))')
                self.assertIs(output.configuration_ok, True)
                self.assertIs(writer.stdout, output)
                self.assertNotIn(password, output)
                self.assertTrue(progress.snapshot()["output"])
                self.assertTrue(all(password not in item["text"] for item in progress.snapshot()["output"]))
                self.assertEqual(output.__dict__, {"diagnostic": None, "error_info": None, "configuration_ok": True})


if __name__ == "__main__":
    unittest.main()
