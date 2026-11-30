"""Client character set changes in the Query editor (3.7.0 security finding ST1).

The editor always sends UTF-8. Under a multibyte client character set such as
gbk or big5 the server pairs the last byte of a UTF-8 character with a
following backslash or backtick (mysql-server sql/sql_lex.cc, my_ismbchar;
MariaDB the same), so a line the classifier reads as one SELECT string can
carry a second statement. Reproduced on MySQL 8.4 and MariaDB 11.4: after
``SET NAMES gbk`` the line below dropped the table.

Each test here failed before the fix: SET NAMES gbk was a read, the run
verdict of the script was read/allow on Production and Read-only, and the
editor neither read the session's client character set nor guarded the text.
"""
import json
import unittest

from myflames import dbops, editor_session as ed
import test_editor_session as _harness  # its harness only; importing the class would rerun its tests

HIDDEN = "SELECT '中\\'; DROP TABLE important; -- '"
ENGINES = (("mysql", "8.4.6"), ("mariadb", "11.4.5"))


def kind(sql, engine="mysql", version="8.4.6"):
    return dbops.classify(sql, backslash_escapes=True, engine=engine, server_version=version)["kind"]


class ClassificationTests(unittest.TestCase):
    def test_client_character_sets_outside_utf8_are_not_read(self):
        for sql in ("SET NAMES gbk", "SET NAMES big5", "SET NAMES 'gbk'", "SET NAMES `sjis`",
                    "SET CHARACTER SET gbk", "SET CHARSET big5", "SET character_set_client = big5",
                    "SET SESSION character_set_client = gbk", "SET @@SESSION.character_set_client = 'sjis'",
                    "SET character_set_client = @x", "SET character_set_client = DEFAULT", "SET NAMES DEFAULT",
                    "SET NAMES utf8mb4 COLLATE latin1_bin", "SET NAMES 'utf8mb4' COLLATE 'latin1_bin'",
                    "SET NAMES utf8mb4, character_set_client = gbk", "SET NAMES 'utf8mb4', @x = 'gbk'"):
            for engine, version in ENGINES:
                with self.subTest(sql=sql, engine=engine):
                    verdict = dbops.classify(sql, backslash_escapes=True, engine=engine, server_version=version)
                    self.assertNotEqual(verdict["kind"], "read")
                    self.assertNotEqual(dbops.decide(verdict, "production")["action"], "allow")
                    self.assertEqual(dbops.decide(verdict, "production", read_only=True)["action"], "refuse")

    def test_utf8_client_character_sets_stay_read(self):
        for sql in ("SET NAMES utf8mb4", "SET NAMES utf8", "SET NAMES utf8mb3", "SET NAMES `utf8mb4`",
                    "SET NAMES 'utf8mb4'", "SET NAMES \"utf8mb4\"", "SET NAMES 'utf8mb4' COLLATE 'utf8mb4_bin'",
                    "SET NAMES utf8mb4 COLLATE utf8mb4_0900_ai_ci", "SET CHARACTER SET utf8mb4", "SET CHARSET utf8",
                    "SET character_set_client = utf8mb4", "SET character_set_client = 'utf8mb4'",
                    "/*!40101 SET NAMES utf8mb4 */", "SET character_set_results = gbk"):
            for engine, version in ENGINES:
                with self.subTest(sql=sql, engine=engine):
                    self.assertEqual(kind(sql, engine, version), "read")

    def test_hidden_statement_script_is_not_allowed(self):
        script = "SET NAMES gbk;\n" + HIDDEN + ";\n"
        for engine, version in ENGINES:
            with self.subTest(engine=engine):
                units = ed.plan_statements(script, True, engine=engine, server_version=version, identity_bound=True,
                                           sql_mode="ONLY_FULL_GROUP_BY", client_engine=engine)
                verdict = ed.classify_units(units, True, script, engine=engine, server_version=version)
                self.assertNotEqual(verdict["kind"], "read")
                self.assertEqual(dbops.decide(verdict, "production")["action"], "confirm")
                self.assertEqual(dbops.decide(verdict, "production", read_only=True)["action"], "refuse")


class HelperTests(unittest.TestCase):
    def test_non_ascii_detection_covers_setup_pairs(self):
        self.assertFalse(ed._non_ascii("SELECT 1"))
        self.assertTrue(ed._non_ascii(HIDDEN))
        self.assertTrue(ed._non_ascii(("SET SESSION lock_wait_timeout = 5", "ALTER TABLE `中` ADD c INT")))

    def test_charset_problem_only_for_non_ascii_text_outside_utf8(self):
        ascii_units, text_units = [{"send": "SELECT 1"}], [{"send": HIDDEN}]
        self.assertIsNone(ed._client_charset_problem(None, text_units))
        for name in ("utf8mb4", "UTF8MB3", "utf8"):
            self.assertIsNone(ed._client_charset_problem(name, text_units))
        self.assertIsNone(ed._client_charset_problem("gbk", ascii_units))
        self.assertIn("gbk", ed._client_charset_problem("gbk", text_units))

    def test_non_ascii_units_are_guarded_once_the_set_may_change(self):
        read_text = {"send": HIDDEN, "kind": "read", "category": "read"}
        self.assertFalse(ed._unit_guarded(read_text, False))
        self.assertTrue(ed._unit_guarded(read_text, True))
        self.assertFalse(ed._unit_guarded({"send": "SELECT 1", "kind": "read", "category": "read"}, True))


class CharsetProcessTests(unittest.TestCase):
    """The real session code against the fake client (its harness, not its tests)."""

    engine = "mysql"
    setUp = _harness.ProcessTests.setUp
    call = _harness.ProcessTests.call
    run_sql = _harness.ProcessTests.run_sql

    def packets(self):
        path = self.state / "packets.log"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_a_tab_whose_client_set_changed_refuses_non_ascii_text_until_it_is_utf8_again(self):
        self.assertEqual(self.run_sql("SET NAMES gbk")["status"], "complete")
        self.assertEqual(self.registry.get("tab1").client_charset, "gbk")
        hidden_identifier = "SELECT 1 AS `中``; DROP TABLE important; -- `"
        for sql in (HIDDEN, hidden_identifier):
            with self.subTest(sql=sql):
                before = len(self.packets())
                with self.assertRaises(ed.EditorError) as caught:
                    self.run_sql(sql)
                self.assertIn("client character set is gbk", str(caught.exception))
                self.assertFalse(any("DROP TABLE" in p[2] for p in self.packets()[before:]))
        # ASCII text reads the same under gbk, so the way back stays open.
        self.assertEqual(self.run_sql("SELECT 1")["status"], "complete")
        self.assertEqual(self.run_sql("SET NAMES utf8mb4")["status"], "complete")
        self.assertEqual(self.registry.get("tab1").client_charset, "utf8mb4")
        self.assertEqual(self.run_sql("SELECT '中'")["status"], "complete")

    def test_text_after_a_set_change_in_the_same_run_is_checked_by_the_server(self):
        script = "SET NAMES gbk;\n" + HIDDEN + ";\n"
        # A backslash in a string makes the text depend on the session's
        # sql_mode, so the tab is opened (bound) first, as in the app.
        self.assertEqual(self.run_sql("SELECT 1")["status"], "complete")
        first = self.call("/api/editor/run", sql=script)
        self.assertEqual(first["status"], "needs_confirmation")
        before = len(self.packets())
        result = self.call("/api/editor/run", sql=script, confirmed=True,
                           confirm_token=first["confirmation"]["token"])
        self.assertIn("client character set is no longer UTF-8", result["run"]["message"])
        sent = [p[2] for p in self.packets()[before:]]
        hidden = [p for p in sent if "DROP TABLE important" in p]
        self.assertTrue(hidden, "the hidden unit was not attempted")
        self.assertTrue(all("@@SESSION.character_set_client" in p for p in hidden))
        self.assertNotIn(HIDDEN, self.session_log_lines())

    def test_read_only_tab_refuses_the_set_change(self):
        self.connection["read_only"] = True
        self.assertEqual(self.run_sql("SELECT 1")["status"], "complete")
        result = self.call("/api/editor/run", sql="SET NAMES gbk")
        self.assertEqual(result["status"], "refused")
        result = self.call("/api/editor/run", sql="SET NAMES gbk;\n" + HIDDEN + ";\n")
        self.assertEqual(result["status"], "refused")

    def session_log_lines(self):
        session = self.registry.get("tab1")
        path = self.state / ("session-%d.log" % session.connection_id)
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


class MariaDBCharsetProcessTests(CharsetProcessTests):
    engine = "mariadb"


if __name__ == "__main__":
    unittest.main()
