"""Redaction known issues carried from 3.5.2/3.6.0 (B11-B15, B17), closed in 3.7.0.

A last, lexer-independent pass hides the quoted value after a credential
keyword whatever surrounds it. Each LEAKS case kept the secret before.
"""
import time
import unittest

from myflames import dbops

SECRET = "S3cr3t"
LEAKS = {
    "B11 value glued to BY": "ALTER USER u IDENTIFIED BY'S3cr3t'",
    "B11 glued double quote": 'ALTER USER u IDENTIFIED BY"S3cr3t"',
    "B11 glued AS": "CREATE USER u IDENTIFIED WITH caching_sha2_password AS'S3cr3t'",
    "B12 VIA ... OR plugin USING": "ALTER USER u IDENTIFIED VIA unix_socket OR ed25519 USING 'S3cr3t'",
    "B13 commented clause with a line comment": "/* ALTER USER u IDENTIFIED BY -- x\n 'S3cr3t' */ SELECT 1",
    "B13 commented clause with a block comment": "-- ALTER USER u IDENTIFIED /* c */ BY 'S3cr3t'\nSELECT 1",
    "B15 unmatched quote, comment, # in value": "SELECT 'it; ALTER USER u IDENTIFIED BY /* c */ 'S3#cr3t'",
    "B15 SOURCE_PASSWORD with -- in value": "SELECT 'x; CHANGE REPLICATION SOURCE TO SOURCE_PASSWORD = /* c */ 'S3cr3t--y'",
    "B15 SET PASSWORD with #": "SELECT 'x; SET PASSWORD = /* c */ 'S3cr3t#y'",
    "B17 cut credential literal": "ALTER USER u IDENTIFIED BY 'S3cr3t",
}
KEPT = (
    "SELECT a FROM t JOIN u USING (id) WHERE b = 'keep me'",
    "SELECT 'identified by' AS k, 'keep me'",
    "DELETE FROM app_settings WHERE k = 'password=' AND tenant_id = 7",
    "INSERT INTO kv (k, v) VALUES ('db_password =', 'keep me')",
    "SELECT CONVERT(x USING utf8mb4), 'keep me'",
)


class TestClauseFallback(unittest.TestCase):
    def test_known_issue_shapes_hide_the_secret(self):
        for name, sql in LEAKS.items():
            with self.subTest(case=name):
                clean = dbops.redact(sql)
                self.assertNotIn(SECRET, clean.replace("#", "").replace("--y", ""))
                self.assertNotIn("cr3t", clean)
                self.assertIn(dbops.REDACTED, clean)

    def test_text_that_only_names_a_keyword_is_kept(self):
        for sql in KEPT:
            with self.subTest(sql=sql):
                self.assertEqual(dbops.redact(sql), sql)

    def test_the_statement_after_a_hidden_value_is_kept(self):
        self.assertEqual(dbops.redact("ALTER USER u IDENTIFIED BY'S3cr3t'; SELECT 'keep me'"),
                         "ALTER USER u IDENTIFIED BY'[redacted]'; SELECT 'keep me'")

    def test_the_pass_stays_linear_on_hostile_text(self):
        # Many keywords, comments and unclosed quotes: comment ends are looked
        # up, never rescanned per keyword.
        for unit in ("IDENTIFIED BY /*" + "x" * 900 + " ", "USING /* " + "IDENTIFIED " * 80,
                     "PASSWORD = -- " + "y" * 900 + "\n", "IDENTIFIED BY '" + "z" * 50):
            text = unit * (400000 // len(unit))
            started = time.monotonic()
            dbops._redact_clause_fallback(text)
            self.assertLess(time.monotonic() - started, 2.0, unit[:20])




class TestLiteralsEndingInACredentialWord(unittest.TestCase):
    """PW5 (3.7.0): a literal that ends in a credential word opens no value,
    so stored copies keep the text after it."""

    def test_text_after_such_a_literal_is_kept(self):
        for sql in ("SHOW GLOBAL VARIABLES LIKE '%password'; SELECT 1",
                    "SELECT 'my password' AS a, 'b' AS c",
                    "INSERT INTO notes VALUES (1, 'reset the password'); SELECT 1;"):
            with self.subTest(sql=sql):
                self.assertEqual(dbops.redact(sql), sql)

    def test_a_real_credential_after_it_is_still_hidden(self):
        self.assertEqual(dbops.redact("SELECT 'my password'; ALTER USER a IDENTIFIED BY 'x'"),
                         "SELECT 'my password'; ALTER USER a IDENTIFIED BY '[redacted]'")

    def test_secret_variable_values_behind_a_function_are_hidden(self):
        clean = dbops.redact("SET s3_secret_key=UNHEX('S3cr3t)")
        self.assertNotIn("S3cr3t", clean)
        # A statement being built in a string is not an assignment.
        built = "SET @q = CONCAT('SET GLOBAL wsrep_sst_auth = ', QUOTE(@pw))"
        self.assertEqual(dbops.redact(built), built)

    def test_a_saved_draft_round_trips_unchanged(self):
        import os
        import tempfile
        from unittest import mock
        from myflames.workspace_store import validate_session_state
        draft = ("SHOW GLOBAL VARIABLES LIKE '%password';\nSELECT 'reset the password' AS note;\n"
                 "SELECT id FROM t;\nSELECT 2;")
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home, "MYFLAMES_SECRET_BACKEND": "vault"}):
            state = validate_session_state({"lab": {"tabs": [{"sql": draft}]}})
        self.assertEqual(state["lab"]["tabs"][0]["sql"], draft)


if __name__ == "__main__":
    unittest.main()
