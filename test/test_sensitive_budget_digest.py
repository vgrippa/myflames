"""Re-check (8debc906) tests: the shared redaction budget (N3, N2 b),
credential messages for errors 1231 and 1064 (H1), the server DIGEST of a
redacted statement (H2) and the ProxySQL digest text projection (P4)."""
import json
import threading
import time
import unittest
from unittest import mock

from myflames import dbops, discover, innodb_status, locks, proxysql, proxysql_digests as pd, sessions
from test_proxysql import Home
from test_sensitive_lock_text import _LocksFakeConn
from test_sensitive_workload_text import _FakeConn, _batch, _digest_row, _sessions_conn
from test_sensitive_workload_text2 import _hostile_statement

_cpu = getattr(time, "thread_time", time.process_time)


def _burn(seconds):
    """Spend *seconds* of this thread's CPU."""
    end = _cpu() + seconds
    x = 0
    while _cpu() < end:
        x += sum(i * i for i in range(200))
    return x


def _ordinary_session_rows(count, start=5000, seconds=5):
    return [[start + i, "app", "10.0.0.5:%d" % (41000 + i), "shop", "Query", seconds, "executing",
             "SELECT * FROM orders WHERE id = %d" % i, 40] for i in range(count)]


def _top_conn(rows, text_len=1024):
    return _FakeConn("8.4.11", [
        ("SELECT @@version, @@performance_schema", _batch([["8.4.11", 1]])),
        ("setup_consumers", _batch([["global_instrumentation", "YES"], ["statements_digest", "YES"]])),
        ("performance_schema_max_sql_text_length", _batch([[text_len]])),
        ("events_statements_summary_by_digest", _batch(rows)),
    ])


class TestSharedBudget(unittest.TestCase):
    def test_one_budget_class_for_every_report(self):
        for module in (discover, sessions):
            self.assertEqual(module.REDACT_OMITTED, dbops.REDACT_OMITTED)
            self.assertFalse(hasattr(module, "_RedactBudget"), module.__name__)
        from myflames import slowlog
        self.assertFalse(hasattr(slowlog, "_RedactBudget"))

    def test_budget_counts_only_this_threads_cpu(self):
        # Other request threads spend 0.75 s of CPU while this report redacts
        # its first row; none of it is this report's time.
        def busy_redact(text, *a, **k):
            workers = [threading.Thread(target=_burn, args=(0.25,)) for _ in range(3)]
            for w in workers:
                w.start()
            for w in workers:
                w.join()
            return dbops.redact(text)

        budget = dbops.RedactBudget(0.5, busy_redact)
        budget.redact("SELECT 1")
        self.assertFalse(budget.exhausted, "used %.3f s" % budget.used_s)

    def test_sessions_with_three_busy_threads_keep_every_statement(self):
        rows = _ordinary_session_rows(30)
        conn = _sessions_conn(rows, version="8.0.21")
        real = sessions.redact
        calls = []

        def busy_redact(text, *a, **k):
            if not calls:
                workers = [threading.Thread(target=_burn, args=(0.25,)) for _ in range(3)]
                for w in workers:
                    w.start()
                for w in workers:
                    w.join()
            calls.append(text)
            return real(text, *a, **k)

        with mock.patch.object(sessions, "redact", busy_redact):
            rep = sessions.sessions_report(conn, active_only=False, limit=100)
        self.assertEqual(len(rep["sessions"]), 30)
        for s in rep["sessions"]:
            self.assertNotEqual(s["info"], dbops.REDACT_OMITTED, s["id"])
            self.assertFalse(s["info_omitted"])

    def test_sessions_twenty_long_rows_cannot_starve_ordinary_rows(self):
        secret = "jwtLONGROWsecret77"
        long_rows = [[1000 + i, "app", "10.0.0.9:%d" % (40000 + i), "shop", "Query", 4000 + i, "User sleep",
                      _hostile_statement(i, 16384), 16400] for i in range(20)]
        ordinary = _ordinary_session_rows(10)
        ordinary.append([6000, "dba", "10.0.0.7:42000", "shop", "Query", 3, "executing",
                         "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret, 60])
        conn = _sessions_conn(long_rows + ordinary, version="8.0.21")
        real = sessions.redact

        def slow_for_long(text, *a, **k):
            if len(text) > 4000:
                _burn(0.2)
            return real(text, *a, **k)

        with mock.patch.object(sessions, "redact", slow_for_long):
            rep = sessions.sessions_report(conn, active_only=False, limit=100)
        by_id = dict((s["id"], s) for s in rep["sessions"])
        self.assertEqual(len(by_id), 31)
        # The long rows are listed first (they run longer), yet every ordinary
        # row keeps its statement.
        self.assertEqual([s["id"] for s in rep["sessions"][:20]], [1019 - i for i in range(20)])
        for i in range(10):
            self.assertEqual(by_id[5000 + i]["info"], "SELECT * FROM orders WHERE id = %d" % i)
            self.assertFalse(by_id[5000 + i]["info_omitted"])
        self.assertEqual(by_id[6000]["info"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")
        omitted = [s for s in rep["sessions"] if s["info_omitted"]]
        self.assertGreater(len(omitted), 10)
        for s in omitted:
            self.assertEqual(s["info"], dbops.REDACT_OMITTED)
            self.assertTrue(s["id"] < 1020)
        note = [n for n in rep["notes"] if "omitted" in n]
        self.assertEqual(len(note), 1, rep["notes"])
        self.assertIn("%d rows" % len(omitted), note[0])
        self.assertNotIn(secret, json.dumps(rep))

    def test_top_report_long_digests_cannot_starve_ordinary_rows(self):
        long_rows = [_digest_row("SELECT SLEEP ( ? )", _hostile_statement(i, 16384), digest="%064x" % i)
                     for i in range(20)]
        ordinary = [_digest_row("SELECT * FROM `shop` . `orders` WHERE `id` = ?",
                                "SELECT * FROM shop.orders WHERE id = %d" % i, digest="%064x" % (100 + i))
                    for i in range(5)]
        # Long rows first: the server orders by total time.
        conn = _top_conn(long_rows + ordinary, text_len=16384)
        real = discover.redact

        def slow_for_long(text, *a, **k):
            if len(text) > 4000:
                _burn(0.2)
            return real(text, *a, **k)

        with mock.patch.object(discover, "redact", slow_for_long):
            rep = discover.top_report(conn, limit=25, server_context=False)
        rows = rep["statements"]
        self.assertEqual(len(rows), 25)
        ordinary_out = [r for r in rows if r["digest_text"].startswith("SELECT * FROM")]
        self.assertEqual(len(ordinary_out), 5)
        for r in ordinary_out:
            self.assertFalse(r["info_omitted"])
            self.assertTrue(r["sample_text"].startswith("SELECT * FROM shop.orders WHERE id = "))
        omitted = [r for r in rows if r["info_omitted"]]
        self.assertGreater(len(omitted), 10)
        for r in omitted:
            self.assertEqual(r["sample_text"], dbops.REDACT_OMITTED)
        note = [n for n in rep["notes"] if "omitted" in n and "redact" in n]
        self.assertEqual(len(note), 1, rep["notes"])
        self.assertIn("%d rows" % len(omitted), note[0])


def _slow_statement(index, size):
    """A valid statement that is slow to redact (probe r6, "runnable")."""
    head, unit = "SELECT SLEEP(3600) /* /*!", "SET PASSWORD=0b01\\\\,"
    tail = "vsql_rest.jwt_secret\t */" + str(index)
    return (head + unit * max(1, (size - len(head) - len(tail)) // len(unit)) + tail)[:size]


def _lock_conn(n, size):
    """MariaDB without Performance Schema: statements from PROCESSLIST
    (LEFT 4,096), N open transactions whose session runs a hostile statement."""
    version = "11.4.5-MariaDB"
    trx = [[str(1000 + i), "RUNNING", "2026-12-08 09:59:00", 60, None, None, None, 10 + i, None, None, 1, 1, 2, 1, 1,
            "REPEATABLE READ", 0] for i in range(n)]

    def threads(sql):
        if "metadata lock" in sql:
            return ""
        return _batch([[None, 10 + i, "evil", "10.0.0.1:%d" % (1000 + i), "shop", "Query", 40, "User sleep",
                        _slow_statement(i, size)] for i in range(n)])

    return _LocksFakeConn(version, [
        ("SELECT @@version, @@performance_schema", _batch([[version, 0]])),
        ("information_schema.INNODB_TRX", _batch(trx)),
        ("performance_schema.data_lock_waits", ""), ("performance_schema.data_locks", ""),
        ("INNODB_LOCK_WAITS", ""), ("INNODB_LOCKS", ""),
        ("setup_instruments", _batch([["instrument", "YES"], ["global_instrumentation", "YES"],
                                      ["thread_instrumentation", "YES"], ["events_statements_current", "YES"]])),
        ("performance_schema.metadata_locks", ""), ("performance_schema.events_statements_current", ""),
        ("performance_schema.threads", threads), ("information_schema.PROCESSLIST", threads),
        ("METADATA_LOCK_INFO", ""), ("events_transactions_current", ""),
        ("SELECT USER(), CURRENT_USER()", _batch([["dba@localhost", "dba@%"]])),
        ("SHOW GRANTS", _batch([["GRANT PROCESS, CONNECTION_ADMIN ON *.* TO `dba`@`%`"]])),
        ("SHOW ENGINE INNODB STATUS", _batch([["InnoDB", "", ""]])),
    ])


class TestLocksAndInnoDBBudget(unittest.TestCase):
    def test_lock_report_cpu_over_500_hostile_sessions(self):
        conn = _lock_conn(500, 4096)
        t0 = _cpu()
        rep = locks.lock_report(conn, limit=500)
        cpu_s = _cpu() - t0
        # Unbounded redaction took 4.1 s of CPU here (r6); the budget stops at 0.5 s.
        self.assertLess(cpu_s, 2.0, "lock_report took %.2f s CPU" % cpu_s)
        self.assertEqual(len(rep["transactions"]), 500)
        omitted = [t for t in rep["transactions"] if t.get("info_omitted")]
        self.assertGreater(len(omitted), 0)
        for t in omitted:
            self.assertEqual(t["current_statement"], dbops.REDACT_OMITTED)
        kept = [t for t in rep["transactions"] if not t.get("info_omitted")]
        for t in kept:
            self.assertNotEqual(t["current_statement"], dbops.REDACT_OMITTED)
        note = [n for n in rep["notes"] if "omitted" in n and "redact" in n]
        self.assertEqual(len(note), 1, rep["notes"])

    def test_lock_report_redaction_error_fails_closed(self):
        conn = _lock_conn(3, 200)
        real = dbops.redact

        def boom(text, *a, **k):
            if "SLEEP" in str(text):
                raise RuntimeError("boom")
            return real(text, *a, **k)

        with mock.patch.object(dbops, "redact", boom):
            rep = locks.lock_report(conn, limit=500)
        self.assertNotIn("SLEEP", json.dumps(rep["transactions"]))
        for t in rep["transactions"]:
            self.assertEqual(t["current_statement"], dbops.REDACT_OMITTED)
            self.assertTrue(t["info_omitted"])

    def test_innodb_status_budget_and_error_fail_closed(self):
        secret = "innoBUDGETsecret9"
        status_text = (
            "=====================================\n"
            "2026-12-09 10:00:00 0x1 INNODB MONITOR OUTPUT\n"
            "=====================================\n"
            "Per second averages calculated from the last 10 seconds\n"
            "------------\nTRANSACTIONS\n------------\nTrx id counter 6010\n"
            "Purge done for trx's n:o < 6000 undo n:o < 0 state: running but idle\nHistory list length 5\n"
            "LIST OF TRANSACTIONS FOR EACH SESSION:\n"
            "---TRANSACTION 6004, ACTIVE 15 sec\n"
            "mysql tables in use 0, locked 0\n"
            "MySQL thread id 704, OS thread handle 4, query id 8004 localhost dba executing\n"
            "SET GLOBAL vsql_rest.jwt_secret = '%s'\n"
            "----------------------------\nEND OF INNODB MONITOR OUTPUT\n============================\n" % secret)
        with mock.patch.object(dbops, "REDACT_CPU_BUDGET_S", 0.0):
            rep = innodb_status.compute_report(status_text, {"version": "8.4.11"}, {"Uptime": "1000"}, raw=True)
        blob = json.dumps(rep)
        self.assertNotIn(secret, blob)
        trx = next(s for s in rep["sections"] if s["key"] == "transactions")["data"]["transactions"][0]
        self.assertEqual(trx["statement"], dbops.REDACT_OMITTED)
        self.assertTrue(trx["info_omitted"])
        self.assertEqual(rep["raw"]["text"], dbops.REDACT_OMITTED)
        self.assertTrue(rep["raw"]["omitted"])
        self.assertTrue(any("omitted" in n and "redact" in n for n in rep["notes"]), rep["notes"])
        with mock.patch.object(dbops, "redact", side_effect=RuntimeError("boom")):
            rep = innodb_status.compute_report(status_text, {"version": "8.4.11"}, {"Uptime": "1000"}, raw=True)
        self.assertNotIn(secret, json.dumps(rep))

    def test_innodb_status_cpu_is_bounded(self):
        head = ("=====================================\n2026-12-08 10:00:00 0x1 INNODB MONITOR OUTPUT\n"
                "=====================================\nPer second averages calculated from the last 10 seconds\n"
                "------------\nTRANSACTIONS\n------------\nTrx id counter 6010\n"
                "Purge done for trx's n:o < 6000 undo n:o < 0 state: running but idle\nHistory list length 5\n"
                "LIST OF TRANSACTIONS FOR EACH SESSION:\n")
        body = "".join("---TRANSACTION %d, ACTIVE 15 sec\nmysql tables in use 1, locked 1\n"
                       "MySQL thread id %d, OS thread handle 1, query id %d localhost evil User sleep\n%s\n"
                       % (7000 + i, 800 + i, 9000 + i, _slow_statement(i, 600))
                       for i in range(1500))
        text = head + body + ("----------------------------\nEND OF INNODB MONITOR OUTPUT\n"
                              "============================\n")
        for raw in (False, True):
            t0 = _cpu()
            rep = innodb_status.compute_report(text, {}, {}, raw=raw)
            cpu_s = _cpu() - t0
            # Unbounded: 2.0 s, 3.0 s with Raw (r6).
            self.assertLess(cpu_s, 1.5, "compute_report raw=%s took %.2f s CPU" % (raw, cpu_s))
            # The budget ran out before the document pass of the raw text.
            if raw:
                self.assertTrue(rep["raw"]["omitted"])
                self.assertEqual(rep["raw"]["text"], dbops.REDACT_OMITTED)


class TestN1StatementBlocks(unittest.TestCase):
    def test_locks_deadlock_raw_redacts_bare_set_after_odd_quote(self):
        secret = "tokDEADLOCKbare61"
        status = (
            "------------------------\nLATEST DETECTED DEADLOCK\n------------------------\n"
            "2026-12-09 09:59:55 0x1\n*** (1) TRANSACTION:\n"
            "TRANSACTION 6002, ACTIVE 5 sec starting index read\nmysql tables in use 1, locked 1\n"
            "MySQL thread id 702, OS thread handle 2, query id 8002 localhost app updating\n"
            "UPDATE notes SET body = 'unclosed quote cut by server\n"
            "*** (2) TRANSACTION:\nTRANSACTION 6003, ACTIVE 3 sec starting index read\n"
            "mysql tables in use 1, locked 1\n"
            "MySQL thread id 703, OS thread handle 3, query id 8003 localhost app updating\n"
            "SET GLOBAL vsql_sys_var_sensitive_test.api_token = %s\n"
            "*** WE ROLL BACK TRANSACTION (2)\n------------\nTRANSACTIONS\n------------\n" % secret)
        out = locks.parse_latest_deadlock(status)
        self.assertNotIn(secret, json.dumps(out))
        self.assertIn("SET GLOBAL vsql_sys_var_sensitive_test.api_token = [redacted]", out["raw"])
        self.assertIn("UPDATE notes SET body = 'unclosed quote cut by server", out["raw"])

    def test_status_blocks_cover_transactions_foreign_key_and_deadlock(self):
        lines = [
            "MySQL thread id 1, OS thread handle 1, query id 1 localhost app update",
            "SET GLOBAL vsql_rest.jwt_secret = a", "Foreign key constraint fails for table `s`.`c`:",
            "MariaDB thread id 2, OS thread handle 2, query id 2 localhost app updating",
            "UPDATE t SET a = 1", "WHERE id = 2", "*** (1) HOLDS THE LOCK(S):",
            "MySQL thread id 3, OS thread handle 3, query id 3 localhost app",
            "---TRANSACTION 7, ACTIVE 1 sec",
            "MySQL thread id 4, OS thread handle 4, query id 4 localhost app executing",
            "SELECT 1", "Trx read view will not see trx with id >= 9, sees < 9",
        ]
        self.assertEqual(locks.status_statement_blocks(lines), [(1, 2), (4, 6), (10, 11)])


class TestH1CredentialMessage(unittest.TestCase):
    GERMAN_1231 = "Variable '%s' kann nicht auf '%s' gesetzt werden"

    def test_german_1231_with_sql_text_null(self):
        secret = "jwtGERMANsecret55"
        for name in ("vsql_rest.jwt_secret", "vsql_sys_var_sensitive_test.api_token"):
            with self.subTest(name=name):
                conn = _sessions_conn([], history_rows=[[1, None, 1000000, 0, 0, 1, 1231,
                                                         self.GERMAN_1231 % (name, secret)]])
                hist = sessions.sessions_history(conn, 201)
                self.assertNotIn(secret, json.dumps(hist))
                self.assertEqual(hist["statements"][0]["message"], "ERROR 1231: " + dbops.CREDENTIAL_MESSAGE_OMITTED)

    def test_1231_naming_an_inventory_variable_with_unchanged_sql(self):
        secret = "jwtNAMEDsecret56"
        # The statement text was cut by the server before the SET (P_S marks a
        # cut text with "...", storage/perfschema/table_helper.cc:567-575).
        sql = "/* " + "x" * 40 + "..."
        conn = _sessions_conn([], history_rows=[[1, sql, 1000000, 0, 0, 1, 1231,
                                                 self.GERMAN_1231 % ("VSQL_REST.JWT_SECRET", secret)]])
        row = sessions.sessions_history(conn, 201)["statements"][0]
        self.assertEqual(row["message"], "ERROR 1231: " + dbops.CREDENTIAL_MESSAGE_OMITTED)
        self.assertNotIn(secret, row["message"])

    def test_1064_with_cut_sql_keeps_no_echo(self):
        tail = "cutECHOsecret57"
        sql = "SELECT 1; SET GLOBAL some_var = 'a" + "b" * 30 + "..."
        echo = ("You have an error in your SQL syntax; check the manual that corresponds to your MySQL server "
                "version for the right syntax to use near '%s' at line 1" % tail)
        conn = _sessions_conn([], history_rows=[[2, sql, 1000000, 0, 0, 1, 1064, echo]])
        row = sessions.sessions_history(conn, 201)["statements"][0]
        self.assertEqual(row["message"], "ERROR 1064: " + dbops.CREDENTIAL_MESSAGE_OMITTED)

    def test_other_errors_and_whole_sql_keep_the_server_message(self):
        msg = "Variable 'sort_buffer_size' can't be set to the value of 'x'"
        conn = _sessions_conn([], history_rows=[[3, "SET SESSION sort_buffer_size = 'x'", 1000000, 0, 0, 1,
                                                 1231, msg]])
        self.assertEqual(sessions.sessions_history(conn, 201)["statements"][0]["message"], msg)
        msg = "Table 'shop.t' doesn't exist"
        conn = _sessions_conn([], history_rows=[[4, None, 1000000, 0, 0, 1, 1146, msg]])
        self.assertEqual(sessions.sessions_history(conn, 201)["statements"][0]["message"], msg)


class TestH2ServerDigestOfRedactedStatement(unittest.TestCase):
    def test_top_report_drops_server_digest_of_redacted_digest_text(self):
        secret = "tokWEAKdigest58"
        server_digest = "ab" * 32
        plain_digest = "cd" * 32
        rows = [
            _digest_row("SET GLOBAL `vsql_rest` . `jwt_secret` = `%s`" % secret,
                        "SET GLOBAL vsql_rest.jwt_secret = %s" % secret, digest=server_digest),
            _digest_row("SELECT * FROM `shop` . `orders` WHERE `id` = ?",
                        "SELECT * FROM shop.orders WHERE id = 1", digest=plain_digest),
        ]
        rep = discover.top_report(_top_conn(rows), server_context=False)
        blob = json.dumps(rep)
        self.assertNotIn(secret, blob)
        self.assertNotIn(server_digest, blob)
        by_text = dict((r["digest_text"], r) for r in rep["statements"])
        redacted = by_text["SET GLOBAL `vsql_rest` . `jwt_secret` = [redacted]"]
        self.assertIsNone(redacted["digest"])
        self.assertTrue(redacted["digest_redacted"])
        plain = by_text["SELECT * FROM `shop` . `orders` WHERE `id` = ?"]
        self.assertEqual(plain["digest"], plain_digest)
        self.assertFalse(plain["digest_redacted"])


class TestP4ProxySQLDigestText(Home):
    def _admin_with(self, texts):
        conn = self.admin()
        for i, text in enumerate(texts):
            conn.db.execute("INSERT INTO stats.stats_mysql_query_digest VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (30, "shop", "app", "", "0x%016X" % (0xFEED00 + i), text, 3, 1792537332, 1792543106,
                             99999999 - i, 10, 20, 0, 1))
        return conn

    def test_read_digests_and_status_redact_inventory_secrets(self):
        quoted, bare = "jwtPROXYquoted59", "tokPROXYbare60"
        texts = ["SET GLOBAL vsql_rest.jwt_secret = '%s'" % quoted,
                 "SET GLOBAL vsql_sys_var_sensitive_test.api_token = %s" % bare]
        out = pd.read_digests(self._admin_with(texts))
        blob = json.dumps(out)
        self.assertNotIn(quoted, blob)
        self.assertNotIn(bare, blob)
        by_text = dict((d["digest_text"], d) for d in out["digests"])
        self.assertTrue(by_text["SET GLOBAL vsql_rest.jwt_secret = '[redacted]'"]["digest_text_redacted"])
        self.assertTrue(by_text["SET GLOBAL vsql_sys_var_sensitive_test.api_token = [redacted]"]
                        ["digest_text_redacted"])
        plain = by_text["SELECT @@hostname"]
        self.assertFalse(plain["digest_text_redacted"])
        # Placeholders stay placeholders.
        self.assertIn("SHOW GLOBAL VARIABLES LIKE ?", by_text)
        from test_chart_data import validate
        from test_proxysql_digests import DIGEST_SCHEMA, PROXY_SCHEMA
        validate(out, DIGEST_SCHEMA)
        report = proxysql.read_status(self._admin_with(texts))
        blob = json.dumps(report)
        self.assertNotIn(quoted, blob)
        self.assertNotIn(bare, blob)
        validate(report, PROXY_SCHEMA)


if __name__ == "__main__":
    unittest.main()
