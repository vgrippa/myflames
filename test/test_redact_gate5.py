"""Gate 5 redaction regressions, timing bounds, and documented limits (G5-1..G5-4, P-6..P-8, H-1)."""
import json
import os
import sys
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from myflames import dbops, editor_session as ed, lifecycle as lc, review_tokens  # noqa: E402
from test_dbops import TempHome  # noqa: E402


class _MemoryAuditStore(object):
    def __init__(self):
        self.row = {}

    def audit_insert(self, row):
        self.row.update(row)

    def audit_complete(self, audit_id, fields):
        self.row.update(fields)
        return True


def _best_cpu_time(fn, text, min_sample=0.05):
    started = time.process_time()
    fn(text)
    probe = time.process_time() - started
    reps = max(1, int(min_sample / max(probe, 1e-4)) + 1)
    best = float("inf")
    for _ in range(2):
        while True:
            started = time.process_time()
            for _ in range(reps):
                fn(text)
            elapsed = time.process_time() - started
            if elapsed >= min_sample or reps >= 100000:
                break
            reps = max(reps * 2, int(min_sample / max(elapsed / reps, 1e-6)) + 1)
        per_call = elapsed / reps
        if per_call < best:
            best = per_call
    return best


class TestGate5Fixes(TempHome):
    def test_g5_1_escaped_break_memo_and_head_first_stay_fast_and_linear(self):
        def make_stmt(size, keyword):
            unit = "\\n'" + keyword + "' "
            block = unit * max(1, 240 // len(unit)) + '";" '
            return ("SELECT " + block * (size // len(block) + 1))[:size]

        for keyword in ("USING", "PASSWORD", "REPLACE"):
            with self.subTest(keyword=keyword):
                s16 = make_stmt(16384, keyword)
                s65 = make_stmt(65536, keyword)
                t16 = _best_cpu_time(dbops.redact, s16)
                t65 = _best_cpu_time(dbops.redact, s65)
                self.assertLess(t16, 0.25, "%s 16384 took %.3fs" % (keyword, t16))
                self.assertLess(t65, 1.0, "%s 65536 took %.3fs" % (keyword, t65))
                self.assertLess(t65, 8.0 * max(t16, 1e-4), "%s ratio %.2fx" % (keyword, t65 / max(t16, 1e-9)))

    def test_g5_2_rds_secret_argument_walk_stays_linear(self):
        call = "CALL mysql.rds_set_external_master("
        shapes = (
            ("S1", "\\'" + call + "'"),
            ("S2", call + "N'\\'"),
            ("S3", call + "\\n'\\'"),
            ("S4", call + "'\\'"),
        )
        for label, unit in shapes:
            with self.subTest(shape=label):
                small = 4096
                text_s = unit * (small // len(unit))
                t_s = _best_cpu_time(dbops.redact, text_s)
                while t_s < 0.05 and small < 131072:
                    small *= 2
                    text_s = unit * (small // len(unit))
                    t_s = _best_cpu_time(dbops.redact, text_s)
                text_l = unit * ((small * 4) // len(unit))
                t_l = _best_cpu_time(dbops.redact, text_l)
                self.assertLess(
                    t_l, 8.0 * t_s,
                    "%s non-linear: n=%d %.4fs, 4n=%d %.4fs" % (label, small, t_s, small * 4, t_l),
                )
                text_65 = unit * (65536 // len(unit))
                t_65 = _best_cpu_time(dbops.redact, text_65)
                self.assertLess(t_65, 0.2, "%s 65536 took %.3fs" % (label, t_65))

    def test_p6_documented_rds_names_and_backticks_redact_in_history_and_audit(self):
        calls = (
            ("8.0 master", "CALL mysql.rds_set_external_master('src.example.test', 3306, 'repl', 's3cr3t-P6', 'mysql-bin.000031', 107, 1)"),
            ("8.0 master auto position", "CALL mysql.rds_set_external_master_with_auto_position('src.example.test', 3306, 'repl', 's3cr3t-P6', 1, 0)"),
            ("8.0 master delay", "CALL mysql.rds_set_external_master_with_delay('src.example.test', 3306, 'repl', 's3cr3t-P6', 'mysql-bin.000031', 107, 1, 3600)"),
            ("8.4 source", "CALL mysql.rds_set_external_source('src.example.test', 3306, 'repl', 's3cr3t-P6', 'mysql-bin.000031', 107, 1)"),
            ("8.4 source auto position", "CALL mysql.rds_set_external_source_with_auto_position('src.example.test', 3306, 'repl', 's3cr3t-P6', 1, 0)"),
            ("8.4 source delay", "CALL mysql.rds_set_external_source_with_delay('src.example.test', 3306, 'repl', 's3cr3t-P6', 'mysql-bin.000031', 107, 1, 3600)"),
            ("multi-source", "CALL mysql.rds_set_external_source_for_channel('src.example.test', 3306, 'repl', 's3cr3t-P6', 'mysql-bin.000031', 107, 1, 'channel_1')"),
            ("multi-source auto position", "CALL mysql.rds_set_external_source_with_auto_position_for_channel('src.example.test', 3306, 'repl', 's3cr3t-P6', 1, 0, 'channel_1')"),
            ("multi-source delay", "CALL mysql.rds_set_external_source_with_delay_for_channel('src.example.test', 3306, 'repl', 's3cr3t-P6', 'mysql-bin.000031', 107, 1, 3600, 'channel_1')"),
            ("8.0 master backticks", "CALL `mysql`.`rds_set_external_master`('src.example.test', 3306, 'repl', 's3cr3t-P6', 'mysql-bin.000031', 107, 1)"),
            ("8.0 master name backticks", "CALL mysql.`rds_set_external_master`('src.example.test', 3306, 'repl', 's3cr3t-P6', 'mysql-bin.000031', 107, 1)"),
            ("8.4 source name backticks", "CALL mysql.`rds_set_external_source_for_channel`('src.example.test', 3306, 'repl', 's3cr3t-P6', 'mysql-bin.000031', 107, 1, 'channel_1')"),
            ("Azure backticks", "CALL `mysql`.`az_replication_change_master`('src.example.test', 'repl', 's3cr3t-P6', 3306, 'mysql-bin.000002', 120, '')"),
        )
        session = types.SimpleNamespace(tab_id="t", profile_id="p", name="n", host="db", port=3306, engine="mysql")
        snap = {"error": {}, "counts": {"statements": 1, "run": 1, "rows": 0, "affected_rows": 0}, "duration_ms": 1, "state": "complete"}
        for label, sql in calls:
            with self.subTest(call=label):
                self.assertNotIn("s3cr3t-P6", dbops.redact(sql))
                run = types.SimpleNamespace(sql_text=sql, started_at="2026-12-08T00:00:00Z", kind="run", scope="all")
                history = ed.history_entry(run, snap, session, "conn-pw")
                self.assertNotIn("s3cr3t-P6", history["sql"])
                store = _MemoryAuditStore()
                trail = dbops.AuditTrail(store, "editor_run", "ui", connection={"host": "db", "port": 3306, "user": "dba"}, password="conn-pw")
                trail.attempt([sql])
                trail.complete("ok", outcome="ok")
                self.assertNotIn("s3cr3t-P6", store.row["statements"])

    def test_p6_review_tokens_still_bind_raw_rds_source_call(self):
        raw_sql = "CALL mysql.rds_set_external_source_for_channel('src.example.test', 3306, 'repl', 's3cr3t-P6', 'mysql-bin.000031', 107, 1, 'ch1')"
        redacted = dbops.redact(raw_sql)
        self.assertNotIn("s3cr3t-P6", redacted)
        tokens = review_tokens.ReviewTokens()
        token = tokens.issue("accounts_apply", "db.example.test:3306", {"statements": [raw_sql]})
        with self.assertRaises(ValueError):
            tokens.check(token, "accounts_apply", "db.example.test:3306", {"statements": [redacted]})
        tokens.check(token, "accounts_apply", "db.example.test:3306", {"statements": [raw_sql]}, consume=True)

    def test_p7_traceback_header_redacted_stays_linear(self):
        border = "-" * 14
        err = "ERROR 1064 (42000) at line 3: You have an error in your SQL syntax; check the manual near 'x' at line 1\n"

        def stderr(k, prefix="SELECT "):
            stmt = prefix + "PASSWORD('x'), " * k + "PASSWORD('two\nlines')"
            return border + "\n" + stmt + "\n" + border + "\n\n" + err

        for prefix in ("SELECT ", "  SELECT "):
            with self.subTest(prefix=prefix):
                t_30k = _best_cpu_time(lambda s: lc.tool_error_line(s, ("conn-pw",)), stderr(2000, prefix))
                t_120k = _best_cpu_time(lambda s: lc.tool_error_line(s, ("conn-pw",)), stderr(8000, prefix))
                self.assertLess(t_120k, 8.0 * max(t_30k, 1e-4), "t30k=%.4fs t120k=%.4fs" % (t_30k, t_120k))
                # About 0.25 s CPU on a developer Mac; CI runners are slower. The ratio
                # above catches non-linear growth; this bound catches a regression
                # back to the quadratic regex (several seconds at this size).
                self.assertLess(t_120k, 2.0, "t120k=%.4fs" % t_120k)

        tb = (
            "Traceback (most recent call last):\n"
            "  File \"<string>\", line 2, in <module>\n"
            "    raise ValueError('bad')\n"
            "ValueError: failed\n"
        )
        self.assertEqual(lc.tool_error_line(tb, ("Traceback",)), "ValueError: failed")

    def test_h1_doubled_quote_flag_is_per_quote_character(self):
        cases = (
            'CALL mysql.rds_set_external_master(""h"", 3306, "r", \'\', \'bin.1\', 4, 0); SELECT \'keep-H1\'',
            'EXECUTE IMMEDIATE "CALL mysql.az_replication_change_master(\'KEEPhost.example.test\', \'repl\', ""s3cr3t-H1"", 3306, \'mysql-bin.000001\', 120, \'\')"; SELECT "keep-H1"',
            "PREPARE s FROM 'CALL mysql.rds_set_external_master(''KEEPhost.example.test'', 3306, ''repl'', \"\", ''s3cr3t-H1'', ''bin.1'', 4, 0)'; SELECT 'keep-H1'",
        )
        for sql in cases:
            with self.subTest(sql=sql[:50]):
                out = dbops.redact(sql)
                self.assertIn("keep-H1", out)
                self.assertNotIn("s3cr3t-H1", out)

    def test_g5_3_truncated_mid_value_replace_echoes_stay_hidden(self):
        for msg in (
            "near 'a\\n' REPLACE ',s3cr3t-G53A' at line 1",
            "У вас ошибка в запросе около 'a\\n' REPLACE ',s3cr3t-G53B' на строке 1",
            "ERROR 1064 (42000): 你有一个 SQL 语法错误 附近'a\\n' REPLACE ',s3cr3t-G53C' 在第 1 行",
        ):
            with self.subTest(msg=msg[:40]):
                self.assertNotIn("s3cr3t-G53", dbops.redact(msg))

    def test_g5_4_and_p8_documented_residues_pinned_and_valid_statements_kept(self):
        # P-8 valid non-query statements stay unredacted (moving _is_localized_echo_open
        # before glued-and-separated would hide them because non-query heads fail closed).
        for kept in (
            "SELECT * FROM t WHERE a LIKE '%password', x",
            "SELECT 'reset the password', x = 1",
            "SHOW GLOBAL VARIABLES LIKE '%password'; SELECT 1",
            "INSERT INTO notes VALUES (1, 'reset the password'); SELECT 1;",
            "DELETE FROM app_settings WHERE k = 'password=' AND tenant_id = 7",
            "INSERT INTO kv (k, v) VALUES ('db_password =', 'keep me')",
        ):
            with self.subTest(kept=kept):
                self.assertEqual(dbops.redact(kept), kept)

        # P-8 known limit pinned: separator right after a glued keyword inside an echo.
        self.assertIn(
            "s3cr3t-XYZ",
            dbops.redact(
                "ERROR 1064 (42000) at line 7: You have an error in your SQL syntax; check the manual "
                "that corresponds to your MySQL server version for the right syntax to use near "
                "'IDENTIFIED BY',s3cr3t-XYZ' REQUIRE SSL' at line 1"
            ),
        )

        # G5-4 known residue pinned: query-head message prefix before a non-English echo
        # without 1064/error/syntax/fehler/bei.
        for msg in (
            "Table restore failed: У вас ошибка в запросе. Изучите документацию по используемой версии MySQL на предмет корректного синтаксиса около 'PASSWORD('+s3cr3t,XYZ=')' на строке 1",
            "Do not retry: Algo está equivocado en su sintax cerca 'SOURCE_PASSWORD='/s3cr3t-XYZ,', SOURCE_SSL=1' en la linea 1",
        ):
            with self.subTest(msg=msg[:30]):
                self.assertIn("s3cr3t", dbops.redact(msg))


if __name__ == "__main__":
    unittest.main()
