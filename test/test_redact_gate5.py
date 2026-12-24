"""Gate 5 redaction regressions, timing bounds, and documented limits (G5-1..G5-4, P-6..P-8, H-1)."""
import json
import os
import re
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
    # This thread's CPU time: process CPU time also counts the suite's other threads.
    started = time.thread_time()
    fn(text)
    probe = time.thread_time() - started
    reps = max(1, int(min_sample / max(probe, 1e-4)) + 1)
    best = float("inf")
    for _ in range(2):
        while True:
            started = time.thread_time()
            for _ in range(reps):
                fn(text)
            elapsed = time.thread_time() - started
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
                # Absolute bounds leave room for slower CI runners (CPU time there is
                # about 4.5 times a developer Mac's); the ratio check below is what catches a
                # return to quadratic work (about 16 times for 4 times the text).
                self.assertLess(t16, 0.5, "%s 16384 took %.3fs" % (keyword, t16))
                self.assertLess(t65, 2.0, "%s 65536 took %.3fs" % (keyword, t65))
                self.assertLess(t65, 8.0 * max(t16, 1e-4), "%s ratio %.2fx" % (keyword, t65 / max(t16, 1e-9)))

    def test_g5_2_rds_secret_argument_walk_stays_linear(self):
        call = "CALL mysql.rds_set_external_master("
        bs = "\\"
        shapes = (
            ("S1", "\\'" + call + "'", ""),
            ("S2", call + "N'\\'", ""),
            ("S3", call + "\\n'\\'", ""),
            ("S4", call + "'\\'", ""),
            # R5-1: every walk reached its own string argument (the second
            # quote of '') and ran it to the end of the text. The units '',
            # \' and the CALL head in each of the six orders.
            ("R1", "''" + bs + "'" + call, ""),
            ("R1 order 2", "''" + call + bs + "'", ""),
            ("R1 order 3", bs + "'" + "''" + call, ""),
            ("R1 order 4", bs + "'" + call + "''", ""),
            ("R1 order 5", call + "''" + bs + "'", ""),
            ("R1 order 6", call + bs + "'" + "''", ""),
            ("R2 closing quote at the end", "''" + bs + "'" + call, "'"),
            ("R3 double quotes", '""' + bs + '"' + call, ""),
            ("R4 backticked 8.4 name", "''" + bs + "'CALL `mysql`.`rds_set_external_source_for_channel`(", ""),
        )
        for label, unit, tail in shapes:
            with self.subTest(shape=label):
                small = 4096
                text_s = unit * (small // len(unit)) + tail
                t_s = _best_cpu_time(dbops.redact, text_s)
                while t_s < 0.05 and small < 131072:
                    small *= 2
                    text_s = unit * (small // len(unit)) + tail
                    t_s = _best_cpu_time(dbops.redact, text_s)
                text_l = unit * ((small * 4) // len(unit)) + tail
                t_l = _best_cpu_time(dbops.redact, text_l)
                self.assertLess(
                    t_l, 8.0 * t_s,
                    "%s non-linear: n=%d %.4fs, 4n=%d %.4fs" % (label, small, t_s, small * 4, t_l),
                )
                text_65 = unit * (65536 // len(unit)) + tail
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


# The 3.6.0 frame pattern, kept as the oracle for the find-based check. Only
# short lines go through it here: it backtracks polynomially on long ones.
_OLD_FRAME_REDACTED = re.compile(r'^  (?:File|.*\[redacted\].*) ".*", (?:line|.*\[redacted\].*) \d+')


def _frame_stderr(size):
    """A failing statement echoed by the classic client: one indented line of
    the literal text `[redacted] ", ` (no credential needed) and a value with a
    line break, so the redacted text has one line fewer than the raw text."""
    unit = '[redacted] ", '
    line = "  " + unit * (size // len(unit))
    err = ("ERROR 1064 (42000) at line 3: You have an error in your SQL syntax; check the manual "
           "near 'x' at line 1\n")
    border = "-" * 14
    return border + "\n" + line + "\nSELECT PASSWORD('two\nlines')\n" + border + "\n\n" + err


class TestGate5Residuals(TempHome):
    """Gate 5 confirmation residuals (R5-1 is in test_g5_2 above)."""

    def _assert_linear_redact(self, label, make, bound_65):
        small = 4096
        t_s = _best_cpu_time(dbops.redact, make(small))
        while t_s < 0.05 and small < 131072:
            small *= 2
            t_s = _best_cpu_time(dbops.redact, make(small))
        t_l = _best_cpu_time(dbops.redact, make(small * 4))
        self.assertLess(t_l, 8.0 * t_s, "%s non-linear: n=%d %.4fs, 4n %.4fs" % (label, small, t_s, t_l))
        t_65 = _best_cpu_time(dbops.redact, make(65536))
        self.assertLess(t_65, bound_65, "%s 65536 took %.3fs" % (label, t_65))

    def test_r5_2_redacted_frame_check_matches_the_old_pattern(self):
        import random
        mark = "[redacted]"
        tokens = ["  ", " ", "File", mark, ' "', '"', '", ', ",", "line", " 1", "7", "x", "/a/b.py",
                  "<string>", "in f", "[", "]", "redacted", "\\d", "é", "\t"]
        rng = random.Random(20261209)
        matched = 0
        for _ in range(60000):
            line = ("  " if rng.random() < 0.85 else "") + "".join(
                rng.choice(tokens) for _ in range(rng.randint(0, 14)))
            want = _OLD_FRAME_REDACTED.match(line) is not None
            matched += want
            self.assertEqual(lc._is_redacted_frame(line), want, repr(line))
        self.assertGreater(matched, 0)
        for line, want in (
            ('  File "/usr/lib/x.py", line 12, in run', True),
            ('  [redacted] "/usr/lib/x.py", line 12, in run', True),
            ('  File "[redacted]", [redacted] 12, in run', True),
            ('  File "<string>", line 2, in <module>', True),
            ('  x [redacted] y "a", z [redacted] w 3', True),
            ('  File "a", lines 3', False),
            ('  File"a", line 3', False),
            ('   File "a", line 3', False),
            (' File "a", line 3', False),
            ('  File "a", line \u0663', True),
            ('  File "a\r", line 3', True),
            ('  File "a\n", line 3', False),
            ('  x [redacted] "a", [redacted]\n 3', False),
        ):
            with self.subTest(line=line):
                self.assertEqual(_OLD_FRAME_REDACTED.match(line) is not None, want)
                self.assertEqual(lc._is_redacted_frame(line), want)

    def test_r5_2_redacted_frame_check_is_linear_in_tool_error_line(self):
        pick = lambda s: lc.tool_error_line(s, ("conn-pw",))  # noqa: E731
        for size in (600, 1200):
            self.assertTrue(pick(_frame_stderr(size)).startswith("ERROR 1064 (42000) at line 3"))
        t_600 = _best_cpu_time(pick, _frame_stderr(600))
        t_1200 = _best_cpu_time(pick, _frame_stderr(1200))
        # The 3.6.0 pattern took about 2.8 s at 1,200 characters (exponent
        # 4.8), and hours near the 8,192-character limit: check the ratio
        # before timing the long line.
        self.assertLess(t_1200, 8.0 * max(t_600, 1e-4), "t600=%.5fs t1200=%.5fs" % (t_600, t_1200))
        t_8k = _best_cpu_time(pick, _frame_stderr(8100))
        self.assertLess(t_8k, 0.1, "8,100 characters took %.4fs" % t_8k)

    def test_r5_2_redacted_frame_check_is_linear_in_process_tool(self):
        from _client_tools_fixture import private_client_dir
        from unittest import mock
        folder = os.path.join(self.temp.name, "bin")
        private_client_dir(folder)
        connection = {"host": "127.0.0.1", "port": 3306, "user": "operator", "password": "conn-pw"}
        for size in (600, 1200):
            with self.subTest(size=size):
                script = "import sys\nsys.stderr.buffer.write(%r)\nsys.exit(1)\n" % (_frame_stderr(size).encode("utf-8"),)
                tool = os.path.join(folder, "test-tool")
                spent = []
                errors = []

                def work(job):
                    started = time.process_time()
                    try:
                        if os.name == "nt":
                            real_popen = lc.subprocess.Popen
                            with mock.patch("myflames.connector.checked_program", side_effect=lambda p, **kw: p), \
                                    mock.patch.object(lc.subprocess, "Popen",
                                                      side_effect=lambda argv, **kw: real_popen(
                                                          [sys.executable, "-c", script], **kw)):
                                return job.process_tool([tool], dict(os.environ))
                        with open(tool, "w", encoding="utf-8") as handle:
                            handle.write("#!" + sys.executable + "\n" + script)
                        os.chmod(tool, 0o700)
                        return job.process_tool([tool], dict(os.environ))
                    except lc.LifecycleError as exc:
                        errors.append(str(exc))
                        raise
                    finally:
                        spent.append(time.process_time() - started)

                job = lc.LifecycleJob("restore", work, dict(connection))
                job.run()
                self.assertTrue(errors and "ERROR 1064" in errors[0], errors)
                # The 3.6.0 pattern spent about 5.4 s CPU here at 1,200 characters.
                self.assertLess(spent[0], 1.0, "process_tool took %.3fs CPU" % spent[0])

    def test_r5_3_mysql_users_walks_stay_linear(self):
        shapes = (
            ("M1", "INSERT INTO mysql_users ("),
            ("M2", "INSERT INTO mysql_users VALUES ("),
            ("M3", "REPLACE INTO mysql_users(a) VALUES (1),("),
            # Heads whose scans read strings in another phase until they meet.
            ("M1 escaped quote, quote", "\\'INSERT INTO mysql_users ('"),
            ("M1 quote, escaped quote", "'\\'INSERT INTO mysql_users ("),
            ("M2 escaped quote", "\\'INSERT INTO mysql_users VALUES ('x', "),
        )
        for label, unit in shapes:
            with self.subTest(shape=label):
                self._assert_linear_redact(label, lambda size, unit=unit: unit * (size // len(unit)), 0.2)
        # Valid statements: every VALUES string hidden, the next statement kept.
        for sql in (
            "INSERT INTO mysql_users (username, password, default_hostgroup) VALUES ('app', 's3cr3t-R53', 10); SELECT 'keep-R53'",
            "REPLACE INTO main.mysql_users(username,password) VALUES ('a','s3cr3t-R53'),('b',CONCAT('x', 's3cr3t-R53')); SELECT 'keep-R53'",
            "INSERT INTO mysql_users (username, password, comment) VALUES ('app', 's3cr3t-R53', 'note (x)'), ('b', \"s3cr3t-R53\", ''); SELECT 'keep-R53'",
        ):
            with self.subTest(sql=sql[:60]):
                out = dbops.redact(sql)
                self.assertNotIn("s3cr3t-R53", out)
                self.assertIn("keep-R53", out)

    def test_r5_5_call_groups_hex_values_and_ssl_material_are_hidden(self):
        tail = "; SELECT 'keep-R55'"
        hex_pw = "73336372337431"
        rows = (
            ("parenthesised port", "CALL mysql.rds_set_external_master('src.example.test', (3306), 'repl', 's3cr3t-P6', 'mysql-bin.000031', 107, 1)"),
            ("nested groups", "CALL mysql.rds_set_external_source('src.example.test', ((3306)), 'repl', 's3cr3t-P6', 'mysql-bin.000031', 107, 1)"),
            ("function call as host", "CALL mysql.rds_set_external_source(CONCAT('src', '.example.test'), 3306, 'repl', 's3cr3t-P6', 'mysql-bin.000031', 107, 1)"),
            ("parenthesis in a string in a group", "CALL mysql.rds_set_external_source(CONCAT('src(', '.example.test'), 3306, 'repl', 's3cr3t-P6', 'f', 4, 0)"),
            ("function call as user", "CALL mysql.rds_set_external_source('src.example.test', 3306, LOWER('REPL'), 's3cr3t-P6', 'mysql-bin.000031', 107, 1)"),
            ("Azure, function call as host", "CALL mysql.az_replication_change_master(CONCAT('src', '.example.test'), 'repl', 's3cr3t-P6', 3306, 'mysql-bin.000002', 120, '')"),
            ("hex password", "CALL mysql.rds_set_external_source('src.example.test', 3306, 'repl', 0x" + hex_pw + ", 'mysql-bin.000031', 107, 1)"),
            ("X'' password", "CALL mysql.rds_set_external_source('src.example.test', 3306, 'repl', X'" + hex_pw + "', 'mysql-bin.000031', 107, 1)"),
            ("introduced hex password", "CALL mysql.rds_set_external_source('src.example.test', 3306, 'repl', _binary 0x" + hex_pw + ", 'f', 4, 0)"),
            ("bit password", "CALL mysql.rds_set_external_source('src.example.test', 3306, 'repl', 0b0111001101100101, 'f', 4, 0)"),
            ("b'' password", "CALL mysql.rds_set_external_source('src.example.test', 3306, 'repl', b'0111001101100101', 'f', 4, 0)"),
            ("ssl material (Aurora)", "CALL mysql.rds_import_binlog_ssl_material('{\"ssl_ca\":\"-----BEGIN CERTIFICATE-----\\nAAA\\n-----END CERTIFICATE-----\\n\",\"ssl_cert\":\"-----BEGIN CERTIFICATE-----\\nBBB\\n-----END CERTIFICATE-----\\n\",\"ssl_key\":\"-----BEGIN RSA PRIVATE KEY-----\\ns3cr3t-P6\\n-----END RSA PRIVATE KEY-----\\n\"}')"),
            ("ssl material backticked", "CALL `mysql`.`rds_import_binlog_ssl_material`('{\"ssl_key\":\"s3cr3t-P6\"}')"),
            ("ssl material in dynamic SQL", "PREPARE s FROM 'CALL mysql.rds_import_binlog_ssl_material(''{\"ssl_key\":\"s3cr3t-P6\"}'')'"),
        )
        session = types.SimpleNamespace(tab_id="t", profile_id="p", name="n", host="db", port=3306, engine="mysql")
        snap = {"error": {}, "counts": {"statements": 1, "run": 1, "rows": 0, "affected_rows": 0}, "duration_ms": 1, "state": "complete"}
        for label, sql in rows:
            with self.subTest(row=label):
                out = dbops.redact(sql + tail)
                self.assertNotIn("s3cr3t-P6", out)
                self.assertNotIn(hex_pw, out)
                self.assertNotIn("0111001101100101", out)
                self.assertIn("keep-R55", out)
                if "example.test" in sql:
                    self.assertIn(".example.test", out)
                run = types.SimpleNamespace(sql_text=sql, started_at="2026-12-09T00:00:00Z", kind="run", scope="all")
                self.assertNotIn("s3cr3t-P6", ed.history_entry(run, snap, session, "conn-pw")["sql"])
        # Statements that only name the procedures, or other calls, are kept.
        for kept in (
            "CALL mysql.rds_remove_binlog_ssl_material; SELECT 'keep-R55'",
            "SELECT 'CALL mysql.rds_import_binlog_ssl_material' AS doc, 'keep-R55'",
            "CALL mysql.rds_set_external_master_gtid_purged('3E11FA47-71CA-11E1-9E33-C80AA9429562:23'); SELECT 'keep-R55'",
            "SELECT CONCAT('a', (1), 0x41, X'42'), 'keep-R55' FROM t",
        ):
            with self.subTest(kept=kept[:50]):
                self.assertEqual(dbops.redact(kept), kept)
        # Known limit, pinned: strings inside a function call in an argument
        # are skipped with the group, not hidden; later arguments are.
        out = dbops.redact("CALL mysql.rds_set_external_source('h', 3306, 'repl', LOWER('s3cr3t-R55'), 'f', 4, 0)")
        self.assertIn("s3cr3t-R55", out)
        self.assertIn("'repl'".replace("repl", dbops.REDACTED), out)

    def test_r5_5_call_value_pass_only_hides_more(self):
        # The wider CALL walk runs after every other pass and only replaces:
        # whatever the text shows without it stays hidden with it. (Its spans
        # inside the credential pass showed text on malformed input.)
        import random
        from unittest import mock
        bs = "\\"
        heads = ["CALL mysql.rds_set_external_master(", "CALL mysql.az_replication_change_master(",
                 "CALL `mysql`.`rds_set_external_source_for_channel`(", "CALL mysql.rds_import_binlog_ssl_material(",
                 "INSERT INTO mysql_users ", "VALUES ", "PREPARE s FROM ", "REPLACE INTO main.mysql_users"]
        literals = ["'%s'", '"%s"', "''%s''", bs + "'%s" + bs + "'", "N'%s'", "X'%s'", "b'%s'", "0x%s", "'%s"]
        other = ["'", '"', "''", bs + "'", ", ", ")", "(", " ", "3306", "@v", ";", "(3306)", "LOWER(", "0b01", "\n"]
        rng = random.Random(20261209)
        count = 0
        for _ in range(3000):
            parts = []
            for _ in range(rng.randint(3, 20)):
                pick = rng.random()
                if pick < 0.2:
                    parts.append(rng.choice(heads))
                elif pick < 0.55:
                    count += 1
                    parts.append(rng.choice(literals) % ("abc%04x" % count))
                else:
                    parts.append(rng.choice(other))
            text = "".join(parts)
            out = dbops.redact(text)
            with mock.patch.object(dbops, "_redact_secret_call_values", side_effect=lambda value: value):
                before = dbops.redact(text)
            shown = set(re.findall(r"abc[0-9a-f]{4}", out))
            self.assertLessEqual(shown, set(re.findall(r"abc[0-9a-f]{4}", before)), repr(text))

    def test_r5_5_call_group_walk_stays_linear(self):
        call = "CALL mysql.rds_set_external_master('h', "
        for label, unit in (("open groups", call + "(("), ("closed groups", call + "(1), CONCAT('a', (2)), 0x41, "),
                            ("echo, escaped quote, call", "near '\\'CALL mysql.rds_set_external_master("),
                            ("SSL material call", "near '\\'CALL mysql.rds_import_binlog_ssl_material(")):
            with self.subTest(shape=label):
                self._assert_linear_redact(label, lambda size, unit=unit: unit * (size // len(unit)), 0.2)


if __name__ == "__main__":
    unittest.main()
