"""VillageSQL last fix round (VSH-E): the raw SHOW ENGINE INNODB STATUS text is
redacted in pieces through the report's budget (V1), a statement's own
banner-like line cannot end its redaction early (V2), InnoDB primes the rows
it lists first, and a 1064 echo that is not part of the row's SQL is
omitted (hardening)."""
import json
import time
import unittest
from unittest import mock

from myflames import dbops, innodb_status, locks, sessions
from test_sensitive_lock_text import _LocksFakeConn
from test_sensitive_workload_text import _batch, _sessions_conn

_cpu = getattr(time, "thread_time", time.process_time)
SECRET = "S3cretVictim77"
BARE = "SET GLOBAL vsql_rest.jwt_secret = %s" % SECRET

# Record dump fields whose 30 bytes are slow to redact (probe v6): InnoDB
# prints 30 bytes of each field of a locked record
# (storage/innobase/rem/rem0rec.cc:1542-1547).
_SLOW_ASC = "SET PASSWORD=0b01\\\\,SET PASSWO"
_ORDINARY_ASC = "order 1042 shipped to Lisbon"


def _record(fields, asc=_SLOW_ASC, heap=2):
    out = ["Record lock, heap no %d PHYSICAL RECORD: n_fields %d; compact format; info bits 0" % (heap, fields)]
    out += [" %d: len 30; hex %s; asc %s; (total 1000 bytes);" % (i, asc.encode("utf-8").hex()[:60], asc)
            for i in range(fields)]
    return "\n".join(out)


def _deadlock_status(chars, statement="UPDATE t SET a = 1 WHERE id = 2", asc=_SLOW_ASC):
    """A status whose LATEST DETECTED DEADLOCK holds about *chars* characters
    of record dumps (probe v6, v10). *asc* is each field's text: the default
    is slow to redact; ordinary row text keeps its lines."""
    head = ("=====================================\n2026-12-09 10:00:00 0x1 INNODB MONITOR OUTPUT\n"
            "=====================================\nPer second averages calculated from the last 10 seconds\n"
            "------------------------\nLATEST DETECTED DEADLOCK\n------------------------\n"
            "2026-12-09 09:59:59 0x1\n*** (1) TRANSACTION:\nTRANSACTION 5001, ACTIVE 5 sec starting index read\n"
            "mysql tables in use 1, locked 1\nLOCK WAIT 2 lock struct(s), heap size 1128, 1 row lock(s)\n"
            "MySQL thread id 801, OS thread handle 1, query id 9001 localhost app updating\n%s\n"
            "*** (1) HOLDS THE LOCK(S):\n"
            "RECORD LOCKS space id 1 page no 4 n bits 72 index PRIMARY of table `shop`.`orders` trx id 5001 "
            "lock_mode X locks rec but not gap\n" % statement)
    recs, size = [], 0
    while size < chars:
        r = _record(200, asc=asc, heap=2 + len(recs))
        recs.append(r)
        size += len(r) + 1
    tail = ("\n*** (2) TRANSACTION:\nTRANSACTION 5002, ACTIVE 3 sec starting index read\n"
            "mysql tables in use 1, locked 1\n2 lock struct(s), heap size 1128, 1 row lock(s)\n"
            "MySQL thread id 802, OS thread handle 2, query id 9002 localhost app updating\n%s\n"
            "*** WE ROLL BACK TRANSACTION (2)\n------------\nTRANSACTIONS\n------------\nTrx id counter 6010\n"
            "Purge done for trx's n:o < 6000 undo n:o < 0 state: running but idle\nHistory list length 5\n"
            "LIST OF TRANSACTIONS FOR EACH SESSION:\n---TRANSACTION 421936571334256, not started\n"
            "0 lock struct(s), heap size 1128, 0 row lock(s)\n--------\nFILE I/O\n--------\n"
            "----------------------------\nEND OF INNODB MONITOR OUTPUT\n============================\n"
            % statement)
    return head + "\n".join(recs) + tail


def _locks_conn(status_text):
    version = "8.4.11"
    return _LocksFakeConn(version, [
        ("SELECT @@version, @@performance_schema", _batch([[version, 1]])),
        ("information_schema.INNODB_TRX", ""),
        ("performance_schema.data_lock_waits", ""), ("performance_schema.data_locks", ""),
        ("INNODB_LOCK_WAITS", ""), ("INNODB_LOCKS", ""),
        ("setup_instruments", _batch([["instrument", "YES"], ["global_instrumentation", "YES"],
                                      ["thread_instrumentation", "YES"], ["events_statements_current", "YES"]])),
        ("performance_schema.metadata_locks", ""), ("performance_schema.events_statements_current", ""),
        ("performance_schema.threads", ""), ("information_schema.PROCESSLIST", ""),
        ("METADATA_LOCK_INFO", ""), ("events_transactions_current", ""),
        ("SELECT USER(), CURRENT_USER()", _batch([["dba@localhost", "dba@%"]])),
        ("SHOW GRANTS", _batch([["GRANT PROCESS, CONNECTION_ADMIN ON *.* TO `dba`@`%`"]])),
        ("SHOW ENGINE INNODB STATUS", _batch([["InnoDB", "", status_text]])),
    ])


class _RecordingRedact(object):
    """Wrap dbops.redact and keep the length of every text it was given."""

    def __init__(self):
        self.real = dbops.redact
        self.sizes = []

    def __call__(self, text, *a, **k):
        self.sizes.append(len(text or ""))
        return self.real(text, *a, **k)


class TestV1RawTextInsideTheBudget(unittest.TestCase):
    def test_no_single_redaction_reads_the_whole_status(self):
        text = _deadlock_status(1000000)
        recorder = _RecordingRedact()
        with mock.patch.object(dbops, "redact", recorder):
            innodb_status.compute_report(text, {}, {}, raw=True)
        # One pass may read a piece (a record paragraph cut at a field line)
        # or one statement, never the document.
        self.assertLess(max(recorder.sizes), locks.STATUS_PIECE_CHARS + locks.STATUS_STATEMENT_MAX)

    def test_locks_deadlock_raw_is_cut_before_redaction(self):
        # Ordinary row text: redaction keeps its length, so the cut shows.
        text = _deadlock_status(1000000, asc=_ORDINARY_ASC)
        recorder = _RecordingRedact()
        with mock.patch.object(dbops, "redact", recorder):
            d = locks.parse_latest_deadlock(text)
        self.assertLess(max(recorder.sizes), locks.STATUS_PIECE_CHARS + locks.STATUS_STATEMENT_MAX)
        # Statements, then pieces of the raw text cut at RAW_DEADLOCK_CAP plus
        # one statement: never the 1 MB section.
        self.assertLess(sum(recorder.sizes), 3 * (locks.RAW_DEADLOCK_CAP + locks.STATUS_STATEMENT_MAX))
        self.assertTrue(d["raw_truncated"])
        self.assertEqual(len(d["raw"]), locks.RAW_DEADLOCK_CAP)

    def test_compute_report_raw_cpu_on_slow_record_dumps(self):
        text = _deadlock_status(1000000)
        with mock.patch.object(dbops, "REDACT_CPU_BUDGET_S", 0.05):
            t0 = _cpu()
            rep = innodb_status.compute_report(text, {}, {}, raw=True)
            cpu_s = _cpu() - t0
        # One pass over the document took 2.2 s here (probe v6), past any budget.
        self.assertLess(cpu_s, 0.6, "compute_report raw=True took %.2f s CPU" % cpu_s)
        self.assertTrue(rep["raw"]["omitted"])
        self.assertIn(dbops.REDACT_OMITTED, rep["raw"]["text"])
        self.assertTrue(any("raw output" in n and "omitted" in n for n in rep["notes"]), rep["notes"])

    def test_lock_report_cpu_on_slow_record_dumps(self):
        conn = _locks_conn(_deadlock_status(1000000))
        with mock.patch.object(dbops, "REDACT_CPU_BUDGET_S", 0.05):
            t0 = _cpu()
            rep = locks.lock_report(conn, limit=500)
            cpu_s = _cpu() - t0
        # The deadlock text took 1.2 s outside the budget here (probe v10).
        self.assertLess(cpu_s, 0.6, "lock_report took %.2f s CPU" % cpu_s)
        d = rep["deadlock"]
        self.assertTrue(d["raw_truncated"])
        self.assertTrue(d["raw_omitted"] or len(d["raw"]) == locks.RAW_DEADLOCK_CAP)

    def test_lock_report_uses_one_budget(self):
        made = []
        real = dbops.RedactBudget

        class Counting(real):
            def __init__(self, *a, **k):
                made.append(self)
                real.__init__(self, *a, **k)

        conn = _locks_conn(_deadlock_status(1000))
        with mock.patch.object(dbops, "RedactBudget", Counting):
            rep = locks.lock_report(conn, limit=500)
        self.assertTrue(rep["deadlock"]["transactions"])
        self.assertEqual(len(made), 1)

    def test_omitted_deadlock_raw_keeps_its_flag_and_note(self):
        conn = _locks_conn(_deadlock_status(1000, statement=BARE))
        with mock.patch.object(dbops, "REDACT_CPU_BUDGET_S", 0.0):
            rep = locks.lock_report(conn, limit=500)
        d = rep["deadlock"]
        self.assertNotIn(SECRET, json.dumps(rep))
        self.assertEqual(d["raw"], dbops.REDACT_OMITTED)
        self.assertTrue(d["raw_omitted"])
        self.assertTrue(any("deadlock" in n and "omitted" in n for n in rep["notes"]), rep["notes"])
        # InnoDB status reads the deadlock without its raw text.
        rep = innodb_status.compute_report(_deadlock_status(1000), {}, {}, raw=False)
        deadlock = next(s for s in rep["sections"] if s["key"] == "deadlock")["data"]
        self.assertNotIn("raw_omitted", deadlock)

    def test_ordinary_text_keeps_its_lines(self):
        text = _deadlock_status(20000, statement="UPDATE t SET a = 1 WHERE id = 2", asc=_ORDINARY_ASC)
        rep = innodb_status.compute_report(text, {}, {}, raw=True)
        self.assertFalse(rep["raw"]["omitted"])
        self.assertEqual(rep["raw"]["text"].count("\n"), text.count("\n"))
        self.assertIn("MySQL thread id 801, OS thread handle 1, query id 9001 localhost app updating\n"
                      "UPDATE t SET a = 1 WHERE id = 2\n", rep["raw"]["text"])


# Statements whose own text has a line that looks like a server line before
# the SET (probe v2, part 3).
_OWN_BANNERS = [
    "/*\n----------\n rotate the key\n----------\n*/\n" + BARE,
    "/*\n==========\n*/ " + BARE,
    "/*\n*** rotate ***\n*/ " + BARE,
    "/*\n----------\n*/\nSET PERSIST vsql_sys_var_sensitive_test.api_token = %s" % SECRET,
    "/*\n----------\n rotate the key's\n----------\n*/\n" + BARE,
]


def _transactions_status(statement, product="MySQL"):
    return ("=====================================\n2026-12-09 10:00:00 0x1 INNODB MONITOR OUTPUT\n"
            "=====================================\nPer second averages calculated from the last 10 seconds\n"
            "------------\nTRANSACTIONS\n------------\nTrx id counter 6010\n"
            "Purge done for trx's n:o < 6000 undo n:o < 0 state: running but idle\nHistory list length 5\n"
            "LIST OF TRANSACTIONS FOR EACH SESSION:\n"
            "---TRANSACTION 6003, ACTIVE 9 sec\nmysql tables in use 1, locked 1\n"
            "%s thread id 703, OS thread handle 3, query id 8003 localhost app User sleep\nSELECT SLEEP(100)\n"
            "---TRANSACTION 6004, ACTIVE 1 sec\nmysql tables in use 0, locked 0\n"
            "%s thread id 704, OS thread handle 4, query id 8004 localhost dba executing\n%s\n"
            "--------\nFILE I/O\n--------\n----------------------------\nEND OF INNODB MONITOR OUTPUT\n"
            "============================\n" % (product, product, statement))


def _deadlock_text(statement, product="MySQL"):
    return ("------------------------\nLATEST DETECTED DEADLOCK\n------------------------\n"
            "2026-12-09 09:59:59 0x1\n*** (1) TRANSACTION:\nTRANSACTION 5001, ACTIVE 5 sec starting index read\n"
            "mysql tables in use 1, locked 1\nLOCK WAIT 2 lock struct(s), heap size 1128, 1 row lock(s)\n"
            "%s thread id 801, OS thread handle 1, query id 9001 localhost app's User sleep\nSELECT 'it\n"
            "*** (1) WAITING FOR THIS LOCK TO BE GRANTED:\n"
            "RECORD LOCKS space id 1 page no 4 n bits 72 index PRIMARY of table `shop`.`orders` trx id 5001 "
            "lock_mode X locks rec but not gap waiting\n"
            "*** (2) TRANSACTION:\nTRANSACTION 5002, ACTIVE 3 sec starting index read\n"
            "mysql tables in use 1, locked 1\n2 lock struct(s), heap size 1128, 1 row lock(s)\n"
            "%s thread id 802, OS thread handle 2, query id 9002 localhost dba updating\n%s\n"
            "*** WE ROLL BACK TRANSACTION (2)\n------------\nTRANSACTIONS\n------------\n"
            % (product, product, statement))


class TestV2BannerLinesInsideAStatement(unittest.TestCase):
    def test_raw_innodb_status_hides_the_value(self):
        for product in ("MySQL", "MariaDB"):
            for statement in _OWN_BANNERS:
                with self.subTest(product=product, statement=statement):
                    rep = innodb_status.compute_report(_transactions_status(statement, product), {}, {}, raw=True)
                    self.assertNotIn(SECRET, json.dumps(rep))

    def test_locks_and_innodb_deadlock_raw_hide_the_value(self):
        for product in ("MySQL", "MariaDB"):
            for statement in _OWN_BANNERS:
                with self.subTest(product=product, statement=statement):
                    text = _deadlock_text(statement, product)
                    self.assertNotIn(SECRET, json.dumps(locks.parse_latest_deadlock(text)))
                    rep = innodb_status.compute_report(text, {}, {}, raw=True)
                    self.assertNotIn(SECRET, json.dumps(rep))


class TestInnoDBPrimesListedRowsFirst(unittest.TestCase):
    def test_listed_transactions_keep_text_when_the_budget_runs_out(self):
        from test_sensitive_budget_digest import _slow_statement
        head = ("=====================================\n2026-12-09 10:00:00 0x1 INNODB MONITOR OUTPUT\n"
                "=====================================\nPer second averages calculated from the last 10 seconds\n"
                "------------\nTRANSACTIONS\n------------\nTrx id counter 6010\n"
                "Purge done for trx's n:o < 6000 undo n:o < 0 state: running but idle\nHistory list length 5\n"
                "LIST OF TRANSACTIONS FOR EACH SESSION:\n")
        # The 20 oldest transactions (the listed ones) run the longest
        # statements; 400 younger ones run shorter statements that are slow to
        # redact, so a shortest-first budget spends itself on rows not listed.
        body = []
        for i in range(420):
            listed = i < innodb_status.TOP_TRANSACTIONS
            body.append("---TRANSACTION %d, ACTIVE %d sec\nmysql tables in use 1, locked 1\n"
                        "MySQL thread id %d, OS thread handle 1, query id %d localhost app User sleep\n%s\n"
                        % (7000 + i, 5000 - i if listed else 10, 800 + i, 9000 + i,
                           _slow_statement(i, 590 if listed else 400)))
        text = head + "".join(body) + ("----------------------------\nEND OF INNODB MONITOR OUTPUT\n"
                                       "============================\n")
        with mock.patch.object(dbops, "REDACT_CPU_BUDGET_S", 0.25):
            rep = innodb_status.compute_report(text, {}, {}, raw=False)
        listed = next(s for s in rep["sections"] if s["key"] == "transactions")["data"]["transactions"]
        self.assertEqual(len(listed), innodb_status.TOP_TRANSACTIONS)
        self.assertEqual([t for t in listed if t["info_omitted"]], [])

    def test_deadlock_and_foreign_key_statements_are_primed_first(self):
        status = _deadlock_status(0, statement="UPDATE t SET a = 1 WHERE id = 2 /* %s */" % ("y" * 500))
        status = status.replace("LIST OF TRANSACTIONS FOR EACH SESSION:\n", "LIST OF TRANSACTIONS FOR EACH SESSION:\n" + "".join(
            "---TRANSACTION %d, not started\n0 lock struct(s), heap size 1128, 0 row lock(s)\n"
            "MySQL thread id %d, OS thread handle 1, query id %d localhost app executing\nSELECT %d\n"
            % (7000 + i, 900 + i, 9900 + i, i) for i in range(5)))
        recorder = _RecordingRedact()
        with mock.patch.object(dbops, "redact", recorder):
            innodb_status.compute_report(status, {}, {}, raw=False)
        # The deadlock's statements (the longest here) come before the shorter
        # statements of sessions with no transaction started (not listed).
        self.assertGreater(recorder.sizes[0], 500)


class TestH1ParseErrorEchoOutsideTheSql(unittest.TestCase):
    ECHO = ("You have an error in your SQL syntax; check the manual that corresponds to your MySQL server "
            "version for the right syntax to use near '%s' at line 1")

    def test_prepare_from_variable_omits_the_echo(self):
        tail = "SET GLOBAL some_var = 'echoPREPARE59'"
        conn = _sessions_conn([], history_rows=[[1, "PREPARE s FROM @sql", 1000000, 0, 0, 1, 1064,
                                                 self.ECHO % tail]])
        row = sessions.sessions_history(conn, 201)["statements"][0]
        self.assertEqual(row["message"], "ERROR 1064: " + dbops.CREDENTIAL_MESSAGE_OMITTED)

    def test_echo_inside_the_sql_keeps_the_message(self):
        sql = "SELECT * FORM t WHERE id = 1"
        message = self.ECHO % "FORM t WHERE id = 1"
        conn = _sessions_conn([], history_rows=[[2, sql, 1000000, 0, 0, 1, 1064, message]])
        row = sessions.sessions_history(conn, 201)["statements"][0]
        self.assertEqual(row["message"], message)
        # MariaDB ends an echo longer than 80 characters with "..."
        # (sql/share/errmsg-utf8.txt, ER_PARSE_ERROR "%-.80sT").
        sql = "SELECT * FORM t WHERE " + " AND ".join("c%d = %d" % (i, i) for i in range(20))
        message = self.ECHO % (sql[14:14 + 80] + "...")
        conn = _sessions_conn([], history_rows=[[3, sql, 1000000, 0, 0, 1, 1064, message]])
        row = sessions.sessions_history(conn, 201)["statements"][0]
        self.assertEqual(row["message"], message)


if __name__ == "__main__":
    unittest.main()
