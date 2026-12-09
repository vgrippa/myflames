"""Gate 4 redaction regressions and invariants (G4-1, G4-2, G4-5).

G4-1: _literal_then_operator and _is_localized_echo_open fail closed unless the
statement holding the literal starts with a query head (SELECT, WITH, VALUES,
TABLE, DO, RETURN) after the last semicolon in the 512-character window.
G4-2: _ClauseGaps.backslash_run_end memoizes every walked backslash position and
_clause_execute_parens skips non-quote backslash runs so parenthesized USING and
concatenation walks stay linear.
G4-5: cross-language echo tests and CPU-time (>= 50 ms) ratio-bound linearity
tests prove the documented claims.
"""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from myflames import dbops, lifecycle, review_tokens  # noqa: E402
from test_dbops import TempHome  # noqa: E402


# Exact ER_PARSE_ERROR formats from mysql-server/share/messages_to_clients.txt
# and mariadb-server/sql/share/errmsg-utf8.txt across seven non-English locales.
LOCALIZED_ER_PARSE_ERROR = (
    ("ru_mysql",
     "У вас ошибка в запросе. Изучите документацию по используемой версии MySQL "
     "на предмет корректного синтаксиса около '%s' на строке 1"),
    ("ja_mysql",
     "SQL構文エラーです。バージョンに対応するマニュアルを参照して正しい構文を確認してください。"
     " : '%s' 付近 1 行目"),
    ("ko_mysql",
     "'SQL 구문에 오류가 있습니다.' 에러 같읍니다. ('%s' 명령어 라인 1)"),
    ("es_mysql",
     "Algo está equivocado en su sintax cerca '%s' en la linea 1"),
    ("es_mariadb",
     "Existe un error en su sintaxis SQL; revise el manual que se corresponde con "
     "su versión del servidor MariaDB para averiguar la sintaxis correcta a "
     "utilizar cerca de '%s' en la línea 1"),
    ("pt_mysql",
     "Você tem um erro de sintaxe no seu SQL próximo a '%s' na linha 1"),
    ("da_mysql",
     "Der er en fejl i SQL syntaksen nær '%s' på linje 1"),
    ("hi_mariadb",
     "आपके SQL सिंटेक्स मैं गलती है; सही सिंटेक्स के लिए अपने MariaDB सर्वर "
     "संस्करण के मैन्युअल की सहायता लें के पास '%s' लाइन 1 में"),
)

G4_1_TAILS = (
    "PASSWORD('+Zq7Wm,Kx4Pv=')",
    "SOURCE_PASSWORD='/Zq7Wm,Kx4Pv,', SOURCE_SSL=1",
    "IDENTIFIED BY'-Zq7Wm;Kx4Pv ' REQUIRE SSL",
    "admin.rotate_password('*Zq7Wm,Kx4Pv=', 1)",
)

G4_1_PREFIXES = (
    ("bare", ""),
    ("error_1064", "ERROR 1064 (42000) at line 7: "),
)

G4_1_SECRETS = ("Zq7Wm", "Kx4Pv")


class _MemoryAuditStore(object):
    """Minimal audit store capturing the completed row written by AuditTrail."""

    def __init__(self):
        self.row = {}

    def audit_insert(self, row):
        self.row.update(row)

    def audit_complete(self, audit_id, fields):
        self.row.update(fields)
        return True


def _write_fake_client(home, name, stderr_text, exit_code=1):
    bin_dir = os.path.join(home, "bin")
    os.makedirs(bin_dir, mode=0o700, exist_ok=True)
    script = os.path.join(bin_dir, name)
    body = (
        "#!" + sys.executable + "\n"
        "import sys\n"
        "sys.stderr.buffer.write(%r)\n"
        "sys.stderr.flush()\n"
        "sys.exit(%d)\n"
    ) % (stderr_text.encode("utf-8"), exit_code)
    with open(script, "w", encoding="utf-8") as handle:
        handle.write(body)
    os.chmod(script, 0o755)
    return script


class TestGate4LocalizedEchoRedaction(TempHome):
    def test_operator_led_echoes_across_seven_languages_are_redacted(self):
        for lang, fmt in LOCALIZED_ER_PARSE_ERROR:
            for tail in G4_1_TAILS:
                for p_name, prefix in G4_1_PREFIXES:
                    message = prefix + (fmt % tail)
                    with self.subTest(lang=lang, prefix=p_name, tail=tail):
                        redacted = dbops.redact(message)
                        for secret in G4_1_SECRETS:
                            self.assertNotIn(secret, redacted)

    def test_non_echo_prose_and_comment_bypass_variants_fail_closed(self):
        cases = (
            ("bare prose no echo wording", "x 'IDENTIFIED BY'+Zq7Wm,Kx4Pv' y'"),
            ("bare prose exact gate shape", "x 'IDENTIFIED BY'+pw,' y'"),
            ("comment semicolon fake SELECT", "/* ; SELECT */ 'IDENTIFIED BY'+Zq7Wm,Kx4Pv' y'"),
            ("line comment semicolon fake SELECT", "-- ; SELECT\n'IDENTIFIED BY'+Zq7Wm,Kx4Pv' y'"),
            ("truncated 512-char window", "SELECT 1, " + ("a," * 280) + " 'IDENTIFIED BY'+Zq7Wm,Kx4Pv' y'"),
            ("spaces before non-query head", " " * 400 + "X 'IDENTIFIED BY'+Zq7Wm,Kx4Pv' y'"),
            ("block comments before non-query head", "/* */" * 80 + "X 'IDENTIFIED BY'+Zq7Wm,Kx4Pv' y'"),
        )
        for label, text in cases:
            with self.subTest(case=label):
                out = dbops.redact(text)
                self.assertNotIn("Zq7Wm", out)
                self.assertNotIn("Kx4Pv", out)
                if "pw" in text:
                    self.assertNotIn("pw", out)

    def test_localized_comment_rule_echoes_across_seven_languages_fail_closed(self):
        tail = "PASSWORD /* c */ ' Zq7WmKx4Pv'"
        for lang, fmt in LOCALIZED_ER_PARSE_ERROR:
            for p_name, prefix in G4_1_PREFIXES:
                message = prefix + (fmt % tail)
                with self.subTest(lang=lang, prefix=p_name):
                    out = dbops.redact(message)
                    self.assertNotIn("Zq7Wm", out)
                    self.assertNotIn("Kx4Pv", out)

    def test_message_only_audit_rows_hide_localized_echoes(self):
        for lang, fmt in LOCALIZED_ER_PARSE_ERROR:
            for tail in G4_1_TAILS:
                for p_name, prefix in G4_1_PREFIXES:
                    message = prefix + (fmt % tail)
                    with self.subTest(lang=lang, prefix=p_name, tail=tail):
                        store = _MemoryAuditStore()
                        trail = dbops.AuditTrail(
                            store, "editor_run", "ui",
                            connection={"host": "db.example.test", "port": 3306, "user": "dba"},
                            password="conn-secret-unused",
                        )
                        trail.attempt(["SELECT 1"])
                        trail.complete("error", outcome="error", error=message, message=message)
                        stored = store.row.get("message") or ""
                        for secret in G4_1_SECRETS:
                            self.assertNotIn(secret, stored)

    def test_lifecycle_job_process_tool_hides_localized_echoes(self):
        border = "-" * 14
        stmt = "SET PASSWORD FOR 'app'@'%' = PASSWORD('+Zq7Wm,Kx4Pv=')"
        tail = "PASSWORD('+Zq7Wm,Kx4Pv=')"
        passwords = ("conn-pw",)
        with tempfile.TemporaryDirectory() as home:
            idx = 0
            for lang, fmt in LOCALIZED_ER_PARSE_ERROR:
                for p_name, prefix in G4_1_PREFIXES:
                    err_line = prefix + (fmt % tail) + "\n"
                    scenarios = (
                        ("mysql_error_only", err_line, False),
                        ("mariadb_echo_block", border + "\n" + stmt + "\n" + border + "\n\n" + err_line, True),
                    )
                    for mode, stderr_text, echo_stderr in scenarios:
                        idx += 1
                        script = _write_fake_client(home, "mysql-fake-%d" % idx, stderr_text)
                        with self.subTest(lang=lang, prefix=p_name, mode=mode):
                            job = lifecycle.LifecycleJob(
                                "restore", lambda j: None,
                                {"host": "db.example.test", "port": 3306, "user": "dba", "password": "conn-pw"},
                            )
                            store = _MemoryAuditStore()
                            trail = dbops.AuditTrail(
                                store, "restore", "ui",
                                connection={"host": "db.example.test", "port": 3306, "user": "dba"},
                                password="conn-pw",
                            )
                            commands = ["mysql --defaults-file=<private> < /backups/app.sql"]
                            trail.attempt(lifecycle._safe(commands, passwords))
                            error_text = ""
                            with self.assertRaises(lifecycle.LifecycleError) as ctx:
                                job.process_tool([script], lifecycle._clean_env(home), echo_stderr=echo_stderr)
                            error_text = lifecycle._safe(job._failure_message(ctx.exception), passwords)
                            trail.fail(lifecycle.LifecycleError(lifecycle._safe(str(ctx.exception), passwords)))
                            if hasattr(job, "_flush_echo"):
                                job._flush_echo()
                            events_text = "\n".join(e["text"] for e in job.snapshot()["events"])
                            audit_msg = store.row.get("message") or ""
                            for secret in G4_1_SECRETS:
                                self.assertNotIn(secret, events_text, "job log leaked")
                                self.assertNotIn(secret, error_text, "job error leaked")
                                self.assertNotIn(secret, audit_msg, "audit message leaked")

    def test_valid_query_heads_keep_operator_and_comment_literals_intact(self):
        kept = (
            "SELECT 'identified by'||x, 'keep1'; SELECT 'keep2'",
            "WITH cte AS (SELECT 'identified by'||x, 'keep1') SELECT * FROM cte",
            "VALUES ROW('identified by'||x, 'keep1')",
            "TABLE t; SELECT 'identified by'||x, 'keep1'",
            "DO 'identified by'||x, 'keep1'",
            "RETURN 'identified by'||x, 'keep1'",
            "/* lead */ SELECT 'identified by'||x, 'keep1'",
            "-- lead\nSELECT 'identified by'||x, 'keep1'",
            "# lead\nSELECT 'identified by'||x, 'keep1'",
            "SELECT 1; /* note */ SELECT 'PASSWORD('||x, 'keep1'",
            "SELECT 'my password /* temp */', 'keep1' AS a; SELECT 'keep2'",
            "SELECT 'a--b'; SELECT 'identified by'||x, 'keep1'",
        )
        for sql in kept:
            with self.subTest(sql=sql):
                self.assertEqual(dbops.redact(sql), sql)

    def test_review_tokens_still_bind_raw_unredacted_statements(self):
        raw_sql = "SET PASSWORD FOR 'app'@'%' = PASSWORD('+Zq7Wm,Kx4Pv=')"
        redacted_sql = dbops.redact(raw_sql)
        self.assertNotIn("Zq7Wm", redacted_sql)
        self.assertNotIn("Kx4Pv", redacted_sql)
        tokens = review_tokens.ReviewTokens()
        token = tokens.issue("accounts_apply", "db.example.test:3306", {"statements": [raw_sql]})
        with self.assertRaises(ValueError):
            tokens.check(token, "accounts_apply", "db.example.test:3306", {"statements": [redacted_sql]})
        tokens.check(token, "accounts_apply", "db.example.test:3306", {"statements": [raw_sql]}, consume=True)


class TestGate4BackslashRunLinearity(unittest.TestCase):
    def _best_cpu_time(self, fn, text, min_sample=0.05):
        """Best per-call CPU time over two samples, each lasting at least *min_sample* s."""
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

    def _assert_linear_cpu(self, label, make, small):
        # Grow the small input until one sample costs at least 50 ms of CPU, so
        # timer and cache noise cannot dominate the ratio. Linear growth is
        # about 4x per 4x size and quadratic about 16x; 8x separates them.
        t_small = self._best_cpu_time(dbops.redact, make(small))
        while t_small < 0.05 and small < 400000:
            small *= 2
            t_small = self._best_cpu_time(dbops.redact, make(small))
        t_large = self._best_cpu_time(dbops.redact, make(small * 4))
        ratio = t_large / max(t_small, 1e-9)
        self.assertLess(
            t_large, 8.0 * t_small,
            "%s non-linear growth: n=%d took %.5fs, 4n=%d took %.5fs (%.2fx)"
            % (label, small, t_small, small * 4, t_large, ratio),
        )

    def test_backslash_run_end_memoizes_every_walked_position(self):
        text = "EXECUTE s USING (" + "\\" * 200 + "'x'"
        gaps = dbops._ClauseGaps(text)
        start = text.index("\\")
        end = start + 200
        self.assertEqual(gaps.backslash_run_end(start), end)
        for pos in range(start, end):
            self.assertEqual(gaps.bs_ends.get(pos), end, "missing memo for offset %d" % pos)
        for pos in range(start, end):
            self.assertEqual(gaps.backslash_run_end(pos), end)

    def test_backslash_run_end_stepping_every_position_stays_linear(self):
        def walk_every_pos(text):
            gaps = dbops._ClauseGaps(text)
            for pos in range(len(text)):
                gaps.backslash_run_end(pos)

        small = 2000
        t_small = self._best_cpu_time(walk_every_pos, "\\" * small)
        while t_small < 0.05 and small < 400000:
            small *= 2
            t_small = self._best_cpu_time(walk_every_pos, "\\" * small)
        t_large = self._best_cpu_time(walk_every_pos, "\\" * (small * 4))
        ratio = t_large / max(t_small, 1e-9)
        self.assertLess(
            t_large, 8.0 * t_small,
            "backslash_run_end per-position walk non-linear: n=%d took %.5fs, 4n=%d took %.5fs (%.2fx)"
            % (small, t_small, small * 4, t_large, ratio),
        )

    def test_four_heads_and_fuzz_shape_stay_linear_on_cpu_time(self):
        shapes = (
            ("EXECUTE s USING (", lambda n: "EXECUTE s USING (" + "\\" * n, 1500),
            ("OPEN c USING (", lambda n: "OPEN c USING (" + "\\" * n, 1500),
            ("EXECUTE s USING f(", lambda n: "EXECUTE s USING f(" + "\\" * n, 1500),
            ("SELECT 'IDENTIFIED BY'||(", lambda n: "SELECT 'IDENTIFIED BY'||(" + "\\" * n, 1500),
            ("EXECUTE IMMEDIATE (", lambda n: "EXECUTE IMMEDIATE (" + "\\" * n, 1500),
            ("OPEN c FOR (", lambda n: "OPEN c FOR (" + "\\" * n, 1500),
            ("fuzz nested parens + backslashes",
             lambda n: "EXECUTE s USING " * n + "(" * n + "\\\\" * n, 800),
        )
        for label, make, small in shapes:
            with self.subTest(shape=label):
                self._assert_linear_cpu(label, make, small)

    def test_secrets_after_backslash_runs_in_execute_parens_stay_hidden(self):
        cases = (
            "EXECUTE s USING (" + "\\" * 64 + "'Zq7WmKx4Pv')",
            "EXECUTE s USING (" + "\\" * 64 + "n'Zq7WmKx4Pv')",
            "EXECUTE s USING (" + "\\" * 64 + "r'Zq7WmKx4Pv')",
            "EXECUTE s USING (" + "\\" * 64 + "t'Zq7WmKx4Pv')",
            "EXECUTE s USING (" + "\\" * 64 + "_utf8mb4'Zq7WmKx4Pv')",
            "EXECUTE s USING (" + "\\" * 64 + "N'Zq7WmKx4Pv')",
            "EXECUTE s USING (" + "\\" * 64 + "nx'5a713757')",
            "OPEN c USING (" + "\\" * 64 + "'Zq7WmKx4Pv')",
            "EXECUTE s USING f(" + "\\" * 64 + "'Zq7WmKx4Pv')",
            "SELECT 'IDENTIFIED BY'||(" + "\\" * 64 + "'Zq7WmKx4Pv')",
        )
        for sql in cases:
            with self.subTest(sql=sql[:40] + "..." + sql[-20:]):
                out = dbops.redact(sql)
                self.assertNotIn("Zq7Wm", out)
                self.assertNotIn("5a713757", out)

    def test_query_head_non_backtracking_linearity(self):
        self._assert_linear_cpu(
            "leading spaces before non-query head",
            lambda n: " " * n + "X 'IDENTIFIED BY'+pw,' y'",
            2000,
        )
        self._assert_linear_cpu(
            "leading block comments before non-query head",
            lambda n: "/* */" * n + "X 'IDENTIFIED BY'+pw,' y'",
            600,
        )
        self._assert_linear_cpu(
            "single-line many semicolons without newline",
            lambda n: "'IDENTIFIED BY'+x; " * n,
            1000,
        )


if __name__ == "__main__":
    unittest.main()
