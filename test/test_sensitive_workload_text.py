"""Tests for sensitive workload text redaction (F2), config line redaction (H2),
and unexpected-error variable scrubbing (H3).
"""
import contextlib
import io
import json
import sys
import unittest
from unittest import mock

from _reviewed_replay import evidence_body, evidence_call, evidence_options
from myflames import dbops, discover, locks, report, sessions, ui


def _batch(rows):
    def cell(value):
        if value is None:
            return "NULL"
        return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace("\t", "\\t")

    return "".join("\t".join(cell(v) for v in row) + "\n" for row in rows)


def _digest_row(digest_text, sample, schema="shop", digest="d" * 64):
    return [
        schema, digest, digest_text, 5, 5 * 10 ** 12, 10 ** 12, 2 * 10 ** 12,
        10, 1, 0, 0, 0, 0,
        "2026-10-01 10:00:00.000000", "2026-10-12 10:00:00.000000",
        sample,
        0, 0, 0,
    ]


class _FakeConn(object):
    def __init__(self, version, responses):
        self.version = version
        self.responses = list(responses)
        self.calls = []
        self.host = "127.0.0.1"
        self.port = 3306
        self.user = "dba"
        self.ssl_mode = "DISABLED"
        self.ssl_ca = None
        self.ssh_host = None
        self.ssh_user = None
        self.ssh_port = None

    def run(self, sql, extra_flags=None, timeout=None):
        self.calls.append((sql, list(extra_flags or [])))
        for needle, result in self.responses:
            if needle in sql:
                return result(sql) if callable(result) else result
        raise AssertionError("unexpected SQL: " + sql)

    def run_write(self, sql, extra_flags=None, timeout=None):
        return self.run(sql, extra_flags=extra_flags, timeout=timeout)

    def server_version(self):
        return self.version

    def is_mariadb(self):
        return "mariadb" in self.version.lower()

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _own_owner(conn, cid):
    """Track a session myflames opened on *conn*'s endpoint (own_sessions)."""
    from myflames import own_sessions

    class Owner(object):
        def own_connection(self):
            return own_sessions.endpoint(conn), cid
    owner = Owner()
    own_sessions.track(owner)
    return owner


def _sessions_conn(rows, version="8.4.11", pl_rows=None, events="", history_rows=None):
    pl_rows = pl_rows if pl_rows is not None else rows
    responses = [
        ("SELECT @@server_uuid", _batch([["11111111-2222-3333-4444-555555555555", "OFF", None]])),
        ("setup_consumers", _batch([
            ["global_instrumentation", "YES"],
            ["thread_instrumentation", "YES"],
            ["events_statements_current", "YES"],
            ["events_statements_history", "YES"],
            ["statement_instruments", "YES"],
        ])),
        ("setup_instruments", _batch([["statement_instruments", "YES"]])),
        ("events_statements_current", events),
        ("FROM performance_schema.events_statements_history", _batch(history_rows or [])),
        ("FROM performance_schema.threads", _batch([["77", "YES", "YES"]])),
        ("performance_schema_show_processlist", _batch([["performance_schema_show_processlist", "ON"]])),
        ("SHOW GLOBAL VARIABLES", _batch([
            ["max_connections", "100"],
            ["performance_schema", "ON"],
            ["version", version],
            ["version_comment", "MySQL"],
        ])),
        ("SHOW GLOBAL STATUS", _batch([
            ["Max_used_connections", "10"],
            ["Threads_connected", "5"],
            ["Threads_running", "2"],
            ["Uptime", "1000"],
        ])),
        ("SHOW FULL PROCESSLIST", _batch(pl_rows)),
        ("performance_schema.processlist", _batch(rows)),
        ("information_schema.PROCESSLIST", _batch(rows)),
        ("INNODB_TRX", ""),
        ("INNODB_METRICS", _batch([["12", "enabled"]])),
        ("SELECT 'consumer'", ""),
    ]
    return _FakeConn(version, responses)


class TestSensitiveDigestAndSessions(unittest.TestCase):
    def test_top_report_redacts_sample_text_and_preserves_truncation(self):
        secret1 = "jwt_top_secret_987"
        secret2 = "api_token_top_654"
        long_pad = "x" * 1024
        rows = [
            _digest_row(
                "SET GLOBAL vsql_rest . jwt_secret = ?",
                "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret1,
                digest="a" * 64,
            ),
            _digest_row(
                "SET GLOBAL vsql_sys_var_sensitive_test . api_token = ?",
                "SET GLOBAL vsql_sys_var_sensitive_test.api_token = '%s%s'" % (secret2, long_pad),
                digest="b" * 64,
            ),
            _digest_row(
                "SELECT * FROM `orders` WHERE `status` = ?",
                "SELECT * FROM orders WHERE status = 'open'",
                digest="c" * 64,
            ),
        ]
        conn = _FakeConn("8.4.11-villagesql-0.0.9-dev", [
            ("SELECT @@version, @@performance_schema", _batch([["8.4.11-villagesql-0.0.9-dev", 1]])),
            ("setup_consumers", _batch([["global_instrumentation", "YES"], ["statements_digest", "YES"]])),
            ("performance_schema_max_sql_text_length", _batch([[1024]])),
            ("events_statements_summary_by_digest", _batch(rows)),
        ])
        rep = discover.top_report(conn, server_context=False)
        blob = json.dumps(rep)
        self.assertNotIn(secret1, blob)
        self.assertNotIn(secret2, blob)
        self.assertNotIn(long_pad, blob)
        by_digest = {item["digest"]: item for item in rep["statements"]}
        self.assertEqual(by_digest["a" * 64]["sample_text"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")
        self.assertEqual(
            by_digest["b" * 64]["sample_text"],
            "SET GLOBAL vsql_sys_var_sensitive_test.api_token = '[redacted]'",
        )
        self.assertTrue(by_digest["b" * 64]["sample_truncated"])
        self.assertEqual(by_digest["c" * 64]["sample_text"], "SELECT * FROM orders WHERE status = 'open'")
        self.assertEqual(by_digest["a" * 64]["digest_text"], "SET GLOBAL vsql_rest . jwt_secret = ?")

    def test_running_report_redacts_info(self):
        secret = "running_jwt_secret_111"
        conn = _FakeConn("8.4.11", [
            ("SELECT @@version, @@performance_schema", _batch([["8.4.11", 1]])),
            ("performance_schema.processlist", _batch([
                [12, "app", "127.0.0.1:40000", "shop", "Query", 4, "executing",
                 "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret],
            ])),
        ])
        rep = discover.running_report(conn)
        self.assertNotIn(secret, json.dumps(rep))
        self.assertEqual(rep["statements"][0]["info"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")
        self.assertTrue(rep["statements"][0]["explainable"])

    def test_sessions_report_redacts_info_and_preserves_truncation_and_own_checks(self):
        secret1 = "sess_jwt_secret_222"
        secret2 = "sess_own_secret_333"
        long_secret = "z" * sessions.PS_INFO_BYTES
        stmt1 = "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret1
        stmt_last = "SET GLOBAL vsql_rest.jwt_secret = 'idle_last_888'"
        rows = [
            [101, "app", "127.0.0.1:40101", "shop", "Query", 15, "executing",
             stmt1, len(stmt1.encode("utf-8"))],
            [102, "app", "127.0.0.1:40102", "shop", "Query", 12, "executing",
             "SET GLOBAL vsql_rest.jwt_secret = '%s'" % long_secret, len(long_secret) + 50],
            [103, "dba", "127.0.0.1:40103", "shop", "Query", 8, "executing",
             "/*myflames:variable*/ SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret2, 90],
            [104, "app", "127.0.0.1:40104", "shop", "Query", 5, "executing",
             "/*myflames:spoof*/ SET GLOBAL vsql_rest.jwt_secret = 'x'", 80],
            [105, "app", "127.0.0.1:40105", "shop", "Sleep", 4, None, None, None],
        ]
        trx = [[105, "trx105", "RUNNING", "2026-10-12 09:59:55", 5, None, None, 1, 1, 1, 1,
                "REPEATABLE READ", 0, None]]
        conn = _sessions_conn(rows, events=_batch([[105, stmt_last]]))
        conn.responses = [
            (k, _batch(trx) if k == "INNODB_TRX" else v) for k, v in conn.responses
        ]
        # 103 is a session myflames opened (by id, own_sessions); 104 only has the comment.
        owner = _own_owner(conn, 103)
        rep = sessions.sessions_report(conn, active_only=False, identity=True)
        del owner
        blob = json.dumps(rep)
        self.assertNotIn(secret1, blob)
        self.assertNotIn(secret2, blob)
        self.assertNotIn("idle_last_888", blob)
        self.assertNotIn(long_secret, blob)
        self.assertNotIn(secret1, sessions.format_text(rep))

        by_id = {s["id"]: s for s in rep["sessions"]}
        self.assertEqual(by_id[101]["info"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")
        self.assertIn("[redacted]", by_id[101]["info_short"])
        self.assertFalse(by_id[101]["info_truncated"])
        self.assertTrue(by_id[102]["info_truncated"])
        self.assertIn("own_connection", by_id[103]["flags"])
        self.assertNotIn("own_connection", by_id[104]["flags"])
        self.assertEqual(by_id[105]["last_statement"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")

    def test_sessions_show_processlist_and_history_redact_secrets(self):
        secret = "show_pl_secret_444"
        hist_secret = "hist_secret_555"
        err_secret = "err_secret_666"
        pl_rows = [
            [201, "app", "127.0.0.1:40201", "shop", "Query", 9, "executing",
             "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret],
            [202, "dba", "127.0.0.1:40202", "shop", "Query", 1, "executing",
             sessions.SESSIONS_TAG + "SHOW FULL PROCESSLIST"],
        ]
        # 202 is the reading connection: CONNECTION_ID() comes first in the same invocation.
        pl_rows = [["202"]] + pl_rows
        history_rows = [
            [1, "SET GLOBAL vsql_rest.jwt_secret = '%s'" % hist_secret, 1000000, 0, 0, 1, 1231,
             "ERROR 1231 (42000): Variable 'vsql_rest.jwt_secret' can't be set to the value of '%s'" % err_secret],
        ]
        conn = _sessions_conn([], pl_rows=pl_rows, history_rows=history_rows)
        rep = sessions.sessions_report(conn, source_mode="show_processlist", active_only=False)
        self.assertEqual([s["id"] for s in rep["sessions"]], [201])
        self.assertNotIn(secret, json.dumps(rep))
        self.assertEqual(rep["sessions"][0]["info"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")

        hist = sessions.sessions_history(conn, 201)
        hist_blob = json.dumps(hist)
        self.assertNotIn(hist_secret, hist_blob)
        self.assertNotIn(err_secret, hist_blob)
        self.assertIn("[redacted]", hist["statements"][0]["sql"])

    def test_kill_verification_unchanged_with_secret_info(self):
        secret = "kill_target_secret_777"
        uuid = "11111111-2222-3333-4444-555555555555"
        rows = [
            [301, "app", "127.0.0.1:40301", "shop", "Query", 20, "executing",
             "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret, 60],
        ]
        sess_conn = _sessions_conn(rows)
        sess_rep = sessions.sessions_report(sess_conn, active_only=False, identity=True)
        target_session = sess_rep["sessions"][0]
        self.assertNotIn(secret, json.dumps(target_session))

        # Now verify kill_session still matches target user, host, server_identity,
        # and refuses a session myflames opened (by connection id, own_sessions).
        kill_calls = {"target_reads": 0}
        identity_vals = {"version": "8.4.11", "server_uuid": uuid, "wsrep_on": "OFF", "wsrep_provider": "none"}

        def dispatch(sql):
            if "SELECT @@version, @@performance_schema" in sql:
                return _batch([["8.4.11", 1]])
            if "SELECT @@global.server_uuid" in sql or "SELECT @@server_uuid" in sql:
                return _batch([[uuid, "OFF", None]])
            if "performance_schema.threads" in sql:
                kill_calls["target_reads"] += 1
                info = "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret
                if kill_calls["target_reads"] > 1:
                    return ""
                return _batch([[77, 301, "app", "127.0.0.1:40301", "shop", "Query", 20, "executing", info, 99, uuid, "OFF", None]])
            if "INNODB_TRX" in sql or "DATA_LOCK" in sql:
                return ""
            if "KILL CONNECTION 301" in sql:
                return ""
            raise AssertionError("unexpected kill SQL: " + sql)

        @evidence_options
        def kill_run(sql, extra_flags=None, timeout=None):
            body, marker = evidence_body(sql)
            return evidence_call(lambda: dispatch(body), marker, identity_vals) if marker else dispatch(body)

        kill_conn = _FakeConn("8.4.11", [])
        kill_conn.run = kill_run
        kill_conn.run_write = kill_run
        res = locks.kill_session(
            kill_conn,
            301,
            mode="connection",
            expect={
                "user": target_session["user"],
                "host": target_session["host"],
                "trx_started": None,
                "ps_thread_id": None,
                "connection_identity": dbops.connection_identity(
                    {"host": "127.0.0.1", "port": 3306, "user": "dba", "ssl_mode": "DISABLED"},
                    dbops.connection_safety(),
                ),
                "server_identity": sess_rep["server_identity"],
            },
            settle_s=0,
            confirmed=True,
        )
        self.assertEqual(res["status"], "killed")
        self.assertEqual(res["verified"], ["connection", "server identity", "user", "host", "not this session"])

        # A session myflames opened that sets a secret is refused by its id.
        def own_dispatch(sql):
            if "SELECT @@version, @@performance_schema" in sql:
                return _batch([["8.4.11", 1]])
            if "SELECT @@global.server_uuid" in sql or "SELECT @@server_uuid" in sql:
                return _batch([[uuid, "OFF", None]])
            if "performance_schema.threads" in sql:
                info = "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret
                return _batch([[78, 302, "app", "127.0.0.1:40301", "shop", "Query", 20, "executing", info, 99, uuid, "OFF", None]])
            if "INNODB_TRX" in sql or "DATA_LOCK" in sql:
                return ""
            raise AssertionError("unexpected kill SQL: " + sql)

        @evidence_options
        def own_kill_run(sql, extra_flags=None, timeout=None):
            body, marker = evidence_body(sql)
            return evidence_call(lambda: own_dispatch(body), marker, identity_vals) if marker else own_dispatch(body)

        own_conn = _FakeConn("8.4.11", [])
        own_conn.run = own_kill_run
        owner = _own_owner(own_conn, 302)
        refused = locks.kill_session(
            own_conn,
            302,
            mode="connection",
            expect={
                "user": "app",
                "host": "127.0.0.1:40301",
                "trx_started": None,
                "ps_thread_id": None,
                "connection_identity": dbops.connection_identity(
                    {"host": "127.0.0.1", "port": 3306, "user": "dba", "ssl_mode": "DISABLED"},
                    dbops.connection_safety(),
                ),
                "server_identity": sess_rep["server_identity"],
            },
            settle_s=0,
            confirmed=True,
        )
        del owner
        self.assertEqual(refused["status"], "refused")
        self.assertIn("myflames opened", refused["message"])
        self.assertNotIn(secret, json.dumps(refused))


class TestConfigRedactionH2(unittest.TestCase):
    def test_empty_secret_line_does_not_swallow_next_option_line(self):
        for sep in ("\n", "\r\n"):
            text = "[mysqld]%svsql_rest.jwt_secret =%smax_connections = 500%s" % (sep, sep, sep)
            out = report._redact_config(text)
            self.assertIn("max_connections = 500", out)
            self.assertNotIn("max_connections = [redacted]", out)
            self.assertIn("vsql_rest.jwt_secret =[redacted]", out)

    def test_stacked_option_prefixes_redacted(self):
        cases = [
            "loose-maximum-vsql_rest.jwt_secret = sec_lm_1",
            "maximum-loose-vsql_rest.jwt_secret = sec_ml_2",
            "loose_maximum_vsql_rest.jwt_secret = sec_lmu_3",
            "--skip-loose-vsql_rest.jwt_secret = sec_sl_4",
            "--disable-enable-vsql_rest.jwt_secret = sec_de_5",
            "autoset-vsql_rest.jwt_secret = sec_auto_6",
            "persisted-loose-vsql_rest.jwt_secret = sec_pl_7",
        ]
        text = "\n".join(cases) + "\nmax_connections = 500\n"
        out = report._redact_config(text)
        for i in range(1, 8):
            self.assertNotIn("sec_", out)
        self.assertIn("max_connections = 500", out)

        extra_out = report._redact_config(
            "loose-maximum-custom_ext.api_token = custom_sec_9\ninnodb_buffer_pool_size = 1G\n",
            extra_names=["custom_ext.api_token"],
        )
        self.assertNotIn("custom_sec_9", extra_out)
        self.assertIn("innodb_buffer_pool_size = 1G", extra_out)


class TestUnexpectedErrorVariableScrubbingH3(unittest.TestCase):
    def _log_for(self, path, payload, err_msg):
        buf = io.StringIO()
        try:
            raise RuntimeError(err_msg)
        except RuntimeError:
            exc_info = sys.exc_info()
        with contextlib.redirect_stderr(buf):
            ui._log_unexpected_error(path, exc_info, payload)
        return buf.getvalue()

    def test_inventory_secret_variable_value_is_scrubbed(self):
        for var_name in ("vsql_rest.jwt_secret", "vsql_sys_var_sensitive_test.api_token"):
            secret = "inv_var_secret_'999'"
            payload = {"name": var_name, "value": secret, "mode": "global"}
            logged = self._log_for(
                "/api/live/variable/plan",
                payload,
                "failed with %r and %s" % (secret, json.dumps(secret)),
            )
            self.assertIn("[redacted]", logged)
            self.assertNotIn("inv_var_secret", logged)

    def test_flagged_secret_variable_value_is_scrubbed(self):
        secret1 = "flagged_secret_abc_1"
        logged1 = self._log_for(
            "/api/live/variable/apply",
            {"name": "custom_ext.token", "value": secret1, "sensitive": True, "mode": "global"},
            "boom value=%s" % secret1,
        )
        self.assertIn("[redacted]", logged1)
        self.assertNotIn(secret1, logged1)

        secret2 = "flagged_secret_bind_2"
        logged2 = self._log_for(
            "/api/live/variable/apply",
            {
                "name": "custom_ext.token",
                "value": secret2,
                "expect": {"value_bindings": {"global": "h"}, "statement": "SET GLOBAL custom_ext.token = '...'"},
            },
            "boom binding value=%s" % secret2,
        )
        self.assertIn("[redacted]", logged2)
        self.assertNotIn(secret2, logged2)

    def test_non_secret_variable_value_is_not_scrubbed(self):
        logged = self._log_for(
            "/api/live/variable/plan",
            {"name": "max_connections", "value": "512", "mode": "global"},
            "unexpected failure for 512",
        )
        self.assertIn("512", logged)


if __name__ == "__main__":
    unittest.main()
