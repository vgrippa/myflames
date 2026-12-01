"""3.7.0 security gate on the redaction changes (PW5 and the clause pass).

Each LEAK case kept the secret in a stored copy at some point of the 3.7.0
work: the PW5 exemption read the quote after PASSWORD( or a glued value as a
literal's end (finding 1), and the gate's variants of B11-B17 (finding 3).
Every case is checked in redact() and in each stored copy. The timing cases
were quadratic in the clause pass (finding 2); the Readyset cases are the
export variants of B18 (finding 4).
"""
import json
import os
import sys
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from myflames import dbops, readyset  # noqa: E402
from myflames.workspace_store import validate_session_state  # noqa: E402
from test_dbops import TempHome  # noqa: E402

LEAKS = {
    # Finding 1: the quote after PASSWORD( or after a glued keyword opens a value.
    "echo of PASSWORD(...)": ("near 'PASSWORD('S3cr3t')' at line 1", "S3cr3t"),
    "dynamic SET PASSWORD = PASSWORD(...)": ("PREPARE s FROM 'SET PASSWORD = PASSWORD('S3cr3t')'", "S3cr3t"),
    "dynamic USING PASSWORD(...)": ("SET @q = 'ALTER USER app IDENTIFIED VIA mysql_native_password "
                                    "USING PASSWORD('S3cr3t')'", "S3cr3t"),
    "VALIDATE_PASSWORD_STRENGTH after an open quote": ("SELECT 'it; SELECT VALIDATE_PASSWORD_STRENGTH('S3cr3t')",
                                                       "S3cr3t"),
    "glued OPTIONS PASSWORD after a comment quote": ("/*M!100100 it's */ CREATE SERVER s FOREIGN DATA WRAPPER "
                                                     "mysql OPTIONS (PASSWORD'S3cr3t')", "S3cr3t"),
    "echo with a no-break space": ("near 'IDENTIFIED BY 'S3cr3t''", "S3cr3t"),
    "account echo with FOR ... =": ("near 'FOR app@localhost = IDENTIFIED BY'S3cr3t'", "S3cr3t"),
    # Finding 3: variants of the known issues closed in 3.7.0.
    "quoted plugin name, glued value": ("CREATE USER u IDENTIFIED WITH 'caching_sha2_password' BY'S3cr3t'",
                                        "S3cr3t"),
    "glued REPLACE": ("ALTER USER u IDENTIFIED BY 'n' REPLACE'S3cr3t'", "S3cr3t"),
    "REPLACE glued to the new value": ("ALTER USER u IDENTIFIED BY 'n'REPLACE 'S3cr3t'", "S3cr3t"),
    "doubled quotes in dynamic SQL": ("PREPARE s FROM 'ALTER USER u IDENTIFIED BY''S3cr3t'''", "S3cr3t"),
    "doubled quotes after USING": ("PREPARE s FROM 'ALTER USER u IDENTIFIED VIA ed25519 OR ed25519 "
                                   "USING ''S3cr3t'''", "S3cr3t"),
    "doubled quotes in a secret variable call": ("PREPARE s FROM 'SET GLOBAL s3_secret_key = UNHEX(''S3cr3t'')'",
                                                 "S3cr3t"),
    "account literal ending in a space": ("ALTER USER 'app'@'h ' IDENTIFIED BY'S3cr3t'", "S3cr3t"),
    "more than sixteen comments": ("SELECT 'it; ALTER USER u IDENTIFIED BY " +
                                   " ".join("/*%d*/" % n for n in range(1, 18)) + " 'S3#cr3t'", "S3#cr3t"),
    "value inside a skipped comment": ("-- ALTER USER u IDENTIFIED BY /* was IDENTIFIED BY'S3cr3t' */ 'N3wPw'",
                                       "S3cr3t"),
    "national string introducer": ("ALTER USER u IDENTIFIED VIA ed25519 OR ed25519 USING N'S3cr3t'", "S3cr3t"),
    "cut that removed the keyword": ("SELECT 'reset the password /* later */'; ALTER USER u IDENTIFIED BY'S3cr3t'",
                                     "S3cr3t"),
    "doubled quote inside a run after a cut": ("SELECT 'reset the password /* later */'; "
                                               "ALTER USER u IDENTIFIED BY'S3''cr3t'", "cr3t"),
}
KEPT = (
    "SHOW GLOBAL VARIABLES LIKE '%password'; SELECT 1",
    "SELECT 'my password' AS a, 'b' AS c",
    "SELECT 'reset the password'; SELECT 1",
    "SET @q = CONCAT('ALTER USER u IDENTIFIED BY ', QUOTE(@pw)); PREPARE s FROM @q; EXECUTE s",
)


class TestGateLeaksInEveryStoredCopy(TempHome):
    def test_secret_is_absent_from_every_stored_copy(self):
        from myflames import editor_session as ed
        session = types.SimpleNamespace(tab_id='t1', profile_id='p1', name='prod', host='db.example.test',
                                        port=3306, engine='mysql')
        snapshot = {'counts': {'statements': 1, 'run': 1, 'rows': 0, 'affected_rows': 0},
                    'duration_ms': 1.0, 'state': 'done', 'error': None}
        for label, (sql, secret) in LEAKS.items():
            with self.subTest(case=label):
                self.assertNotIn(secret, dbops.redact(sql))
                run = types.SimpleNamespace(sql_text=sql, started_at='2026-11-30T00:00:00+00:00',
                                            kind='run', scope='all')
                self.assertNotIn(secret, ed.history_entry(run, snapshot, session)['sql'])
                self.assertNotIn(secret, ed.saved_query_entry(label, '', sql, '', None)['sql'])
                statements = json.loads(dbops._row('editor_run', [sql], 'ui', 'pending')['statements'])
                self.assertNotIn(secret, statements[0])
                state = validate_session_state({'lab': {'tabs': [{'sql': sql}]}})
                self.assertNotIn(secret, state['lab']['tabs'][0]['sql'])
                trail = dbops.AuditTrail(self.store, 'editor_run', 'ui',
                                         {'host': 'db.example.test', 'port': 3306, 'user': 'admin'})
                audit_id = trail.attempt([sql])
                trail.complete('error', outcome='error', error=1064,
                               message="ERROR 1064 (42000) at line 1: You have an error in your SQL syntax; "
                                       "check the manual ... near '%s' at line 1" % sql[-60:])
                record = next(row for row in self.store.audit_records() if row['id'] == audit_id)
                self.assertNotIn(secret, json.dumps(record))

    def test_text_around_a_literal_ending_in_a_credential_word_is_kept(self):
        for sql in KEPT:
            with self.subTest(sql=sql[:50]):
                self.assertEqual(dbops.redact(sql), sql)

    def test_a_localized_server_message_keeps_its_tail(self):
        message = "ERROR 1231 (42000): 变量'wsrep_sst_auth'无法设置为'locale-private'的值"
        out = dbops.redact(message)
        self.assertNotIn("locale-private", out)
        self.assertTrue(out.endswith("'[redacted]'的值"), out)


class TestGateTiming(unittest.TestCase):
    def test_shared_gaps_are_scanned_once(self):
        # Many keywords whose comment jumps land on one long white-space run
        # or comment chain: quadratic before the gate round.
        cases = (
            "USING/*" * 28000 + "*/" + " " * 200000 + "'x'",
            "PASSWORD=--" * 18000 + "\n" + " " * 200000,
            "wsrep_sst_auth=/*" * 23000 + "*/'x'",
            "USING/*" * 30000 + "*/" + "/**/" * 30000 + "'x'",
            # Keywords sharing one value start over a long run of quotes: the
            # value's end is found once (re-review finding A).
            "USING/*" * 4600 + "*/" + "'" * 32000,
            "USING /* " * 3600 + "*/" + "''" * 16000,
            "PASSWORD FOR u=/*" * 1900 + "*/" + "\\'" * 16000,
        )
        for text in cases:
            started = time.monotonic()
            dbops.redact(text)
            self.assertLess(time.monotonic() - started, 2.0, text[:20])


class TestReadysetExportGate(unittest.TestCase):
    PASSWORD = "S3cr3tPw"

    def test_password_moved_into_code_hides_the_definition(self):
        for sql, password in (
                ("SELECT * FROM t WHERE b = 'x AND a = 'S3cr3tPw' AND c = 'y", self.PASSWORD),
                ("SELECT * FROM t WHERE `b = 'S3cr3tPw'", self.PASSWORD),
                ("SELECT * FROM t WHERE b = 'x AND a = 'it''s' AND c = 'y", "it's"),
        ):
            with self.subTest(sql=sql):
                output, changed = readyset._redact_export_sql(sql, password)
                self.assertTrue(changed)
                self.assertEqual(output, readyset._EXPORT_AMBIGUOUS_COMMENT)

    def test_a_password_inside_its_literal_is_redacted_in_place(self):
        output, changed = readyset._redact_export_sql("SELECT * FROM t WHERE a = 'S3cr3tPw'", self.PASSWORD)
        self.assertTrue(changed)
        self.assertEqual(output, "SELECT * FROM t WHERE a = '[redacted]'")

    def test_many_copies_of_the_password_stay_fast(self):
        # A stray quote at the end makes the export look up every copy.
        sql = "SELECT " + ", ".join("'%s'" % self.PASSWORD for _ in range(4000)) + " FROM t WHERE x = 'open"
        started = time.monotonic()
        readyset._redact_export_sql(sql, self.PASSWORD)
        self.assertLess(time.monotonic() - started, 0.5)


if __name__ == "__main__":
    unittest.main()
