"""Redaction known issues integrated for 3.7.1 (K1-K5, N1-N2) and every
finding confirmed in the PR #115 review and verification lane (R115a F1-F7,
R115b F1-F5, R115V).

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

from myflames import dbops, review_tokens  # noqa: E402
from myflames.workspace_store import validate_session_state  # noqa: E402
from test_dbops import TempHome  # noqa: E402

LEAKS = {
    # K1: punctuation glued after a value already hidden.
    "punctuation glued, no closing quote": ("ALTER USER u IDENTIFIED BY 'a'!S3cr3t", "S3cr3t"),
    "hash glued, then a statement": ("ALTER USER u IDENTIFIED BY 'n' REPLACE 'o'#S3cr3t; SELECT 1", "S3cr3t"),
    "period glued, closing quote": ("ALTER USER u IDENTIFIED BY 'a'.S3cr3t'", "S3cr3t"),
    "backtick glued with trailing text": ("ALTER USER u IDENTIFIED BY 'a'`S3cr3t", "S3cr3t"),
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
    # N1 / F3: credentials built by concatenating literals (||, adjacent, CONCAT, CONCAT_WS, CHAR).
    "concatenated literal after a comment": ("SELECT 'x /* c */ IDENTIFIED BY'||'S3cr3t'", "S3cr3t"),
    "concatenated literal": ("SELECT 'IDENTIFIED BY '||'S3cr3t'", "S3cr3t"),
    "CONCAT of literals": ("SELECT CONCAT('ALTER USER u IDENTIFIED BY ', 'S3cr3t')", "S3cr3t"),
    "F3 SOURCE_PASSWORD || CHAR(39)": (
        "SET @q = 'CHANGE REPLICATION SOURCE TO SOURCE_PASSWORD='||CHAR(39)|| 'S3cr3t'||CHAR(39)", "S3cr3t"),
    "F3 IDENTIFIED BY || CHAR(39)": (
        "SET @q = 'ALTER USER u IDENTIFIED BY'||CHAR(39)|| 'S3cr3t'||CHAR(39)", "S3cr3t"),
    "F3 CONCAT with || CHAR(32)": (
        "SELECT CONCAT('ALTER USER u IDENTIFIED BY'||CHAR(32), 'S3cr3t')", "S3cr3t"),
    "F3 spaced || literal": ("SELECT 'ALTER USER u IDENTIFIED BY' || 'S3cr3t'", "S3cr3t"),
    "F3 adjacent literals": ("SELECT 'ALTER USER u IDENTIFIED BY' 'S3cr3t'", "S3cr3t"),
    "F3 EXECUTE IMMEDIATE || doubled quotes": (
        "EXECUTE IMMEDIATE 'CREATE USER u IDENTIFIED BY'||' ''S3cr3tPw'''", "S3cr3tPw"),
    "F3 chained || literals": ("SET @q = 'ALTER USER u IDENTIFIED BY'||' '||'S3cr3tPw'", "S3cr3tPw"),
    "F3 CONCAT with doubled quotes": ("CONCAT('ALTER USER u IDENTIFIED BY', ' ''S3cr3tPw''')", "S3cr3tPw"),
    # F2: MariaDB IDENTIFIED VIA ... AS, OR ... AS, doubled-quote plugin names.
    "F2 IDENTIFIED VIA AS": ("CREATE USER u IDENTIFIED VIA mysql_native_password AS 'S3cr3tHash'", "S3cr3tHash"),
    "F2 GRANT IDENTIFIED VIA OR AS": (
        "GRANT SELECT ON db.* TO u@'%' IDENTIFIED VIA unix_socket OR ed25519 AS 'S3cr3tHash'", "S3cr3tHash"),
    "F2 doubled-quote plugin BY": ("CREATE USER u IDENTIFIED WITH 'p''q' BY 'S3cr3t'", "S3cr3t"),
    # N2 / F5: unquoted values where a credential literal belongs.
    "unquoted IDENTIFIED BY": ("ALTER USER u IDENTIFIED BY S3cr3tWord", "S3cr3tWord"),
    "unquoted IDENTIFIED WITH ... AS": ("CREATE USER u IDENTIFIED WITH mysql_native_password AS S3cr3tWord",
                                        "S3cr3tWord"),
    "unquoted IDENTIFIED VIA OR AS": (
        "CREATE USER u IDENTIFIED VIA p1 AS S3cr3t1 OR p2 AS S3cr3t2", "S3cr3t2"),
    "unquoted SOURCE_PASSWORD": ("CHANGE REPLICATION SOURCE TO SOURCE_PASSWORD = S3cr3tWord", "S3cr3tWord"),
    "unquoted MASTER_PASSWORD": ("CHANGE MASTER TO MASTER_PASSWORD=S3cr3tWord, MASTER_PORT=3306", "S3cr3tWord"),
    "unquoted SET PASSWORD": ("SET PASSWORD = S3cr3tWord", "S3cr3tWord"),
    "unquoted SET PASSWORD FOR": ("SELECT 1; SET PASSWORD FOR app@'%' = S3cr3tWord", "S3cr3tWord"),
    "unquoted IDENTIFIED BY in an echo": ("near 'IDENTIFIED BY S3cr3tWord' at line 1", "S3cr3tWord"),
    "unquoted SET PASSWORD after a comment": ("-- rotate\nSET PASSWORD = S3cr3tWord", "S3cr3tWord"),
    "unquoted SET PASSWORD FOR a dotted host": ("SET PASSWORD FOR app@db.example.com = S3cr3tWord", "S3cr3tWord"),
    "unquoted secret variable after an apostrophe": ("SELECT 'it's'; SET GLOBAL s3_secret_key = S3cr3tWord",
                                                     "S3cr3tWord"),
    "F5 SET PASSWORD FOR doubled-quote account": (
        "SET PASSWORD FOR 'a=b''c'@'%' = S3cr3tWord; SELECT 1", "S3cr3tWord"),
    "F5 SET PASSWORD FOR :=": ("SET PASSWORD FOR u := S3cr3tWord", "S3cr3tWord"),
    "F5 SET PASSWORD FOR CURRENT_USER()": ("SET PASSWORD FOR CURRENT_USER() = S3cr3tWord", "S3cr3tWord"),
    "F5 SET PASSWORD after custom DELIMITER": (
        "DELIMITER //\nSELECT 1//\nSET PASSWORD = S3cr3tWord//", "S3cr3tWord"),
    "F5 backticked secret variable after apostrophe": (
        "SELECT 'it's'; SET GLOBAL `s3_secret_key` = S3cr3tWord", "S3cr3tWord"),
    "F5 SET PASSWORD after \\G": ("SELECT 1\\G\nSET PASSWORD = S3cr3tPw", "S3cr3tPw"),
    "F5 BEGIN NOT ATOMIC SET PASSWORD": ("BEGIN NOT ATOMIC SET PASSWORD = S3cr3tPw; END", "S3cr3tPw"),
    "F5 comment with semicolon before SET PASSWORD": ("/* a; b */ SET PASSWORD = S3cr3tPw", "S3cr3tPw"),
    "F5 SET STATEMENT FOR SET PASSWORD": ("SET STATEMENT x=1 FOR SET PASSWORD = S3cr3tPw", "S3cr3tPw"),
    # F6: closed K1/K2/N2 exemption bypasses.
    "F6 SOURCE_PORT=1231 not ERROR 1231": (
        "CHANGE REPLICATION SOURCE TO SOURCE_PORT=1231, SOURCE_PASSWORD='a'éS3cr3t", "S3cr3t"),
    "F6 ERROR 1231 inside comment not an error line": (
        "/* ERROR 1231 */ ALTER USER u IDENTIFIED BY 'a'éS3cr3t", "S3cr3t"),
    "F6 DELIMITER reset to semicolon": (
        "DELIMITER //\nSELECT 1//\nDELIMITER ;\nALTER USER u IDENTIFIED BY 'a'//S3cr3t;", "S3cr3t"),
    "F6 DELIMITER inside comment ignored": (
        "/* DELIMITER // */\nALTER USER u IDENTIFIED BY 'a'//S3cr3t;", "S3cr3t"),
    "F6 glued \\G followed by text": ("ALTER USER u IDENTIFIED BY 'a'\\GS3cr3t", "S3cr3t"),
    "F6 localized echo PASSWORD block comment": (
        "Fehler in der SQL-Syntax bei 'PASSWORD /* c */ 'S3cr3t'' in Zeile 1", "S3cr3t"),
    "F6 localized echo PASSWORD block comment paren": (
        "Fehler bei 'PASSWORD /* c */ 'S3cr3tPw')' in Zeile 1", "S3cr3tPw"),
    "F6 CONCAT_WS PASSWORD block comment": (
        "SELECT CONCAT_WS('', 'PASSWORD /* c */ ', 'S3cr3t')", "S3cr3t"),
    "F6 spaced double backslash quote": ("ALTER USER u IDENTIFIED BY \\\\'S3cr3t\\\\'", "S3cr3t"),
    "F6 bare value with call-like parens": ("ALTER USER u IDENTIFIED BY S3cr3t(1)", "S3cr3t"),
    "F6 bare value starting with backslash": ("ALTER USER u IDENTIFIED BY \\S3cr3tPw", "S3cr3tPw"),
    "F6 backticked IDENTIFIED BY": ("ALTER USER u IDENTIFIED BY `S3cr3tPw`", "S3cr3tPw"),
    "F6 backticked SOURCE_PASSWORD": ("CHANGE REPLICATION SOURCE TO SOURCE_PASSWORD = `S3cr3tPw`", "S3cr3tPw"),
    "F6 OPTIONS bare PASSWORD": (
        "CREATE SERVER s FOREIGN DATA WRAPPER mysql OPTIONS (USER 'u', PASSWORD S3cr3tPw)", "S3cr3tPw"),
    "F6 START REPLICA bare PASSWORD": ("START REPLICA USER='u' PASSWORD=S3cr3tPw", "S3cr3tPw"),
    "F6 START GROUP_REPLICATION bare PASSWORD": (
        "START GROUP_REPLICATION USER='u', PASSWORD=S3cr3tPw", "S3cr3tPw"),
    "F6 glued @ after credential": ("ALTER USER u IDENTIFIED BY 'a'@S3cr3tPw", "S3cr3tPw"),
    "F6 glued comment then text": ("ALTER USER u IDENTIFIED BY 'a'/* */S3cr3tPw", "S3cr3tPw"),
    "F6 glued opposite quote": ("ALTER USER u IDENTIFIED BY 'a'\"S3cr3tPw", "S3cr3tPw"),
    # 3.7.1 security gate: dynamic SQL and server echoes keep the fail-closed reading.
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
    "operator rule, localized echo (de)": ("Fehler in der SQL-Syntax bei 'IDENTIFIED BY'-Zq7Wm,Kx4Pv='' in Zeile 1",
                                           "Kx4Pv"),
    "operator rule, localized echo (ru)": (
        "У вас ошибка в запросе. Изучите документацию по используемой версии MySQL на предмет корректного "
        "синтаксиса около 'PASSWORD('+Zq7Wm,Kx4Pv=')' на строке 1", "Kx4Pv"),
    "operator rule, localized echo (ja)": (
        "SQL構文エラーです。バージョンに対応するマニュアルを参照して正しい構文を確認してください。"
        " : 'SOURCE_PASSWORD='/Zq7Wm,Kx4Pv,', SOURCE_SSL=1' 付近 1 行目", "Kx4Pv"),
    "operator rule, localized echo (ko)": (
        "'SQL 구문에 오류가 있습니다.' 에러 같읍니다. ('IDENTIFIED BY'-Zq7Wm;Kx4Pv ' REQUIRE SSL' 명령어 라인 1)",
        "Kx4Pv"),
    "operator rule, localized echo (es)": (
        "Algo está equivocado en su sintax cerca 'PASSWORD('+Zq7Wm,Kx4Pv=')' en la linea 1", "Kx4Pv"),
    "operator rule, localized echo (pt)": (
        "Você tem um erro de sintaxe no seu SQL próximo a 'SOURCE_PASSWORD='/Zq7Wm,Kx4Pv,', SOURCE_SSL=1' na linha 1",
        "Kx4Pv"),
    "operator rule, localized echo (da)": (
        "Der er en fejl i SQL syntaksen nær 'IDENTIFIED BY'-Zq7Wm;Kx4Pv ' REQUIRE SSL' på linje 1", "Kx4Pv"),
    "operator rule, localized echo (hi)": (
        "आपके SQL सिंटेक्स मैं गलती है; सही सिंटेक्स के लिए अपने MariaDB सर्वर संस्करण के मैन्युअल की सहायता लें "
        "के पास 'PASSWORD('+Zq7Wm,Kx4Pv=')' लाइन 1 में", "Kx4Pv"),
    "operator rule, prose without echo wording": ("x 'IDENTIFIED BY'+Zq7Wm,Kx4Pv' y'", "Kx4Pv"),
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
    run = types.SimpleNamespace(sql_text=sql, started_at='2026-12-08T00:00:00+00:00', kind='run', scope='all')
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

    def test_localized_1231_echo_hides_the_value_and_keeps_tail(self):
        message = "ERROR 1231 (42000): 变量's3_secret_key'无法设置为'S3cr3t'的值"
        out = dbops.redact(message)
        self.assertNotIn("S3cr3t", out)
        self.assertIn("的值", out)
        self.assertTrue(out.endswith("'[redacted]'的值"), out)

    def test_glued_non_ascii_run_without_quote_stops_at_its_line(self):
        out = dbops.redact("ALTER USER u IDENTIFIED BY 'a'éS3cr3t\nSELECT 1")
        self.assertNotIn("S3cr3t", out)
        self.assertTrue(out.endswith("\nSELECT 1"), out)

    def test_clean_followers_after_a_hidden_value_are_kept(self):
        for sql, kept, secret in (
                ("ALTER USER u IDENTIFIED BY 'S3cr3t'/* note */ PASSWORD EXPIRE; SELECT 1",
                 "/* note */ PASSWORD EXPIRE", "S3cr3t"),
                ("ALTER USER u IDENTIFIED BY 'S3cr3t'-- note\nSELECT 1", "-- note\nSELECT 1", "S3cr3t"),
                ("SET PASSWORD = 'S3cr3t'# note\nSELECT 1;", "# note\nSELECT 1;", "S3cr3t"),
                ("DELIMITER //\nALTER USER u IDENTIFIED BY 'S3cr3t'//\nSELECT 'tail'//",
                 "//\nSELECT 'tail'//", "S3cr3t"),
                ("ALTER USER u IDENTIFIED BY 'S3cr3t'\\G", "'\\G", "S3cr3t"),
                ("SET PASSWORD FOR 'a=b'@'%' = 'S3cr3t'; SELECT 1", "'a=b'@'%'", "S3cr3t"),
                ("SET PASSWORD FOR 'a=b''c'@'%' = S3cr3tWord; SELECT 1", "'a=b''c'@'%'", "S3cr3tWord"),
        ):
            with self.subTest(sql=sql):
                out = dbops.redact(sql)
                self.assertIn(kept, out)
                self.assertNotIn(secret, out)

    def test_hidden_marker_glued_to_a_marker_is_stable(self):
        once = dbops.redact("SELECT 'IDENTIFIED BY '||'S3cr3t'")
        self.assertEqual(once, dbops.redact(once))

    def test_review_tokens_bind_raw_unredacted_statements(self):
        raw_sql = "ALTER USER 'app'@'%' IDENTIFIED BY 'S3cr3tWord'"
        redacted_sql = dbops.redact(raw_sql)
        self.assertNotIn("S3cr3tWord", redacted_sql)
        tokens = review_tokens.ReviewTokens()
        token = tokens.issue("accounts_apply", "db.example.test:3306", {"statements": [raw_sql]})
        with self.assertRaises(ValueError):
            tokens.check(token, "accounts_apply", "db.example.test:3306", {"statements": [redacted_sql]})
        tokens.check(token, "accounts_apply", "db.example.test:3306", {"statements": [raw_sql]}, consume=True)


class TestReadysetExportKnown371(unittest.TestCase):
    PASSWORD = "S3cr3tPw"

    def test_stray_quotes_and_backticks_hide_the_definition(self):
        from myflames import readyset
        for sql in (
                # Two stray backticks move a literal or comment into an identifier (K5, R115a-F4).
                "SELECT * FROM t WHERE b = `x AND a = 'S3cr3tPw' AND c = `y",
                "CREATE CACHE FROM SELECT * FROM t WHERE b = `x /* S3cr3tPw */ AND c = `y",
                "CREATE CACHE FROM SELECT * FROM t WHERE b = `x -- S3cr3tPw AND c = `y",
                "CREATE CACHE FROM SELECT * FROM t WHERE b = `x # S3cr3tPw AND c = `y",
                # Two stray apostrophes move a longer literal into code.
                "SELECT * FROM t WHERE a = 'it's' AND b = 'longer S3cr3tPw text' AND c = 'o'k'",
                "SELECT * FROM t WHERE a = \"it\"s\" AND b = \"longer S3cr3tPw text\" AND c = \"o\"k\"",
                # R115a-F4: punctuation, introducer-prefixed stray quotes, and -- comments.
                "SELECT * FROM t WHERE a = 'x' ' AND b = 'longer S3cr3tPw text' AND c = ' 'y'",
                "CREATE CACHE FROM SELECT * FROM t WHERE a = 'x' ' AND b = 'my-S3cr3tPw-key' AND c = ' 'y'",
                "CREATE CACHE FROM SELECT * FROM t WHERE a = 'n'a' AND b = 'pw: S3cr3tPw!' AND c = 'b'c'",
                "CREATE CACHE FROM SELECT * FROM t WHERE a = 'x' ' AND b = 'longer S3cr3tPw -- note' AND c = ' 'y'",
                "CREATE CACHE FROM SELECT * FROM t WHERE a = 'x', ' AND b = 'my-S3cr3tPw-key' AND c = ', 'y'",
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

    def test_ordinary_definitions_with_password_identifier_are_unchanged(self):
        from myflames import readyset
        for sql, pw in (
                # Include password as an identifier so K5 helpers actually run (R115a-F7 / R115b-F5).
                ("SELECT `order details`.id FROM `order details` WHERE note = 'it''s' AND col = S3cr3tPw",
                 self.PASSWORD),
                ("SELECT * FROM t WHERE h = x'41' AND b = b'01' AND n = N'abc' AND u = _utf8mb4'x' AND col = S3cr3tPw",
                 self.PASSWORD),
                ("SELECT `S3cr3tPw` FROM t", self.PASSWORD),
                # R115a-F7: opposite-quoted apostrophe inside a closed string must not false-positive.
                ('CREATE CACHE FROM SELECT id FROM users WHERE note = "it\'s fine"', "users"),
        ):
            with self.subTest(sql=sql):
                output, changed = readyset._redact_export_sql(sql, pw)
                self.assertEqual(output, sql)
                self.assertFalse(changed)


class TestKnownIssueTiming(unittest.TestCase):
    def _best_time(self, fn, text, min_sample=0.05):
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

    def _assert_linear(self, make, small=1500, fn=None):
        """Assert ratio-bound linearity on CPU time: the small input grows until one
        call costs at least 50 ms, and 4n stays within 8x of n (linear is about
        4x, quadratic about 16x)."""
        run = dbops.redact if fn is None else fn
        t_small = self._best_time(run, make(small))
        while t_small < 0.05 and small < 400000:
            small *= 2
            t_small = self._best_time(run, make(small))
        t_large = self._best_time(run, make(small * 4))
        self.assertLess(
            t_large, 8.0 * t_small,
            "non-linear growth: n=%d took %.5fs, 4n=%d took %.5fs (%.2fx)"
            % (small, t_small, small * 4, t_large, t_large / max(t_small, 1e-9)),
        )

    def test_f1_glued_and_spaced_backslash_quotes_stay_linear(self):
        # R115a-F1 / R115b-F1 (regression in PR #115) and R115a-F6 spaced \\'.
        self._assert_linear(lambda n: "IDENTIFIED BY\\'x " * n, small=1500)
        self._assert_linear(lambda n: "IDENTIFIED BY\\'" * n, small=1500)
        self._assert_linear(lambda n: "USING\\'x " * n, small=1500)
        self._assert_linear(lambda n: "USING " + "REPLACE\\'x " * n, small=1500)
        self._assert_linear(lambda n: "IDENTIFIED BY \\\\'x " * n, small=1500)
        self._assert_linear(lambda n: "USING/*" * n + "*/" + "\\" * (n * 4) + "'x'", small=1000)

    def test_gate_and_concat_shapes_stay_linear(self):
        self._assert_linear(lambda n: "IDENTIFIED BY -- " * n + "\n" + "x" * (n * 4), small=1200)
        self._assert_linear(lambda n: "IDENTIFIED BY /* */ " * n + "x" * (n * 4), small=1200)
        self._assert_linear(lambda n: "USING -- " * n + "\n'|" + "x" * (n * 4), small=1200)
        self._assert_linear(lambda n: "SOURCE_PASSWORD=" * n, small=1500)
        self._assert_linear(lambda n: "s3_secret_key=" * n, small=1500)
        self._assert_linear(lambda n: "IDENTIFIED/**/BY/**/" * n, small=1500)
        self._assert_linear(lambda n: "".join("DELIMITER d%d\n" % i for i in range(n // 4)) +
                            "ALTER USER u IDENTIFIED BY 'x'!y; " * n, small=800)
        self._assert_linear(lambda n: "SELECT 'IDENTIFIED BY'" + " || 'x'" * n, small=1500)
        self._assert_linear(lambda n: "CONCAT('IDENTIFIED BY'" + ", 'x'" * n + ")", small=1500)
        self._assert_linear(lambda n: "SET PASSWORD FOR 'a=b''c'@'%' = x; " * n, small=800)
        self._assert_linear(lambda n: "CREATE SERVER s OPTIONS (USER 'u', PASSWORD x); " * n, small=600)
        self._assert_linear(lambda n: "START REPLICA USER='u' PASSWORD=x; " * n, small=600)

    def test_many_glued_and_bare_values_and_readyset_stay_linear(self):
        from myflames import readyset
        chunk = "ALTER USER u IDENTIFIED BY 'a'!x; SET PASSWORD = y; SELECT 'identified by'||z, 'k';\n"
        self._assert_linear(lambda n: chunk * n, small=400)
        out = dbops.redact(chunk * 10)
        self.assertNotIn("'a'!x", out)
        self._assert_linear(
            lambda n: "SELECT * FROM t WHERE a = 'it's' AND " + "b = 'S3cr3tPw' AND " * n + "c = 'o'k'",
            small=800,
            fn=lambda s: readyset._redact_export_sql(s, "S3cr3tPw"),
        )
        self._assert_linear(
            lambda n: "SELECT * FROM t WHERE " + "a = 'x' AND b = S3cr3tPw AND " * n + "c = 'y'",
            small=800,
            fn=lambda s: readyset._redact_export_sql(s, "S3cr3tPw"),
        )


if __name__ == "__main__":
    unittest.main()
