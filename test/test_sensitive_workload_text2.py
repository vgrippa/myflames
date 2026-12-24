"""Confirming-pass tests for sensitive workload text redaction (C1, C3, C4, C5, C6, F2 slow log)."""
import json
import os
import time
import unittest
from unittest import mock

from myflames import dbops, discover, sessions, slow_queries, slowlog
from test_chart_data import validate
from test_sensitive_workload_text import _FakeConn, _batch, _digest_row, _sessions_conn


_SLOW_LOG_SCHEMA_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "docs", "schemas", "slow-log-1.0.json"
)
with open(_SLOW_LOG_SCHEMA_PATH, encoding="utf-8") as _schema_handle:
    _SLOW_LOG_SCHEMA = json.load(_schema_handle)


def _hostile_statement(index, size=16384):
    unit = "ſ\\'\n-- "
    head = "SELECT SLEEP(3600) /* row_%d COLLATE c;SET PASSWORD FOR u=" % index
    tail = " \"\" */"
    body = unit * ((size - len(head) - len(tail)) // len(unit))
    return head + body + tail


class TestC1DigestTextRedaction(unittest.TestCase):
    def test_bare_identifier_digest_text_redacted_for_both_inventory_names(self):
        secret_jwt = "tokLIVEjwt9f8e7d"
        secret_api = "tokLIVEapi1a2b3c"
        rows = [
            _digest_row(
                "SET GLOBAL `vsql_rest` . `jwt_secret` = `%s`" % secret_jwt,
                "SET GLOBAL vsql_rest.jwt_secret = %s" % secret_jwt,
                digest="1" * 64,
            ),
            _digest_row(
                "SET PERSIST `vsql_rest` . `jwt_secret` = `%s`" % secret_jwt,
                "SET PERSIST vsql_rest.jwt_secret = %s" % secret_jwt,
                digest="2" * 64,
            ),
            _digest_row(
                "SET GLOBAL `vsql_sys_var_sensitive_test` . `api_token` = `%s`" % secret_api,
                "SET GLOBAL vsql_sys_var_sensitive_test.api_token = %s" % secret_api,
                digest="3" * 64,
            ),
            _digest_row(
                "SET PERSIST `vsql_sys_var_sensitive_test` . `api_token` = `%s`" % secret_api,
                "SET PERSIST vsql_sys_var_sensitive_test.api_token = %s" % secret_api,
                digest="4" * 64,
            ),
            _digest_row(
                "SET GLOBAL `vsql_rest` . `jwt_secret` = ?",
                "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret_jwt,
                digest="5" * 64,
            ),
        ]
        conn = _FakeConn("8.4.11-villagesql-0.0.9-dev", [
            ("SELECT @@version, @@performance_schema", _batch([["8.4.11-villagesql-0.0.9-dev", 1]])),
            ("setup_consumers", _batch([["global_instrumentation", "YES"], ["statements_digest", "YES"]])),
            ("performance_schema_max_sql_text_length", _batch([[1024]])),
            ("events_statements_summary_by_digest", _batch(rows)),
        ])
        rep = discover.top_report(conn, server_context=False)
        blob = json.dumps(rep)
        self.assertNotIn(secret_jwt, blob)
        self.assertNotIn(secret_api, blob)
        # A redacted digest text drops the server DIGEST (H2), so key by the sample.
        by = dict(("1234"[i] * 64, s) for s in rep["statements"] for i, name in enumerate(
            ("SET GLOBAL vsql_rest", "SET PERSIST vsql_rest", "SET GLOBAL vsql_sys", "SET PERSIST vsql_sys"))
            if s["digest"] is None and s["sample_text"].startswith(name))
        self.assertEqual(len(by), 4)
        by["5" * 64] = next(s for s in rep["statements"] if s["digest"] == "5" * 64)
        self.assertEqual(by["1" * 64]["digest_text"], "SET GLOBAL `vsql_rest` . `jwt_secret` = [redacted]")
        self.assertEqual(by["2" * 64]["digest_text"], "SET PERSIST `vsql_rest` . `jwt_secret` = [redacted]")
        self.assertEqual(
            by["3" * 64]["digest_text"],
            "SET GLOBAL `vsql_sys_var_sensitive_test` . `api_token` = [redacted]",
        )
        self.assertEqual(
            by["4" * 64]["digest_text"],
            "SET PERSIST `vsql_sys_var_sensitive_test` . `api_token` = [redacted]",
        )
        # Normalized placeholder stays ? when no secret value is in digest_text.
        self.assertEqual(by["5" * 64]["digest_text"], "SET GLOBAL `vsql_rest` . `jwt_secret` = ?")

    def test_mariadb_shape_without_sample_redacts_digest_text(self):
        secret = "mariaBAREtoken777"
        # MariaDB has no QUERY_SAMPLE_TEXT column (18 columns, not 19).
        row = [
            "shop", "a" * 32,
            "SET GLOBAL `vsql_rest` . `jwt_secret` = `%s`" % secret,
            3, 3 * 10 ** 12, 10 ** 12, 10 ** 12,
            0, 0, 0, 0, 0, 0,
            "2026-10-01 10:00:00.000000", "2026-10-12 10:00:00.000000",
            0, 0, 0,
        ]
        conn = _FakeConn("11.4.13-MariaDB", [
            ("SELECT @@version, @@performance_schema", _batch([["11.4.13-MariaDB", 1]])),
            ("setup_consumers", _batch([["global_instrumentation", "YES"], ["statements_digest", "YES"]])),
            ("events_statements_summary_by_digest", _batch([row])),
        ])
        rep = discover.top_report(conn, server_context=False)
        self.assertNotIn(secret, json.dumps(rep))
        self.assertIsNone(rep["statements"][0]["sample_text"])
        self.assertFalse(rep["statements"][0]["sample_redacted"])
        self.assertEqual(
            rep["statements"][0]["digest_text"],
            "SET GLOBAL `vsql_rest` . `jwt_secret` = [redacted]",
        )

    def test_digest_text_cut_and_table_match_use_raw_digest_before_redaction(self):
        secret = "cutSECRETbare888"
        # A cut digest ending in '...' whose tail is redacted still triggers the cut-digest note.
        cut_row = _digest_row(
            "SET GLOBAL `vsql_rest` . `jwt_secret` = %s..." % secret,
            "SET GLOBAL vsql_rest.jwt_secret = %s" % secret,
            digest="b" * 64,
        )
        conn = _FakeConn("8.4.11", [
            ("SELECT @@version, @@performance_schema", _batch([["8.4.11", 1]])),
            ("setup_consumers", _batch([["global_instrumentation", "YES"], ["statements_digest", "YES"]])),
            ("performance_schema_max_sql_text_length", _batch([[1024]])),
            ("events_statements_summary_by_digest", _batch([cut_row])),
        ])
        rep = discover.top_report(conn, server_context=False)
        self.assertNotIn(secret, json.dumps(rep))
        self.assertTrue(any("Digest text was cut" in n for n in rep["notes"]))


class TestC3RecentStatementsErrorMessage(unittest.TestCase):
    FORMS = {
        "eng": "Variable '%s' can't be set to the value of '%s'",
        "eng (actionable)": "Variable '%s' cannot be set to the value of '%s'. The key is too short",
        "ger": "Variable '%s' kann nicht auf '%s' gesetzt werden",
        "nla": "Variabele '%s' kan niet worden gewijzigd naar de waarde '%s'",
        "ita": "Alla variabile '%s' non puo' essere assegato il valore '%s'",
        "jpn": "変数 '%s' に値 '%s' を設定できません。",
        "por": "Variável '%s' não pode ser configurada para o valor de '%s'",
        "rus": "Переменная '%s' не может быть установлена в значение '%s'",
        "spa": "Variable '%s' no puede ser configurada para el valor de '%s'",
        "swe": "Variabel '%s' kan inte sättas till '%s'",
    }

    def test_all_localized_1231_forms_and_1064_echo_return_omitted_sentence(self):
        secret = "jwtREJECTEDsecret333"
        name = "vsql_rest.jwt_secret"
        for lang, form in self.FORMS.items():
            with self.subTest(lang=lang):
                msg = form % (name, secret)
                conn = _sessions_conn(
                    [],
                    history_rows=[[1, "SET GLOBAL %s = '%s'" % (name, secret), 1000000, 0, 0, 1, 1231, msg]],
                )
                hist = sessions.sessions_history(conn, 201)
                row = hist["statements"][0]
                self.assertNotIn(secret, json.dumps(hist))
                self.assertEqual(row["message"], "ERROR 1231: " + dbops.CREDENTIAL_MESSAGE_OMITTED)

        tail = "cdEF123SECRETTAIL"
        sql_1064 = "SET GLOBAL %s = 'ab'%s'" % (name, tail)
        echo_1064 = (
            "You have an error in your SQL syntax; check the manual that corresponds to your MySQL server "
            "version for the right syntax to use near '%s'' at line 1" % tail
        )
        conn = _sessions_conn([], history_rows=[[2, sql_1064, 1000000, 0, 0, 1, 1064, echo_1064]])
        hist = sessions.sessions_history(conn, 201)
        row = hist["statements"][0]
        self.assertNotIn(tail, json.dumps(hist))
        self.assertEqual(row["message"], "ERROR 1064: " + dbops.CREDENTIAL_MESSAGE_OMITTED)

        # Error without a numeric errno still returns the fixed sentence without "ERROR 0:".
        conn_no_code = _sessions_conn(
            [],
            history_rows=[[4, "SET GLOBAL %s = '%s'" % (name, secret), 1000000, 0, 0, 1, 0, "Rejected '%s'" % secret]],
        )
        row_no_code = sessions.sessions_history(conn_no_code, 201)["statements"][0]
        self.assertEqual(row_no_code["message"], dbops.CREDENTIAL_MESSAGE_OMITTED)
        self.assertNotIn(secret, row_no_code["message"])

    def test_non_credential_statement_error_keeps_server_message(self):
        msg = "Table 'shop.missing_orders' doesn't exist"
        conn = _sessions_conn(
            [],
            history_rows=[[3, "SELECT * FROM shop.missing_orders", 1000000, 0, 0, 1, 1146, msg]],
        )
        hist = sessions.sessions_history(conn, 201)
        self.assertEqual(hist["statements"][0]["message"], msg)


class TestC4RawInfoTransactionScopeAndOwnConnection(unittest.TestCase):
    def test_c2_crafted_backslash_statement_keeps_trx_scope_null(self):
        raw = "SELECT * FROM t WHERE password = 'a\\' AND audit_write(id) = 1 -- '"
        rows = [[201, "app", "10.0.0.5:40201", "shop", "Query", 5, "executing", raw, len(raw)]]
        trx = [[201, "trx201", "RUNNING", "2026-10-12 09:59:55", 5, None, None, 3, 3, 1, 1,
                "REPEATABLE READ", 0, None]]
        conn = _sessions_conn(rows)
        conn.responses = [(k, _batch(trx) if k == "INNODB_TRX" else v) for k, v in conn.responses]
        rep = sessions.sessions_report(conn, active_only=False, identity=True)
        row = rep["sessions"][0]
        self.assertIsNone(row["trx_scope"])
        self.assertIsNone(row["trx_scope_source"])
        self.assertIn("[redacted]", row["info"])
        self.assertNotIn("audit_write", row["info"])

    def test_own_connection_comes_from_the_connection_id_not_the_text(self):
        secret = "own_raw_secret_555"
        rows = [
            [103, "dba", "10.0.0.5:40103", "shop", "Query", 8, "executing",
             "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret, 90],
            [104, "app", "10.0.0.5:40104", "shop", "Query", 5, "executing",
             "/*myflames:variable*/ SET GLOBAL vsql_rest.jwt_secret = 'x'", 80],
            [105, "app", "10.0.0.5:40105", "shop", "Query", 5, "executing",
             "SELECT '/*myflames:spoof*/'", 50],
        ]
        conn = _sessions_conn(rows)
        from myflames import own_sessions

        class Owner(object):
            def own_connection(self):
                return own_sessions.endpoint(conn), 103
        owner = Owner()
        own_sessions.track(owner)
        # Even when redaction replaces the whole statement (budget exhaustion), the flag holds.
        with mock.patch.object(sessions, "REDACT_CPU_BUDGET_S", 0.0):
            rep = sessions.sessions_report(conn, active_only=False)
        del owner
        by_id = {s["id"]: s for s in rep["sessions"]}
        self.assertIn("own_connection", by_id[103]["flags"])
        self.assertNotIn("own_connection", by_id[104]["flags"])
        self.assertNotIn("own_connection", by_id[105]["flags"])
        self.assertNotIn(secret, json.dumps(rep))


class TestC5SampleRedactedAndDigestQuery(unittest.TestCase):
    def test_top_report_marks_sample_redacted_and_digest_query_uses_normalized_text(self):
        pw = "5f4dcc3b5aa765d61d8327deb882cf99"
        rows = [
            _digest_row(
                "SELECT `id` FROM `users` WHERE `email` = ? AND `password` = ?",
                "SELECT id FROM users WHERE email = 'a@b.c' AND password = '%s'" % pw,
                digest="d" * 64,
            ),
            _digest_row(
                "SELECT `id` FROM `orders` WHERE `status` = ?",
                "SELECT id FROM orders WHERE status = 'open'",
                digest="e" * 64,
            ),
            _digest_row(
                "UPDATE `users` SET `name` = ? WHERE `password` = ?",
                "UPDATE users SET name = 'bob' WHERE password = '%s'" % pw,
                digest="f" * 64,
            ),
        ]
        conn = _FakeConn("8.4.11", [
            ("SELECT @@version, @@performance_schema", _batch([["8.4.11", 1]])),
            ("setup_consumers", _batch([["global_instrumentation", "YES"], ["statements_digest", "YES"]])),
            ("performance_schema_max_sql_text_length", _batch([[1024]])),
            ("events_statements_summary_by_digest", _batch(rows)),
        ])
        rep = discover.top_report(conn, server_context=False)
        self.assertNotIn(pw, json.dumps(rep))
        by = {s["digest"]: s for s in rep["statements"]}

        redacted_row = by["d" * 64]
        self.assertTrue(redacted_row["sample_redacted"])
        self.assertIsNone(redacted_row["capture_problem"])
        q = discover.digest_query(redacted_row)
        self.assertEqual(q["sql"], "SELECT `id` FROM `users` WHERE `email` = :p1 AND `password` = :p2")
        self.assertEqual(q["names"], ["p1", "p2"])
        self.assertFalse(q["from_sample"])
        self.assertEqual(q["reason"], "redacted")
        self.assertNotIn("[redacted]", q["sql"])

        plain_row = by["e" * 64]
        self.assertFalse(plain_row["sample_redacted"])
        q_plain = discover.digest_query(plain_row)
        self.assertEqual(q_plain["sql"], "SELECT id FROM orders WHERE status = 'open'")
        self.assertEqual(q_plain["names"], [])
        self.assertTrue(q_plain["from_sample"])
        self.assertIsNone(q_plain["reason"])

        # Projected DML with a redacted sample must not leak the secret or '[redacted]' into analysis_sql.
        dml_row = by["f" * 64]
        self.assertTrue(dml_row["sample_redacted"])
        self.assertIsNotNone(dml_row["analysis_sql"])
        self.assertNotIn(pw, dml_row["analysis_sql"])
        self.assertNotIn("[redacted]", dml_row["analysis_sql"])
        self.assertIn(":p2", dml_row["analysis_sql"])

    def test_digest_query_redacted_rejoins_functions_and_handles_no_placeholders(self):
        q1 = discover.digest_query({
            "digest_text": "SELECT COUNT ( * ) FROM `users` WHERE `id` IN (...) AND `password` = ?",
            "sample_text": "SELECT COUNT(*) FROM users WHERE id IN (1, 2) AND password = '[redacted]'",
            "sample_truncated": False,
            "sample_redacted": True,
        })
        self.assertEqual(q1["sql"], "SELECT COUNT( * ) FROM `users` WHERE `id` IN (:p1) AND `password` = :p2")
        self.assertEqual(q1["names"], ["p1", "p2"])
        self.assertEqual(q1["lists"], ["p1"])
        self.assertFalse(q1["from_sample"])
        self.assertEqual(q1["reason"], "redacted")

        q2 = discover.digest_query({
            "digest_text": "SELECT * FROM `users`",
            "sample_text": "SELECT /* password='[redacted]' */ * FROM users",
            "sample_truncated": False,
            "sample_redacted": True,
        })
        self.assertEqual(q2["sql"], "SELECT * FROM `users`")
        self.assertEqual(q2["names"], [])
        self.assertFalse(q2["from_sample"])
        self.assertIsNone(q2["reason"])


class TestC6BoundedRedaction(unittest.TestCase):
    def test_sessions_report_redacts_only_returned_rows(self):
        rows = [
            [1000 + i, "app", "10.0.0.5:%d" % (40000 + i), "shop", "Query", 10 + i, "executing",
             "SELECT * FROM orders WHERE id = %d" % i, 40]
            for i in range(40)
        ]
        conn = _sessions_conn(rows, version="8.0.21")
        with mock.patch.object(sessions, "redact", wraps=sessions.redact) as spy:
            rep = sessions.sessions_report(conn, active_only=False, limit=5)
        self.assertEqual(len(rep["sessions"]), 5)
        self.assertEqual(spy.call_count, 5)

    def test_sessions_report_cpu_budget_over_150_hostile_16k_rows(self):
        rows = []
        for i in range(150):
            text = _hostile_statement(i, 16384)
            rows.append([
                1000 + i, "app", "10.0.0.5:%d" % (40000 + i), "shop", "Query", 30, "User sleep",
                text, len(text.encode("utf-8")),
            ])
        conn = _sessions_conn(rows, version="8.0.21")
        t0 = time.process_time()
        rep = sessions.sessions_report(conn, active_only=False, limit=150)
        cpu_s = time.process_time() - t0
        self.assertEqual(len(rep["sessions"]), 150)
        # Unbounded redaction of 150 x 16,384 hostile chars takes ~4.2 s CPU; budget caps it well below 2.0 s.
        self.assertLess(cpu_s, 2.0, "sessions_report took %.2f s CPU" % cpu_s)
        omitted = [s for s in rep["sessions"] if s["info"] == sessions.REDACT_OMITTED]
        self.assertGreater(len(omitted), 0)
        self.assertTrue(all("[redacted]" in (s["info"] or "") for s in omitted))

    def test_discover_top_report_redacts_only_returned_rows_and_caps_cpu(self):
        # Table filter fetches candidates, keeps only limit rows: redaction runs only on returned rows.
        cand_rows = [
            _digest_row(
                "SELECT * FROM `shop` . `orders` WHERE `id` = ?",
                "SELECT * FROM shop.orders WHERE id = %d" % i,
                digest=("%064x" % i),
            )
            for i in range(25)
        ]
        conn = _FakeConn("8.4.11", [
            ("SELECT @@version, @@performance_schema", _batch([["8.4.11", 1]])),
            ("setup_consumers", _batch([["global_instrumentation", "YES"], ["statements_digest", "YES"]])),
            ("performance_schema_max_sql_text_length", _batch([[1024]])),
            ("events_statements_summary_by_digest", _batch(cand_rows)),
        ])
        with mock.patch.object(discover, "redact", wraps=discover.redact) as spy:
            rep = discover.top_report(conn, limit=3, table="shop.orders", server_context=False)
        self.assertEqual(len(rep["statements"]), 3)
        # At most 2 calls per returned row (sample_text + digest_text).
        self.assertLessEqual(spy.call_count, 6)

        # Hostile 200 digests stay bounded by CPU budget and fail closed.
        hostile_rows = [
            _digest_row("SELECT SLEEP ( ? )", _hostile_statement(i, 16384), digest=("%064x" % i))
            for i in range(200)
        ]
        hconn = _FakeConn("8.4.11", [
            ("SELECT @@version, @@performance_schema", _batch([["8.4.11", 1]])),
            ("setup_consumers", _batch([["global_instrumentation", "YES"], ["statements_digest", "YES"]])),
            ("performance_schema_max_sql_text_length", _batch([[16384]])),
            ("events_statements_summary_by_digest", _batch(hostile_rows)),
        ])
        t0 = time.process_time()
        hrep = discover.top_report(hconn, limit=200, server_context=False)
        cpu_s = time.process_time() - t0
        self.assertEqual(len(hrep["statements"]), 200)
        self.assertLess(cpu_s, 2.0, "top_report took %.2f s CPU" % cpu_s)
        omitted = [s for s in hrep["statements"] if s["sample_text"] == discover.REDACT_OMITTED]
        self.assertGreater(len(omitted), 0)
        for item in omitted:
            # Short texts are redacted first, so the short digest text is kept.
            self.assertIn(item["digest_text"], ("SELECT SLEEP ( ? )", discover.REDACT_OMITTED))
            self.assertTrue(item["info_omitted"])
            self.assertTrue(item["sample_redacted"])
            self.assertIsNotNone(item["capture_problem"])

    def test_redact_exception_fails_closed_without_breaking_reports(self):
        secret = "boomSECRET999"
        srows = [[101, "app", "10.0.0.5:40101", "shop", "Query", 5, "executing",
                  "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret, 60]]
        sconn = _sessions_conn(srows)
        with mock.patch.object(sessions, "redact", side_effect=RuntimeError("boom")):
            srep = sessions.sessions_report(sconn, active_only=False)
        self.assertNotIn(secret, json.dumps(srep))
        self.assertEqual(srep["sessions"][0]["info"], sessions.REDACT_OMITTED)

        drows = [_digest_row("SET GLOBAL `vsql_rest` . `jwt_secret` = `%s`" % secret,
                             "SET GLOBAL vsql_rest.jwt_secret = %s" % secret, digest="9" * 64)]
        dconn = _FakeConn("8.4.11", [
            ("SELECT @@version, @@performance_schema", _batch([["8.4.11", 1]])),
            ("setup_consumers", _batch([["global_instrumentation", "YES"], ["statements_digest", "YES"]])),
            ("performance_schema_max_sql_text_length", _batch([[1024]])),
            ("events_statements_summary_by_digest", _batch(drows)),
        ])
        with mock.patch.object(discover, "redact", side_effect=RuntimeError("boom")):
            drep = discover.top_report(dconn, server_context=False)
        self.assertNotIn(secret, json.dumps(drep))
        self.assertEqual(drep["statements"][0]["digest_text"], discover.REDACT_OMITTED)
        self.assertEqual(drep["statements"][0]["sample_text"], discover.REDACT_OMITTED)
        self.assertTrue(drep["statements"][0]["sample_redacted"])
        self.assertIsNotNone(drep["statements"][0]["capture_problem"])


class TestF2SlowLogVariants(unittest.TestCase):
    def test_slowlog_file_redacts_sample_and_bare_identifier_fingerprint(self):
        q_secret = "jwtQUOTEDsecret111"
        u_secret = "jwtBAREsecret222"
        api_secret = "apiBAREsecret333"
        dml_secret = "dmlPWsecret444"
        log = """# Time: 2026-12-08T10:00:00.000000Z
# User@Host: admin[admin] @ localhost []  Id:    12
# Query_time: 0.000312  Lock_time: 0.000000 Rows_sent: 0  Rows_examined: 0
SET timestamp=1796724000;
SET GLOBAL vsql_rest.jwt_secret = '%s';
# Time: 2026-12-08T10:00:01.000000Z
# User@Host: admin[admin] @ localhost []  Id:    12
# Query_time: 0.000290  Lock_time: 0.000000 Rows_sent: 0  Rows_examined: 0
SET timestamp=1796724001;
SET GLOBAL vsql_rest.jwt_secret = %s;
# Time: 2026-12-08T10:00:02.000000Z
# User@Host: admin[admin] @ localhost []  Id:    12
# Query_time: 0.000280  Lock_time: 0.000000 Rows_sent: 0  Rows_examined: 0
SET timestamp=1796724002;
SET PERSIST vsql_sys_var_sensitive_test.api_token = %s;
# Time: 2026-12-08T10:00:03.000000Z
# User@Host: app[app] @ localhost []  Id:    13
# Query_time: 0.000500  Lock_time: 0.000000 Rows_sent: 0  Rows_examined: 1
SET timestamp=1796724003;
UPDATE users SET name = 'bob' WHERE password = '%s';
""" % (q_secret, u_secret, api_secret, dml_secret)
        rep = slowlog.parse_text(log)
        validate(rep, _SLOW_LOG_SCHEMA)
        blob = json.dumps(rep)
        for sec in (q_secret, u_secret, api_secret, dml_secret):
            self.assertNotIn(sec, blob)
        by_digest = {s["digest_text"]: s for s in rep["statements"]}
        self.assertIn("SET GLOBAL vsql_rest.jwt_secret = ?", by_digest)
        self.assertEqual(
            by_digest["SET GLOBAL vsql_rest.jwt_secret = ?"]["sample_text"],
            "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'",
        )
        self.assertEqual(
            by_digest["SET GLOBAL vsql_rest.jwt_secret = ?"]["sample"]["text"],
            "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'",
        )
        self.assertIn("SET GLOBAL vsql_rest.jwt_secret = [redacted]", by_digest)
        self.assertIn("SET PERSIST vsql_sys_var_sensitive_test.api_token = [redacted]", by_digest)
        upd = by_digest["UPDATE users SET name = ? WHERE PASSWORD = ?"]
        self.assertIn("[redacted]", upd["sample_text"])
        self.assertEqual(upd["analysis_sql"], "SELECT * FROM users WHERE PASSWORD = ?")

    def test_slow_log_table_report_redacts_sample_and_bare_identifier_fingerprint(self):
        q_secret = "tblQUOTEDsecret111"
        u_secret = "tblBAREsecret222"
        trunc_secret = "t" * (slow_queries.TEXT_CHARS + 50)
        stmt_q = "SET GLOBAL vsql_rest.jwt_secret = '%s'" % q_secret
        stmt_u = "SET GLOBAL vsql_rest.jwt_secret = %s" % u_secret
        stmt_trunc_full = "SET PERSIST vsql_sys_var_sensitive_test.api_token = '%s'" % trunc_secret
        stmt_trunc = stmt_trunc_full[:slow_queries.TEXT_CHARS]
        table_rows = [
            ["2026-12-08 10:00:02.000000", "admin[admin] @ localhost []", "00:00:00.000400", "00:00:00.000000",
             "0", "0", "shop", "12", str(len(stmt_trunc_full)), stmt_trunc],
            ["2026-12-08 10:00:01.000000", "admin[admin] @ localhost []", "00:00:00.000290", "00:00:00.000000",
             "0", "0", "shop", "12", str(len(stmt_u)), stmt_u],
            ["2026-12-08 10:00:00.000000", "admin[admin] @ localhost []", "00:00:00.000312", "00:00:00.000000",
             "0", "0", "shop", "12", str(len(stmt_q)), stmt_q],
        ]
        conn = _FakeConn("8.4.11-villagesql-0.0.9-dev", [
            ("SELECT @@version, @@performance_schema", _batch([["8.4.11-villagesql-0.0.9-dev", 1]])),
            ("SELECT @@version_comment", _batch([["VillageSQL Server"]])),
            ("@@session.time_zone", _batch([["2026-12-08 10:05:00.000000", "UTC", "UTC", "0", "TABLE", "ON", "0.1"]])),
            ("MIN(start_time)", _batch([["2026-12-08 10:00:00.000000", "2026-12-08 10:00:02.000000", "3"]])),
            ("FROM mysql.slow_log", _batch(table_rows)),
        ])
        rep = slow_queries.slow_log_table_report(conn)
        validate(rep, _SLOW_LOG_SCHEMA)
        blob = json.dumps(rep)
        self.assertNotIn(q_secret, blob)
        self.assertNotIn(u_secret, blob)
        self.assertNotIn("t" * 64, blob)
        by_digest = {s["digest_text"]: s for s in rep["statements"]}
        self.assertIn("SET GLOBAL vsql_rest.jwt_secret = ?", by_digest)
        self.assertIn("SET GLOBAL vsql_rest.jwt_secret = [redacted]", by_digest)
        trunc_row = by_digest["SET PERSIST vsql_sys_var_sensitive_test.api_token = ?"]
        self.assertTrue(trunc_row["sample_truncated"])
        self.assertIn("[redacted]", trunc_row["sample_text"])


if __name__ == "__main__":
    unittest.main()
