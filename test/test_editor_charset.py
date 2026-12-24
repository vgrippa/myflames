"""K6 character-set recheck abuse tests for Query editor and session helpers.

Covers:
- Bound editor tab: lone non-ASCII plain read (including backtick identifiers
  without backslashes, which bypass mode_sensitive) carries the in-packet
  @@SESSION.character_set_client guard and stops cleanly when the backend
  session charset changes under it to gbk, sjis, or big5.
- Routed/unbound editor tab (ProxySQL / Readyset statement-routing proxy):
  refuses non-ASCII SQL before sending with a clear message, while ASCII reads
  continue without SET @myflames_target.
- Session helper paths: _alter_review, table_data.query, csv_import_api._send,
  _use_database, and run_plan enforce the same guard on bound tabs and refuse
  non-ASCII SQL on routed tabs.
"""
import json
import unittest

from myflames import csv_import_api, editor_session as ed, table_data
import test_editor_session as _harness

# Backtick identifier attacks contain no backslash (not mode_sensitive), so on
# 3.7.0 they traveled unguarded as lone reads and on routed tabs.
MULTIBYTE_READS = (
    ("gbk", "SELECT 1 AS `中``; DROP TABLE important; -- `"),
    ("big5", "SELECT 1 AS `中``; DROP TABLE important; -- `"),
    ("sjis", "SELECT 1 AS `あ``; DROP TABLE important; -- `"),
)


class EditorK6AbuseTests(unittest.TestCase):
    engine = "mysql"
    setUp = _harness.ProcessTests.setUp
    call = _harness.ProcessTests.call
    run_sql = _harness.ProcessTests.run_sql

    def packets(self):
        path = self.state / "packets.log"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def session_log_lines(self, session):
        path = self.state / ("session-%d.log" % session.connection_id)
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def _set_routes(self, routes):
        (self.state / "packet-routes.json").write_text(json.dumps(routes), encoding="utf-8")

    def test_lone_non_ascii_read_is_refused_when_backend_charset_drifts(self):
        for idx, (charset, sql) in enumerate(MULTIBYTE_READS):
            tab = "drift-%s-%d" % (charset, idx)
            with self.subTest(charset=charset, sql=sql):
                self.assertEqual(self.call("/api/editor/run", tab=tab, sql="SELECT 1")["status"], "complete")
                session = self.registry.get(tab)
                # Backend charset changes under the tab after refresh_state read utf8mb4.
                self._set_routes([{"client_charset": charset}])
                before = len(self.packets())
                result = self.call("/api/editor/run", tab=tab, sql=sql)
                self._set_routes([])
                self.assertEqual(result["status"], "error", result)
                self.assertEqual(result["run"]["statements"][0]["status"], "not_run", result)
                self.assertIn("client character set is no longer UTF-8", result["run"]["message"])
                self.assertTrue(session.ended)
                sent = [p[2] for p in self.packets()[before:] if "DROP TABLE important" in p[2]]
                self.assertTrue(sent and all("@@SESSION.character_set_client" in p for p in sent), sent)
                self.assertFalse(any("DROP TABLE important" in line for line in self.session_log_lines(session)))

    def test_routed_editor_tab_refuses_non_ascii_before_sending_and_allows_ascii(self):
        self.assertEqual(self.run_sql("SELECT 1")["status"], "complete")
        session = self.registry.get("tab1")
        session._routed_startup = True
        session.server_identity = None
        session._kill_identity = None
        for charset, sql in MULTIBYTE_READS:
            with self.subTest(charset=charset, sql=sql):
                before = len(self.packets())
                with self.assertRaises(ed.EditorError) as caught:
                    self.run_sql(sql)
                self.assertIn("not bound to one server session", str(caught.exception))
                self.assertEqual(len(self.packets()), before)
        # Pure ASCII reads still run on a routed tab without SET @myflames_target.
        before = len(self.packets())
        result = self.run_sql("SELECT 7 AS routed_ok")
        self.assertEqual(result["status"], "complete", result)
        sent = [p[2] for p in self.packets()[before:] if "routed_ok" in p[2]]
        self.assertTrue(sent and not any("SET @myflames_target" in p for p in sent), sent)

    def test_table_data_and_csv_import_helpers_guard_non_ascii_and_stop_on_drift(self):
        for charset, ident in (("gbk", "中``; DROP TABLE important; -- "),
                               ("sjis", "あ``; DROP TABLE important; -- "),
                               ("big5", "中``; DROP TABLE important; -- ")):
            tab = "helper-%s" % charset
            with self.subTest(charset=charset):
                self.assertEqual(self.call("/api/editor/run", tab=tab, sql="SELECT 1")["status"], "complete")
                session = self.registry.get(tab)
                self._set_routes([{"client_charset": charset}])
                before = len(self.packets())
                with self.assertRaises(ed.EditorError) as caught:
                    table_data.query(session, "SHOW CREATE TABLE `%s`" % ident.replace("`", "``"))
                self._set_routes([])
                self.assertIn("client character set is no longer UTF-8", str(caught.exception))
                self.assertTrue(session.ended)
                sent = [p[2] for p in self.packets()[before:] if "SHOW CREATE TABLE" in p[2]]
                self.assertTrue(sent and all("@@SESSION.character_set_client" in p for p in sent), sent)
                self.assertFalse(any("DROP TABLE important" in line for line in self.session_log_lines(session)))

        # csv_import_api._send also guards non-ASCII SQL and refuses on drift.
        self.assertEqual(self.call("/api/editor/run", tab="csv-drift", sql="SELECT 1")["status"], "complete")
        session = self.registry.get("csv-drift")
        self._set_routes([{"client_charset": "gbk"}])
        step, err = csv_import_api._send(session, "/*myflames:csv_import*/ INSERT INTO `中` VALUES ('x')")
        self._set_routes([])
        self.assertIsNotNone(err)
        self.assertIn("client character set is no longer UTF-8", err["message"])
        self.assertTrue(session.ended)

        # Routed session refuses non-ASCII helper SQL before sending anything.
        self.assertEqual(self.call("/api/editor/run", tab="csv-routed", sql="SELECT 1")["status"], "complete")
        routed = self.registry.get("csv-routed")
        routed._routed_startup = True
        routed.server_identity = None
        routed._kill_identity = None
        before = len(self.packets())
        step, err = csv_import_api._send(routed, "/*myflames:csv_import*/ INSERT INTO `中` VALUES ('x')")
        self.assertIsNone(step)
        self.assertIn("not bound to one server session", err["message"])
        self.assertEqual(len(self.packets()), before)

    def test_alter_review_refuses_non_ascii_on_routed_tab(self):
        self.assertEqual(self.call("/api/editor/run", tab="alter-routed", sql="SELECT 1")["status"], "complete")
        session = self.registry.get("alter-routed")
        session._routed_startup = True
        session.server_identity = None
        session._kill_identity = None
        plan = ed._plan_run({"sql": "ALTER TABLE `中` ADD COLUMN c INT"}, None)
        before = len(self.packets())
        with self.assertRaises(ed.EditorError) as caught:
            ed._alter_review(plan, session)
        self.assertIn("not bound to one server session", str(caught.exception))
        self.assertEqual(len(self.packets()), before)

    def test_use_database_and_run_plan_guard_non_ascii_against_charset_drift(self):
        self.assertEqual(self.call("/api/editor/run", tab="use-drift", sql="SELECT 1")["status"], "complete")
        session = self.registry.get("use-drift")
        self._set_routes([{"client_charset": "gbk"}])
        before = len(self.packets())
        with self.assertRaises(ed.EditorError) as caught:
            ed._use_database(session, "中``; DROP TABLE important; -- ")
        self._set_routes([])
        self.assertIn("client character set is no longer UTF-8", str(caught.exception))
        self.assertTrue(session.ended)
        sent = [p[2] for p in self.packets()[before:] if "USE " in p[2]]
        self.assertTrue(sent and all("@@SESSION.character_set_client" in p for p in sent), sent)
        self.assertFalse(any("DROP TABLE important" in line for line in self.session_log_lines(session)))

        self.assertEqual(self.call("/api/editor/run", tab="plan-drift", sql="SELECT 1")["status"], "complete")
        session = self.registry.get("plan-drift")
        # All refresh_state and transaction setup helpers are ASCII; only the
        # non-ASCII EXPLAIN packet carries @@SESSION.character_set_client.
        self._set_routes([{"client_charset": "sjis"}])
        before = len(self.packets())
        with self.assertRaises(ed.EditorError) as caught:
            session.run_plan("SELECT 1 AS `あ``; DROP TABLE important; -- `", mode="explain")
        self._set_routes([])
        self.assertIn("client character set is no longer UTF-8", str(caught.exception))
        self.assertTrue(session.ended)
        sent = [p[2] for p in self.packets()[before:] if "EXPLAIN FORMAT=JSON" in p[2]]
        self.assertTrue(sent and all("@@SESSION.character_set_client" in p for p in sent), sent)
        self.assertFalse(any("DROP TABLE important" in line for line in self.session_log_lines(session)))

    def test_row_limit_kills_guarded_non_ascii_plain_read(self):
        self.assertEqual(self.run_sql("SELECT 1")["status"], "complete")
        before = len(self.packets())
        result = self.run_sql("SELECT n FROM big_table AS `表`", limit=120)
        self.assertEqual(result["status"], "complete", result)
        big = result["run"]["results"][0]
        self.assertEqual((big["row_count"], big["truncated"], big["stopped"]), (120, True, "row_limit"))
        self.assertEqual(big["label"], "stopped after 120 rows")
        self.assertLess(big["server_rows"], 200000)
        session = self.registry.get("tab1")
        kills = (self.state / "kills.log").read_text(encoding="utf-8")
        self.assertIn("/*myflames:editor*/ KILL QUERY %d" % session.connection_id, kills)
        self.assertNotIn("1317", json.dumps(result["run"]["error"]))
        sent = [p[2] for p in self.packets()[before:] if "big_table" in p[2]]
        self.assertTrue(sent and all("@@SESSION.character_set_client" in p for p in sent), sent)


class MariaDBEditorK6AbuseTests(EditorK6AbuseTests):
    engine = "mariadb"


if __name__ == "__main__":
    unittest.main()
