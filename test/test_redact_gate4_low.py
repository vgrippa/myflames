"""Regression and hardening tests for security gate 4 low items (G4-3, G4-4)
and pre-existing gaps (P-1, P-2, P-3, lifecycle native upgrade error description).
"""
import copy
import json
import os
import sys
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from myflames import dbops, editor_session as ed, lifecycle as lc, review_tokens  # noqa: E402
from myflames.connector import ConnectorError  # noqa: E402
from test_dbops import TempHome  # noqa: E402
from test_lifecycle import ReplayConnection, server_variables  # noqa: E402


class _UpgradeDenyConn(ReplayConnection):
    def __init__(self, failing_substring, exc_message):
        super().__init__(server_variables(version="8.0.46"), replay=[
            {"contains": "performance_schema.variables_info", "result": ""},
            {"contains": "performance_schema.persisted_variables", "result": ""},
            {"contains": "information_schema.KEYWORDS", "result": ""},
            {"contains": "information_schema.SCHEMATA", "result": ""},
            {"contains": "information_schema.COLUMNS", "result": ""},
        ])
        self.failing_substring = failing_substring
        self.exc_message = exc_message

    def run(self, sql, extra_flags=None, timeout=None):
        if self.failing_substring in sql:
            raise ConnectorError(self.exc_message)
        return super().run(sql, extra_flags=extra_flags, timeout=timeout)


class TestGate4LowRegressions(TempHome):
    def test_g4_3_json_doubled_quote_dashdash_tail(self):
        cases = (
            ("json SET PASSWORD:=''-- pw''",
             '{"sql": "EXECUTE IMMEDIATE \'SET\\nPASSWORD:=\'\'-- s3cr3t-G43A\'\'\';\\nSELECT 1;"}',
             "s3cr3t-G43A"),
            ("json PASSWORD(''-- x'')",
             '{"sql": "EXECUTE IMMEDIATE \'SELECT\\nPASSWORD(\'\'-- s3cr3t-G43B\'\')\';\\nSELECT 1;"}',
             "s3cr3t-G43B"),
            ("json OLD_PASSWORD(''-- x'')",
             '{"sql": "EXECUTE IMMEDIATE \'SELECT\\nOLD_PASSWORD(\'\'-- s3cr3t-G43C\'\')\';\\nSELECT 1;"}',
             "s3cr3t-G43C"),
            ("json PASSWORD(''# x'')",
             '{"sql": "EXECUTE IMMEDIATE \'SELECT\\nPASSWORD(\'\'# s3cr3t-G43D\'\')\';\\nSELECT 1;"}',
             "s3cr3t-G43D"),
            ("repr double-quoted PASSWORD(\"\"-- x\"\")",
             '\'EXECUTE IMMEDIATE "SET\\nPASSWORD:=""-- s3cr3t-G43E""";\\nSELECT 1;\'',
             "s3cr3t-G43E"),
        )
        for label, text, secret in cases:
            with self.subTest(case=label):
                out = dbops.redact(text)
                self.assertNotIn(secret, out, out)
        kept = "ALTER USER u IDENTIFIED BY 's3cr3t-G43F'-- note\nSELECT ''keep''"
        out_kept = dbops.redact(kept)
        self.assertNotIn("s3cr3t-G43F", out_kept)
        self.assertIn("-- note\nSELECT ''keep''", out_kept)

    def test_g4_4_escaped_linebreak_only_when_no_quote_open(self):
        leaks = (
            ("near echo PASSWORD FOR app",
             "near 'PASSWORD FOR app = 'BY a\\n' REPLACE ',s3cr3t-G44A' at line 1",
             "s3cr3t-G44A"),
            ("mysql client block echo",
             "--------------\nALTER USER 'app'@'%' IDENTIFIED BY 's3cr3t-ONE9\\n' REPLACE _utf8mb4')s3cr3t-G44B;'\n"
             "--------------\n\nERROR 1064 (42000) at line 3: You have an error in your SQL syntax; check the manual "
             "that corresponds to your MySQL server version for the right syntax to use near "
             "'BY 's3cr3t-ONE9\\n' REPLACE _utf8mb4')s3cr3t-G44B;'' at line 1",
             "s3cr3t-G44B"),
            ("chinese echo replace",
             "ERROR 1064 (42000): 你有一个 SQL 语法错误 附近''s3cr3t-ONE9\\n' REPLACE _utf8mb4')s3cr3t-G44C;'' 在第 1 行",
             "s3cr3t-G44C"),
            ("german echo via using",
             "ERROR 1064 (42000): Fehler in der SQL-Syntax. Bitte die korrekte Syntax im Handbuch nachschlagen bei "
             "''中s3cr3t-ONE9\\n' OR mysql_native_password USING N' AS s3cr3t-G44D '' in Zeile 1",
             "s3cr3t-G44D"),
            ("russian echo replace",
             "У вас ошибка в запросе. около ''s3cr3t-ONE9\\n' REPLACE _utf8mb4')s3cr3t-G44E;'' на строке 1",
             "s3cr3t-G44E"),
            ("truncated near echo",
             "near 'BY a\\n' REPLACE ',s3cr3t-G44F' at line 1",
             "s3cr3t-G44F"),
            ("plain literal then replace",
             "SELECT 'x\\n' REPLACE ',s3cr3t-G44G'",
             "s3cr3t-G44G"),
            ("repr escaped quote literal then replace",
             "DBError(1064, 'SELECT \\'x\\\\n\\' REPLACE \\',s3cr3t-G44H\\'')",
             "s3cr3t-G44H"),
        )
        for label, text, secret in leaks:
            with self.subTest(case=label):
                out = dbops.redact(text)
                self.assertNotIn(secret, out, out)
        for kept in (
            '{"sql": "SELECT\\n\'PASSWORD\', \'keep\'"}',
            "DBError(1064, 'SELECT\\n\\'PASSWORD\\', \\'keep\\'')",
        ):
            with self.subTest(kept=kept):
                self.assertEqual(dbops.redact(kept), kept)
        # A quoted password word that starts a statement with no query head
        # (after a ';') fails closed under the G4-1 rule: the text after it
        # is hidden. Over-hiding is the documented side of that trade.
        hidden = '{"sql": "SELECT \'a\';\\n\'PASSWORD\', \'keep\'"}'
        self.assertNotIn("'keep'", dbops.redact(hidden))

    def test_p1_replace_last_pass_gate_audit_and_job_line(self):
        cases = (
            ("bare near replace", "near 'REPLACE 's3cr3t-P1A'' at line 1", "s3cr3t-P1A"),
            ("mariadb 1064 replace retain",
             "ERROR 1064 (42000) at line 9: You have an error in your SQL syntax; check the manual that corresponds "
             "to your MariaDB server version for the right syntax to use near 'REPLACE 's3cr3t-P1B' RETAIN CURRENT' "
             "at line 1",
             "s3cr3t-P1B"),
        )
        for label, message, secret in cases:
            with self.subTest(case=label):
                self.assertNotIn(secret, dbops.redact(message))
                trail = dbops.AuditTrail(
                    self.store, "editor_run", "ui",
                    connection={"host": "db.example.test", "port": 3306, "user": "dba"},
                    password="conn-pw-not-in-text",
                )
                audit_id = trail.attempt(["SELECT 1"])
                trail.complete("error", outcome="error", error=1064, message=message)
                record = next(row for row in self.store.audit_records() if row["id"] == audit_id)
                self.assertNotIn(secret, record["message"])
                self.assertNotIn(secret, json.dumps(record))

                job = lc.LifecycleJob("restore", lambda j: None, {"host": "db", "port": 3306, "user": "dba", "password": "pw"})
                job.emit(message, "stderr")
                events_text = "\n".join(e["text"] for e in job.snapshot()["events"])
                self.assertNotIn(secret, events_text)
        for kept in (
            "SELECT REPLACE('hello', 'l', 'x')",
            "REPLACE INTO t VALUES ('keep-me')",
            "CREATE OR REPLACE VIEW v AS SELECT 'keep-me'",
        ):
            with self.subTest(kept=kept):
                self.assertEqual(dbops.redact(kept), kept)

    def test_p2_rds_and_azure_introducers_and_doubled_quotes(self):
        cases = (
            ("rds N introducer",
             "CALL mysql.rds_set_external_master('src.example.test', 3306, 'repl', N'P2Sec-A', 'bin.1', 4, 0)",
             "P2Sec-A"),
            ("rds_source _utf8mb4 introducer",
             "CALL mysql.rds_set_external_source(N'src.example.test', 3306, _utf8mb4'repl', _utf8mb4 'P2Sec-B', 'bin.1', 4, 0)",
             "P2Sec-B"),
            ("rds_auto_position _binary introducer",
             "CALL mysql.rds_set_external_master_with_auto_position('src.example.test', 3306, 'repl', _binary 'P2Sec-C', 1)",
             "P2Sec-C"),
            ("rds_delay _binary glued",
             "CALL mysql.rds_set_external_master_with_delay('src.example.test', 3306, 'repl', _binary'P2Sec-D', 'bin.1', 4, 60)",
             "P2Sec-D"),
            ("az _utf8mb4 introducer",
             "CALL mysql.az_replication_change_master('src.example.test', 'repl', _utf8mb4'P2Sec-E', 3306, 'bin.1', 120, '')",
             "P2Sec-E"),
            ("az_gtid N introducer",
             "CALL mysql.az_replication_change_master_with_gtid('src.example.test', 'repl', N'P2Sec-F', 'uuid:1-2')",
             "P2Sec-F"),
            ("rds PREPARE doubled quotes",
             "PREPARE s FROM 'CALL mysql.rds_set_external_master(''h'', 3306, ''repl'', ''P2Sec-G'', ''bin.1'', 4, 0)'; SELECT 'keep'",
             "P2Sec-G"),
            ("az EXECUTE IMMEDIATE doubled quotes + N",
             "EXECUTE IMMEDIATE 'CALL mysql.az_replication_change_master(''h'', ''repl'', N''P2Sec-H'', 3306, ''f'', 120, '''')'; SELECT 'keep'",
             "P2Sec-H"),
            ("rds PREPARE double quotes + _utf8mb4",
             'PREPARE s FROM "CALL mysql.rds_set_external_master(""h"", 3306, ""repl"", _utf8mb4 ""P2Sec-I"", ""bin.1"", 4, 0)"; SELECT "keep"',
             "P2Sec-I"),
            ("rds PREPARE doubled quotes value starting with paren and comma",
             "PREPARE s FROM 'CALL mysql.rds_set_external_master(''h'', 3306, ''repl'', _binary '')P2Sec-J'', ''bin.1'', 4, 0)'; SELECT 'keep'",
             "P2Sec-J"),
            ("rds PREPARE doubled quotes unquoted prior args comma-led value",
             "PREPARE s FROM 'CALL mysql.rds_set_external_master(@h, 3306, @u, '',P2Sec-K'', ''bin.1'', 4, 0)'; SELECT 'keep'",
             "P2Sec-K"),
            ("rds PREPARE doubled quotes comma-led value",
             "PREPARE s FROM 'CALL mysql.rds_set_external_master(''h'', 3306, ''repl'', '',P2Sec-L'', ''bin.1'', 4, 0)'; SELECT 'keep'",
             "P2Sec-L"),
        )
        session = types.SimpleNamespace(tab_id="t1", profile_id="p1", name="prod", host="db.example.test",
                                        port=3306, engine="mysql")
        snapshot = {"counts": {"statements": 1, "run": 1, "rows": 0, "affected_rows": 0},
                    "duration_ms": 1.0, "state": "done", "error": None}
        for label, sql, secret in cases:
            with self.subTest(case=label):
                out = dbops.redact(sql)
                self.assertNotIn(secret, out, out)
                if "SELECT 'keep'" in sql:
                    self.assertIn("SELECT 'keep'", out)
                if 'SELECT "keep"' in sql:
                    self.assertIn('SELECT "keep"', out)
                run = types.SimpleNamespace(sql_text=sql, started_at="2026-12-08T00:00:00+00:00",
                                            kind="run", scope="all")
                history = ed.history_entry(run, snapshot, session)
                self.assertNotIn(secret, history["sql"])
                trail = dbops.AuditTrail(
                    self.store, "editor_run", "ui",
                    {"host": "db.example.test", "port": 3306, "user": "dba"},
                )
                audit_id = trail.attempt([sql])
                trail.complete("ok", outcome="ok")
                record = next(row for row in self.store.audit_records() if row["id"] == audit_id)
                self.assertNotIn(secret, json.dumps(record))

    def test_lifecycle_native_upgrade_error_description_redacts_in_default_mode(self):
        conn = _UpgradeDenyConn("FROM mysql.user", "SELECT denied near clause USING 'NativeUpgradeSec'")
        report = lc.upgrade_check(conn, "8.4.0", {"host": "db", "port": 3306, "user": "dba"}, {"tools": {}})
        native = next(c for c in report["checks"] if c["id"] == "native_password_users")
        self.assertEqual(native["status"], "not_checked")
        self.assertNotIn("NativeUpgradeSec", native["description"])
        # Direct _native_upgrade call also redacts the exception description in default mode.
        checks = lc._native_upgrade(conn, {"version": "8.0.46", "flavor": "mysql"}, (8, 4, 0))
        direct_native = next(c for c in checks if c["id"] == "native_password_users")
        self.assertNotIn("NativeUpgradeSec", direct_native["description"])

    def test_p3_empty_and_prose_doubled_quotes_before_separators_stay_intact(self):
        kept_cases = (
            ("two empty BY passwords",
             "ALTER USER u IDENTIFIED BY ''; SELECT 1; ALTER USER v IDENTIFIED BY ''"),
            ("two empty VIA USING branches",
             "CREATE USER u IDENTIFIED VIA a USING '' OR b USING ''"),
            ("two empty EXECUTE USING params",
             "EXECUTE s USING '', ''; SELECT 'keep'"),
            ("prose literal with apostrophes around spaces",
             "SELECT 'tip: USING '' is '' ok'; SELECT 'keep'"),
        )
        for label, sql in kept_cases:
            with self.subTest(case=label):
                out = dbops.redact(sql)
                self.assertIn("SELECT 1;" if "SELECT 1;" in sql else "SELECT 'keep'" if "SELECT 'keep'" in sql else "OR b USING", out)
        # Ensure normal empty string arg in RDS call before ',' still hides only the empty string.
        rds_empty = "CALL mysql.rds_set_external_master('h', 3306, 'repl', '', 'bin.1', 4, 0); SELECT 'keep'"
        out_rds = dbops.redact(rds_empty)
        self.assertIn("SELECT 'keep'", out_rds)

    def test_review_tokens_still_bind_raw_unredacted_rds_and_replace_sql(self):
        for sql in (
            "ALTER USER 'app'@'%' IDENTIFIED BY 'new-pw' REPLACE 'old-pw'",
            "CALL mysql.rds_set_external_master('h', 3306, 'repl', N'rds-pw', 'bin.1', 4, 0)",
        ):
            with self.subTest(sql=sql):
                redacted = dbops.redact(sql)
                self.assertNotEqual(redacted, sql)
                tokens = review_tokens.ReviewTokens()
                token = tokens.issue("accounts_apply", "db.example.test:3306", {"statements": [sql]})
                with self.assertRaises(ValueError):
                    tokens.check(token, "accounts_apply", "db.example.test:3306", {"statements": [redacted]})
                tokens.check(token, "accounts_apply", "db.example.test:3306", {"statements": [sql]}, consume=True)

    def test_gate4_low_paths_stay_linear_cpu_time(self):
        def cpu_best(text):
            best = float("inf")
            for _ in range(2):
                started = time.process_time()
                dbops.redact(text)
                elapsed = time.process_time() - started
                if elapsed < best:
                    best = elapsed
            return best

        shapes = (
            ("G4-3 one-line -- tail", lambda n: "ALTER USER u IDENTIFIED BY 'a'-- " * n),
            ("G4-4 escaped-break replace", lambda n: "near 'PASSWORD FOR app = 'BY a\\n' REPLACE ',pw' " * n),
            ("P-2 rds doubled-quote", lambda n: "CALL mysql.rds_set_external_master(''h'', 3306, ''r'', ''pw'', ''f'', 4, 0); " * n),
            ("P-2 rds unclosed ddq", lambda n: "CALL mysql.rds_set_external_master(''x" * n),
            ("P-1 replace fn", lambda n: "SELECT REPLACE('a', 'b', 'c'); " * n),
        )
        for label, make in shapes:
            with self.subTest(shape=label):
                n = 1000
                # Keep the measurement that ended the loop: measuring the same
                # size again can come out under the floor on a busy runner.
                t_small = cpu_best(make(n))
                while t_small < 0.05 and n < 400000:
                    n *= 2
                    t_small = cpu_best(make(n))
                t_large = cpu_best(make(n * 4))
                if t_small < 0.05:
                    # Too fast to give a stable ratio: bound the absolute time.
                    self.assertLess(t_large, 0.5, "%s: 4n=%d took %.4fs" % (label, n * 4, t_large))
                    continue
                self.assertLess(
                    t_large, 8.0 * t_small,
                    "%s non-linear: n=%d %.4fs, 4n=%d %.4fs (%.2fx)"
                    % (label, n, t_small, n * 4, t_large, t_large / max(t_small, 1e-9)),
                )


if __name__ == "__main__":
    unittest.main()
