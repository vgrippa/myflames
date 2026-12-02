"""Redaction known issues listed in 3.7.0, closed in 3.7.1 (K1-K4), plus two
pre-existing shapes found while closing them: a credential built by literal
concatenation and an unquoted value where a credential literal belongs.

LEAKS must never keep the secret in redact() or in any stored copy (history,
saved queries, the audit row, the saved workspace session). KEPT text holds no
secret and must come back unchanged from every copy.
"""
import json
import os
import sys
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from myflames import dbops  # noqa: E402
from myflames.workspace_store import validate_session_state  # noqa: E402
from test_dbops import TempHome  # noqa: E402

LEAKS = {
    # K1: punctuation glued after a value already hidden.
    "punctuation glued, no closing quote": ("ALTER USER u IDENTIFIED BY 'a'!S3cr3t", "S3cr3t"),
    "hash glued, then a statement": ("ALTER USER u IDENTIFIED BY 'n' REPLACE 'o'#S3cr3t; SELECT 1", "S3cr3t"),
    "period glued, closing quote": ("ALTER USER u IDENTIFIED BY 'a'.S3cr3t'", "S3cr3t"),
    # K1: other letters glued with no closing quote.
    "non-English letter glued": ("ALTER USER u IDENTIFIED BY 'a'éS3cr3t", "S3cr3t"),
    "non-English letter glued, space in value": ("ALTER USER u IDENTIFIED BY 'a'éS3 cr3t\nSELECT 1", "cr3t"),
    # K1: a backslash-escaped quote outside any string.
    "escaped quote glued to BY": ("ALTER USER u IDENTIFIED BY\\'S3cr3t\\'", "S3cr3t"),
    "escaped quote after BY": ("ALTER USER u IDENTIFIED BY \\'S3cr3t\\'", "S3cr3t"),
    # K4: cut ERROR 1231 echoes and DELIMITER scripts (regression guards).
    "1231 echo cut": ("ERROR 1231 (42000): Variable 's3_secret_key' can't be set to the value of 'S3cr3t", "S3cr3t"),
    "1231 echo cut, embedded quote": ("ERROR 1231 (42000): Variable 's3_secret_key' can't be set to the "
                                      "value of 'S3'cr3tX\nSELECT 'a'", "cr3tX"),
    "1231 echo cut, line number": ("ERROR 1231 (42000) at line 3: Variable 'file_key_management_filekey' "
                                   "can't be set to the value of 'S3cr3t", "S3cr3t"),
    "1231 echo cut, next diagnostic": ("ERROR 1231 (42000): Variable 's3_secret_key' can't be set to the value of "
                                       "'S3cr3t\nERROR 1064 (42000): You have an error near 'x'", "S3cr3t"),
    "DELIMITER, comma on its own line": ("DELIMITER //\nSET @a = 1\n, s3_secret_key = 'S3cr3t'//\nDELIMITER ;",
                                         "S3cr3t"),
    "DELIMITER, comma after a literal": ("DELIMITER //\nSET GLOBAL sql_mode = ''\n  , GLOBAL s3_secret_key = "
                                         "'S3cr3t'//\nSELECT 1//", "S3cr3t"),
    "DELIMITER, doubled quote before": ("DELIMITER //\nSET @x = 'it''s', @@s3_secret_key = 'S3cr3t'//", "S3cr3t"),
    "DELIMITER, glued comma": ("DELIMITER //\nSET @x = 1,s3_secret_key='S3cr3t'//", "S3cr3t"),
    "DELIMITER, PERSIST after comma": ("DELIMITER //\nSET @x = 1, PERSIST s3_secret_key = 'S3cr3t'//", "S3cr3t"),
    # Server echoes of a value glued to its keyword stay hidden next to the K3 rule.
    "echo, operator-led value glued to BY": ("near 'IDENTIFIED BY'|S3cr3t'' at line 1", "S3cr3t"),
    "echo, operator-led value after PASSWORD(": ("near 'PASSWORD('|S3cr3t')' at line 1", "S3cr3t"),
    "echo, operator-led value after a space": ("near 'IDENTIFIED BY '|S3cr3t'' at line 1", "S3cr3t"),
    # Found in 3.7.1: a credential built by concatenating literals.
    "concatenated literal after a comment": ("SELECT 'x /* c */ IDENTIFIED BY'||'S3cr3t'", "S3cr3t"),
    "concatenated literal": ("SELECT 'IDENTIFIED BY '||'S3cr3t'", "S3cr3t"),
    "CONCAT of literals": ("SELECT CONCAT('ALTER USER u IDENTIFIED BY ', 'S3cr3t')", "S3cr3t"),
    # Found in 3.7.1: an unquoted value where a credential literal belongs.
    "unquoted IDENTIFIED BY": ("ALTER USER u IDENTIFIED BY S3cr3tWord", "S3cr3tWord"),
    "unquoted IDENTIFIED WITH ... AS": ("CREATE USER u IDENTIFIED WITH mysql_native_password AS S3cr3tWord",
                                        "S3cr3tWord"),
    "unquoted SOURCE_PASSWORD": ("CHANGE REPLICATION SOURCE TO SOURCE_PASSWORD = S3cr3tWord", "S3cr3tWord"),
    "unquoted MASTER_PASSWORD": ("CHANGE MASTER TO MASTER_PASSWORD=S3cr3tWord, MASTER_PORT=3306", "S3cr3tWord"),
    "unquoted SET PASSWORD": ("SET PASSWORD = S3cr3tWord", "S3cr3tWord"),
    "unquoted SET PASSWORD FOR": ("SELECT 1; SET PASSWORD FOR app@'%' = S3cr3tWord", "S3cr3tWord"),
    "unquoted IDENTIFIED BY in an echo": ("near 'IDENTIFIED BY S3cr3tWord' at line 1", "S3cr3tWord"),
    "unquoted SET PASSWORD after a comment": ("-- rotate\nSET PASSWORD = S3cr3tWord", "S3cr3tWord"),
    "unquoted SET PASSWORD FOR a dotted host": ("SET PASSWORD FOR app@db.example.com = S3cr3tWord", "S3cr3tWord"),
    "unquoted secret variable after an apostrophe": ("SELECT 'it's'; SET GLOBAL s3_secret_key = S3cr3tWord",
                                                     "S3cr3tWord"),
    # 3.7.1 security gate (F1, F2, F4): dynamic SQL and server echoes keep the fail-closed reading.
    "operator rule, QUOTE of IFNULL": ("SET @q = 'ALTER USER app IDENTIFIED BY '||QUOTE(IFNULL(@pw, 'Zq7WmKx4Pv'))",
                                       "Zq7WmKx4Pv"),
    "operator rule, MASTER_PASSWORD=": ("SET @q = 'CHANGE MASTER TO MASTER_PASSWORD='||QUOTE(COALESCE(v, "
                                        "'Zq7WmKx4Pv'))", "Zq7WmKx4Pv"),
    "operator rule, secret variable": ("SET @q = 'SET GLOBAL s3_secret_key = '||QUOTE(COALESCE(v, 'Zq7WmKx4Pv'))",
                                       "Zq7WmKx4Pv"),
    "comment rule, CONCAT with QUOTE": ("SET @q = CONCAT('ALTER USER u IDENTIFIED BY /* new */ ', "
                                        "QUOTE('Zq7WmKx4Pv'))", "Zq7WmKx4Pv"),
    "comment rule, IDENTIFIED WITH AS": ("SELECT CONCAT('CREATE USER x IDENTIFIED WITH p AS /* h */ ', " +
                                         "'" * 3 + "Zq7WmKx4Pv" + "'" * 3 + ")", "Zq7WmKx4Pv"),
    "comment rule, OPTIONS PASSWORD": ("SET @q = CONCAT('CREATE SERVER s OPTIONS (PASSWORD /* c */ ', "
                                       "QUOTE('Zq7WmKx4Pv'), ')')", "Zq7WmKx4Pv"),
    "spaced echo, operator-led value": ("ERROR 1064 (42000): near 'IDENTIFIED BY '-Zq7Wm,Kx4Pv='' at line 1",
                                        "Kx4Pv"),
    "spaced echo, comment then value": ("near 'IDENTIFIED BY /* c */ ',Zq7WmKx4Pv'' at line 1", "Zq7WmKx4Pv"),
    "comment rule, dynamic SQL in pieces": ("SELECT CONCAT('CREATE SERVER s OPTIONS (USER ', QUOTE(u), "
                                            "', PASSWORD /* c */ ', QUOTE('Zq7WmKx4Pv'), ')')", "Zq7WmKx4Pv"),
    "operator rule, localized echo": ("Fehler in der SQL-Syntax bei 'IDENTIFIED BY'-Zq7Wm,Kx4Pv='' in Zeile 1",
                                      "Kx4Pv"),
    "1231 echo, text after the last quote": ("ERROR 1231 (42000): Variable 's3_secret_key' can't be set to the "
                                             "value of 'Zq7Wm' Kx4Pv", "Kx4Pv"),
}

KEPT = (
    # K2: a literal ending in a password keyword and a block comment.
    "SELECT 'my password /* temp */', 'keep1' AS a; SELECT 'keep2'",
    "SELECT 'reset password /* c */' AS a, 'keep1'",
    "SELECT 'reset password -- later', 'keep1'; SELECT 2",
    # K3: a literal ending in a credential keyword, then an operator.
    "SELECT 'identified by'||x, 'keep1'; SELECT 'keep2'",
    "SELECT 'using'.x, 'keep1'; SELECT 'keep2'",
    "SELECT 'using'||x, 'keep1'",
    "SELECT 'password='+1, 'keep1'; SELECT 'keep2'",
    "SELECT 'PASSWORD('||x, 'keep1'; SELECT 'keep2'",
    "SELECT 'replace'!x, 'keep1'; SELECT 'keep2'",
    "SELECT 'identified by'||x; SELECT 'keep2'",
    # Unchanged shapes next to the new rules.
    "SELECT 'my password', 'keep1'",
    "UPDATE users SET password = new_hash WHERE id = 1",
    "UPDATE users\nSET password = other_col",
    "SELECT * FROM users WHERE password = SHA2(@p, 256)",
    "ALTER USER u IDENTIFIED BY RANDOM PASSWORD",
    "SET GLOBAL validate_password.length = 8",
    "ALTER USER u PASSWORD EXPIRE INTERVAL 90 DAY",
    "SET @q = CONCAT('ALTER USER u IDENTIFIED BY ', QUOTE(@pw)); PREPARE s FROM @q; EXECUTE s",
)


def _stored_copies(sql):
    from myflames import editor_session as ed
    session = types.SimpleNamespace(tab_id='t1', profile_id='p1', name='prod', host='db.example.test',
                                    port=3306, engine='mysql')
    snapshot = {'counts': {'statements': 1, 'run': 1, 'rows': 0, 'affected_rows': 0},
                'duration_ms': 1.0, 'state': 'done', 'error': None}
    run = types.SimpleNamespace(sql_text=sql, started_at='2026-12-02T00:00:00+00:00', kind='run', scope='all')
    state = validate_session_state({'lab': {'tabs': [{'sql': sql}]}})
    return {
        'redact': dbops.redact(sql),
        'history': ed.history_entry(run, snapshot, session)['sql'],
        'saved': ed.saved_query_entry('q', '', sql, '', None)['sql'],
        'audit': json.loads(dbops._row('editor_run', [sql], 'ui', 'pending')['statements'])[0],
        'session': state['lab']['tabs'][0]['sql'],
    }


class TestKnownIssueLeaks(TempHome):
    def test_secret_is_absent_from_every_stored_copy(self):
        for label, (sql, secret) in LEAKS.items():
            with self.subTest(case=label):
                for copy, text in _stored_copies(sql).items():
                    self.assertNotIn(secret, text, copy)

    def test_text_without_a_secret_is_kept_in_every_copy(self):
        for sql in KEPT:
            with self.subTest(sql=sql):
                for copy, text in _stored_copies(sql).items():
                    self.assertEqual(sql, text, copy)

    def test_localized_1231_echo_hides_the_value(self):
        message = "ERROR 1231 (42000): 变量's3_secret_key'无法设置为'S3cr3t'的值"
        self.assertNotIn("S3cr3t", dbops.redact(message))

    def test_glued_non_ascii_run_without_quote_stops_at_its_line(self):
        out = dbops.redact("ALTER USER u IDENTIFIED BY 'a'éS3cr3t\nSELECT 1")
        self.assertNotIn("S3cr3t", out)
        self.assertTrue(out.endswith("\nSELECT 1"), out)

    def test_clean_followers_after_a_hidden_value_are_kept(self):
        for sql, kept in (
                ("ALTER USER u IDENTIFIED BY 'x'/* note */ PASSWORD EXPIRE; SELECT 1", "/* note */ PASSWORD EXPIRE"),
                ("ALTER USER u IDENTIFIED BY 'x'-- note\nSELECT 1", "-- note\nSELECT 1"),
                ("SET PASSWORD = 'x'# note\nSELECT 1;", "# note\nSELECT 1;"),
                ("DELIMITER //\nALTER USER u IDENTIFIED BY 'x'//\nSELECT 'tail'//", "//\nSELECT 'tail'//"),
                ("ALTER USER u IDENTIFIED BY 'x'\\G", "'\\G"),
                ("SET PASSWORD FOR 'a=b'@'%' = 'x'; SELECT 1", "'a=b'@'%'"),
                ("SET PASSWORD FOR 'a=b''c'@'%' = S3cr3tWord; SELECT 1", "'a=b''c'@'%'"),
        ):
            with self.subTest(sql=sql):
                self.assertIn(kept, dbops.redact(sql))

    def test_hidden_marker_glued_to_a_marker_is_stable(self):
        once = dbops.redact("SELECT 'IDENTIFIED BY '||'S3cr3t'")
        self.assertEqual(once, dbops.redact(once))


class TestReadysetExportKnown371(unittest.TestCase):
    PASSWORD = "S3cr3tPw"

    def test_stray_quotes_and_backticks_hide_the_definition(self):
        from myflames import readyset
        for sql in (
                # Two stray backticks move the password literal into an identifier.
                "SELECT * FROM t WHERE b = `x AND a = 'S3cr3tPw' AND c = `y",
                # Two stray apostrophes move a longer literal into code.
                "SELECT * FROM t WHERE a = 'it's' AND b = 'longer S3cr3tPw text' AND c = 'o'k'",
                "SELECT * FROM t WHERE a = \"it\"s\" AND b = \"longer S3cr3tPw text\" AND c = \"o\"k\"",
                # Security gate F5: stray quotes not between word characters.
                "SELECT * FROM t WHERE a = 'x' ' AND b = 'longer S3cr3tPw text' AND c = ' 'y'",
        ):
            with self.subTest(sql=sql):
                output, changed = readyset._redact_export_sql(sql, self.PASSWORD)
                self.assertTrue(changed)
                self.assertEqual(output, readyset._EXPORT_AMBIGUOUS_COMMENT)

    def test_escaped_quote_and_backslash_after_a_stray_quote_stay_hidden(self):
        from myflames import readyset
        for sql in ("SELECT * FROM t WHERE a = 'it's' AND b = 'x\\'S3cr3tPw\\\\' AND c = 'o'k'",
                    "SELECT * FROM t WHERE a = 'it's AND b = 'x\\\\\\'S3cr3tPw'"):
            with self.subTest(sql=sql):
                output, _ = readyset._redact_export_sql(sql, self.PASSWORD)
                self.assertNotIn(self.PASSWORD, output)

    def test_ordinary_definitions_are_unchanged(self):
        from myflames import readyset
        for sql in ("SELECT `order details`.id FROM `order details` WHERE note = 'it''s'",
                    "SELECT * FROM t WHERE h = x'41' AND b = b'01' AND n = N'abc' AND u = _utf8mb4'x'",
                    "SELECT `S3cr3tPw` FROM t"):
            with self.subTest(sql=sql):
                output, _ = readyset._redact_export_sql(sql, self.PASSWORD)
                self.assertEqual(output, sql)


class TestKnownIssueTiming(unittest.TestCase):
    def _assert_linear(self, make, small=2000):
        timings = []
        for factor in (1, 8):
            text = make(small * factor)
            started = time.perf_counter()
            dbops.redact(text)
            timings.append(time.perf_counter() - started)
        self.assertLess(timings[1], max(16 * timings[0], 2.0))

    def test_gate_shapes_stay_linear(self):
        # Security gate F3: shapes that were quadratic in the first 3.7.1 draft.
        self._assert_linear(lambda n: "IDENTIFIED BY -- " * n + "\n" + "x" * (n * 4))
        self._assert_linear(lambda n: "IDENTIFIED BY /* */ " * n + "x" * (n * 4))
        self._assert_linear(lambda n: "USING -- " * n + "\n'|" + "x" * (n * 4))
        # Re-review R1: keywords packed into one run without white space.
        self._assert_linear(lambda n: "SOURCE_PASSWORD=" * n)
        self._assert_linear(lambda n: "s3_secret_key=" * n)
        self._assert_linear(lambda n: "IDENTIFIED/**/BY/**/" * n)
        self._assert_linear(lambda n: "".join("DELIMITER d%d\n" % i for i in range(n // 4)) +
                            "ALTER USER u IDENTIFIED BY 'x'!y; " * n, small=1000)

    def test_many_glued_and_bare_values_stay_linear(self):
        chunk = "ALTER USER u IDENTIFIED BY 'a'!x; SET PASSWORD = y; SELECT 'identified by'||z, 'k';\n"
        small, large = chunk * 500, chunk * 4000
        started = time.perf_counter()
        dbops.redact(small)
        small_time = time.perf_counter() - started
        started = time.perf_counter()
        out = dbops.redact(large)
        large_time = time.perf_counter() - started
        self.assertNotIn("'a'!x", out)
        # Eight times the text may take at most about sixteen times as long.
        self.assertLess(large_time, max(16 * small_time, 2.0))


if __name__ == "__main__":
    unittest.main()
