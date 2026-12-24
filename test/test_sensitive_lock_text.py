"""Tests for sensitive statement redaction in kill-1.0, Locks reports, and InnoDB status."""
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from _reviewed_replay import UUID, evidence_body, evidence_call, evidence_options, recorded_body
from myflames import dbops, innodb_status, locks, ui
from myflames.review_tokens import ReviewTokens
from myflames.workspace_store import WorkspaceStore


def _batch(rows):
    def cell(value):
        if value is None:
            return "NULL"
        return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace("\t", "\\t")

    return "".join("\t".join(cell(v) for v in row) + "\n" for row in rows)


class _KillFakeConn(object):
    def __init__(self, target_row, after_row=None, target_trx=None, after_trx=None,
                 last_stmt=None, version="8.4.11"):
        self.version = version
        self.target_row = target_row
        self.after_row = after_row
        self.target_trx = target_trx
        self.after_trx = after_trx
        self.last_stmt = last_stmt
        self.killed = False
        self.sent = []
        self.host = "127.0.0.1"
        self.port = 3306
        self.user = "dba"
        self.ssl_mode = "DISABLED"
        self.ssl_ca = None
        self.ssh_host = None
        self.ssh_user = None
        self.ssh_port = None
        self._identity_vals = {
            "version": version, "server_uuid": UUID, "wsrep_on": "OFF", "wsrep_provider": "none",
        }

    def _dispatch(self, sql):
        if "SELECT @@version, @@performance_schema" in sql:
            return _batch([[self.version, 1]])
        if "SELECT @@global.server_uuid" in sql or "SELECT @@server_uuid" in sql:
            return _batch([[UUID, "OFF", None]])
        if "FROM performance_schema.threads" in sql:
            row = self.after_row if self.killed else self.target_row
            if row is None:
                return ""
            if "@@server_uuid" in sql:
                return _batch([list(row) + [UUID, "OFF", None]])
            return _batch([list(row)])
        if "information_schema.INNODB_TRX" in sql:
            if "trx_mysql_thread_id = 0" in sql:
                return ""
            trx = self.after_trx if self.killed else self.target_trx
            return _batch([trx]) if trx else ""
        if "events_statements_current" in sql:
            return _batch([[self.last_stmt]]) if self.last_stmt else ""
        if "KILL " in sql:
            self.killed = True
            self.sent.append(sql)
            return ""
        raise AssertionError("unexpected SQL: " + sql)

    @evidence_options
    def run(self, sql, extra_flags=None, timeout=None):
        body, marker = evidence_body(sql)
        return evidence_call(lambda: self._dispatch(body), marker, self._identity_vals) if marker else self._dispatch(body)

    def run_write(self, sql, extra_flags=None, timeout=None):
        return self.run(recorded_body(sql), extra_flags=extra_flags, timeout=timeout)

    def server_version(self):
        return self.version

    def is_mariadb(self):
        return "mariadb" in self.version.lower()


class _BulkKillFakeConn(object):
    def __init__(self, statement, after_statement=None):
        self.statement = statement
        self.after_statement = statement if after_statement is None else after_statement
        self.killed = set()
        self._identity_vals = {
            "version": "8.4.11", "server_uuid": UUID, "wsrep_on": "OFF", "wsrep_provider": "none",
        }

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def _dispatch(self, sql):
        if "SELECT @@version, @@performance_schema" in sql:
            return _batch([["8.4.11", 1]])
        if "SELECT @@server_uuid" in sql:
            return _batch([[UUID, "OFF", None]])
        if locks.KILL_TAG in sql:
            self.killed.add(int(sql.rsplit(" ", 1)[1]))
            return ""
        if "information_schema.INNODB_TRX" in sql:
            return ""
        if "FROM performance_schema.threads" in sql:
            if "PROCESSLIST_ID IN (" in sql:
                if self.after_statement is None:
                    return ""
                return _batch([
                    [100 + cid, cid, "app", "10.0.0.5:40001", "shop", "Query", 12, "executing", self.after_statement]
                    for cid in sorted(self.killed)
                ])
            cid = int(re.search(r"PROCESSLIST_ID = (\d+)", sql).group(1))
            row = [100 + cid, cid, "app", "10.0.0.5:40001", "shop", "Query", 12, "executing", self.statement, 999]
            if "@@server_uuid" in sql:
                row += [UUID, "OFF", None]
            return _batch([row])
        raise AssertionError("unexpected SQL: " + sql)

    @evidence_options
    def run(self, sql, extra_flags=None, timeout=None):
        body, marker = evidence_body(sql)
        return evidence_call(lambda: self._dispatch(body), marker, self._identity_vals) if marker else self._dispatch(body)

    def run_write(self, sql, extra_flags=None, timeout=None):
        return self.run(recorded_body(sql), extra_flags=extra_flags, timeout=timeout)


class _LocksFakeConn(object):
    def __init__(self, version, responses):
        self.version = version
        self.responses = list(responses)
        self.host = "127.0.0.1"
        self.port = 3306
        self.user = "dba"
        self.ssl_mode = "DISABLED"
        self.ssl_ca = None
        self.ssh_host = None
        self.ssh_user = None
        self.ssh_port = None

    def run(self, sql, extra_flags=None, timeout=None):
        for needle, result in self.responses:
            if needle in sql:
                return result(sql) if callable(result) else result
        raise AssertionError("unexpected SQL: " + sql)

    def server_version(self):
        return self.version

    def is_mariadb(self):
        return "mariadb" in self.version.lower()


def _make_expect(connection, user="app", host="10.0.0.5:40301", trx_started=None, ps_thread_id=None):
    return {
        "user": user,
        "host": host,
        "trx_started": trx_started,
        "ps_thread_id": ps_thread_id,
        "connection_identity": dbops.connection_identity(connection, dbops.connection_safety()),
        "server_identity": {"server_uuid": UUID},
    }


class TestSensitiveKillResult(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(os.environ, {
            "HOME": self.temp.name,
            "USERPROFILE": self.temp.name,
            "MYFLAMES_SECRET_BACKEND": "vault",
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MYFLAMES_VAULT_PASSPHRASE", None)
        self.store = WorkspaceStore(Path(self.temp.name) / "ws.db")
        self.connection = {"host": "127.0.0.1", "port": 3306, "user": "dba", "ssl_mode": "DISABLED"}

    def test_single_kill_query_redacts_target_and_after_and_keeps_still_stopping(self):
        secret = "jwtKillSecret111"
        stmt = "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret
        row = [77, 301, "app", "10.0.0.5:40301", "shop", "Query", 20, "executing", stmt, 99]
        conn = _KillFakeConn(target_row=row, after_row=row)
        audit = dbops.AuditTrail(self.store, "kill_query", "ui", connection=self.connection)
        res = locks.kill_session(
            conn, 301, mode="query", settle_s=0, confirmed=True, audit=audit,
            expect=_make_expect(self.connection),
        )
        self.assertEqual(res["status"], "killed")
        self.assertIn("The statement is still stopping", res["message"])
        self.assertNotIn(secret, json.dumps(res))
        self.assertNotIn(secret, json.dumps(self.store.audit_records()))
        self.assertEqual(res["target"]["info"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")
        self.assertEqual(res["after"]["statement"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")

    def test_single_kill_query_different_secret_after_uses_raw_comparison(self):
        secret1 = "jwtBeforeSecret111"
        secret2 = "jwtAfterSecret222"
        before_row = [77, 301, "app", "10.0.0.5:40301", "shop", "Query", 20, "executing",
                      "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret1, 99]
        after_row = [77, 301, "app", "10.0.0.5:40301", "shop", "Query", 1, "executing",
                     "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret2, 99]
        trx = ["1837", "RUNNING", "2026-12-08 10:00:00", 20, 2, 1]
        conn = _KillFakeConn(target_row=before_row, after_row=after_row, target_trx=trx, after_trx=trx)
        audit = dbops.AuditTrail(self.store, "kill_query", "ui", connection=self.connection)
        res = locks.kill_session(
            conn, 301, mode="query", settle_s=0, confirmed=True, audit=audit,
            expect=_make_expect(self.connection, trx_started="2026-12-08 10:00:00"),
        )
        self.assertEqual(res["status"], "killed")
        self.assertIn("Stopped the running statement on connection 301", res["message"])
        self.assertNotIn("still stopping", res["message"])
        blob = json.dumps(res) + json.dumps(self.store.audit_records())
        self.assertNotIn(secret1, blob)
        self.assertNotIn(secret2, blob)
        self.assertEqual(res["target"]["info"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")
        self.assertEqual(res["after"]["statement"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")

    def test_single_kill_refuses_own_session_by_id_and_redacts_target(self):
        # The comment does not decide: connection 301 is refused because
        # myflames opened it (own_sessions), and the target stays redacted.
        secret = "jwtOwnPrefix333"
        stmt = "/*myflames:top*/ SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret
        row = [77, 301, "app", "10.0.0.5:40301", "shop", "Query", 20, "executing", stmt, 99]
        conn = _KillFakeConn(target_row=row)
        from myflames import own_sessions

        class Owner(object):
            def own_connection(self):
                return own_sessions.endpoint(conn), 301
        owner = Owner()
        own_sessions.track(owner)
        audit = dbops.AuditTrail(self.store, "kill_query", "ui", connection=self.connection)
        res = locks.kill_session(
            conn, 301, mode="query", settle_s=0, confirmed=True, audit=audit,
            expect=_make_expect(self.connection),
        )
        del owner
        self.assertEqual(res["status"], "refused")
        self.assertIn("myflames opened", res["message"])
        self.assertNotIn(secret, json.dumps(res))
        self.assertNotIn(secret, json.dumps(self.store.audit_records()))
        self.assertEqual(res["target"]["info"], "/*myflames:top*/ SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")

    def test_single_kill_xa_prepared_uses_raw_last_statement(self):
        row = [77, 301, "app", "10.0.0.5:40301", "shop", "Sleep", 20, "", None, 99]
        conn = _KillFakeConn(target_row=row, last_stmt="XA PREPARE 'xid_raw_1'")
        audit = dbops.AuditTrail(self.store, "kill", "ui", connection=self.connection)
        res = locks.kill_session(
            conn, 301, mode="connection", settle_s=0, confirmed=True, audit=audit,
            expect=_make_expect(self.connection),
        )
        self.assertEqual(res["status"], "refused")
        self.assertIn("XA PREPARE", res["message"])
        self.assertEqual(res["target"]["xa_prepared"]["xid"], "'xid_raw_1'")

    def test_single_kill_preserves_info_truncated_on_long_secret(self):
        long_secret = "S" * 1100
        stmt = "SET GLOBAL vsql_rest.jwt_secret = '%s'" % long_secret
        row = [77, 301, "app", "10.0.0.5:40301", "shop", "Query", 20, "executing", stmt, 99]
        conn = _KillFakeConn(target_row=row, after_row=None)
        res = locks.kill_session(
            conn, 301, mode="query", settle_s=0, confirmed=True,
            expect=_make_expect(self.connection),
        )
        self.assertEqual(res["status"], "killed")
        self.assertTrue(res["target"]["info_truncated"])
        self.assertNotIn(long_secret, json.dumps(res))
        self.assertEqual(res["target"]["info"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")

    def test_bulk_kill_redacts_after_statement_and_keeps_still_stopping(self):
        secret = "jwtBulkSecret444"
        stmt = "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret
        workspace = SimpleNamespace(store=self.store, review_tokens=ReviewTokens())
        conn_cfg = {"host": "127.0.0.1", "port": 3306, "user": "dba", "password": "conn-password"}
        identity = ui._review_identity(conn_cfg, workspace)
        body = {
            "connection": conn_cfg,
            "mode": "query",
            "confirmed": True,
            "targets": [{
                "connection_id": 1,
                "expect": {
                    "user": "app", "host": "10.0.0.5:40001", "ps_thread_id": 101,
                    "connection_identity": identity, "server_identity": {"server_uuid": UUID},
                },
            }],
        }
        body["review_token"] = ui._bulk_kill_prepare(body, workspace)["review_token"]
        fake_conn = _BulkKillFakeConn(stmt, after_statement=stmt)
        with mock.patch("myflames.connector.MySQLConnection", return_value=fake_conn):
            response = ui._bulk_kill_response(body, workspace)
        self.assertEqual(response["killed"], 1)
        row = response["results"][0]
        self.assertEqual(row["status"], "killed")
        self.assertIn("The statement is still stopping", row["message"])
        self.assertEqual(row["after"]["statement"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")
        self.assertNotIn(secret, json.dumps(response))
        self.assertNotIn(secret, json.dumps(self.store.audit_records()))

    def test_bulk_kill_query_different_secret_after_uses_raw_comparison(self):
        secret1 = "jwtBulkBefore111"
        secret2 = "jwtBulkAfter222"
        stmt1 = "UPDATE accounts SET password = '%s' WHERE id = 1" % secret1
        stmt2 = "UPDATE accounts SET password = '%s' WHERE id = 1" % secret2
        self.assertEqual(dbops.redact(stmt1), dbops.redact(stmt2))
        workspace = SimpleNamespace(store=self.store, review_tokens=ReviewTokens())
        conn_cfg = {"host": "127.0.0.1", "port": 3306, "user": "dba", "password": "conn-password"}
        identity = ui._review_identity(conn_cfg, workspace)
        body = {
            "connection": conn_cfg,
            "mode": "query",
            "confirmed": True,
            "targets": [{
                "connection_id": 1,
                "expect": {
                    "user": "app", "host": "10.0.0.5:40001", "ps_thread_id": 101,
                    "connection_identity": identity, "server_identity": {"server_uuid": UUID},
                },
            }],
        }
        body["review_token"] = ui._bulk_kill_prepare(body, workspace)["review_token"]
        fake_conn = _BulkKillFakeConn(stmt1, after_statement=stmt2)
        with mock.patch("myflames.connector.MySQLConnection", return_value=fake_conn):
            response = ui._bulk_kill_response(body, workspace)
        self.assertEqual(response["killed"], 1)
        row = response["results"][0]
        self.assertEqual(row["status"], "killed")
        self.assertIn("Stopped the running statement on connection 1", row["message"])
        self.assertNotIn("still stopping", row["message"])
        self.assertEqual(row["after"]["statement"], "UPDATE accounts SET password = '[redacted]' WHERE id = 1")
        self.assertEqual(row["after"]["statement_token"], locks.statement_token(stmt2))
        self.assertNotEqual(locks.statement_token(stmt1), locks.statement_token(stmt2))
        blob = json.dumps(response) + json.dumps(self.store.audit_records())
        self.assertNotIn(secret1, blob)
        self.assertNotIn(secret2, blob)

    def test_statement_token_format_cut_parity_and_report_rows(self):
        from myflames import sessions as sessions_mod
        from test_sensitive_workload_text import _sessions_conn

        self.assertIsNone(locks.statement_token(None))
        self.assertIsNone(locks.statement_token(""))
        # A lone surrogate (text decoded from JSON) never breaks a report.
        self.assertRegex(locks.statement_token("SELECT '\ud800'"), r"^[0-9a-f]{32}$")
        full = "UPDATE orders SET note = CONCAT(note, 'x') WHERE id IN (" + ", ".join(str(i) for i in range(1, 400)) + ")"
        cut = full.encode("utf-8")[:1024].decode("utf-8")
        self.assertGreater(len(full), 1500)
        tok_full = locks.statement_token(full)
        tok_cut = locks.statement_token(cut)
        self.assertRegex(tok_full, r"^[0-9a-f]{32}$")
        self.assertEqual(tok_full, tok_cut)
        # Multi-byte UTF-8 boundary past 1,000 bytes still matches across a 1,024-byte cut.
        utf8_full = "SELECT '" + ("a" * 985) + "éééé" + ("z" * 200) + "'"
        utf8_cut = utf8_full.encode("utf-8")[:1024].decode("utf-8", errors="ignore")
        self.assertEqual(locks.statement_token(utf8_full), locks.statement_token(utf8_cut))

        # kill-1.0 target and after carry statement_token built from raw text before cut/redaction.
        row_before = [77, 301, "app", "10.0.0.5:40301", "shop", "Query", 20, "updating", cut, 99]
        conn = _KillFakeConn(target_row=row_before, after_row=row_before)
        res = locks.kill_session(
            conn, 301, mode="query", settle_s=0, confirmed=True,
            expect=_make_expect(self.connection),
        )
        self.assertEqual(res["target"]["statement_token"], tok_full)
        self.assertEqual(res["after"]["statement_token"], tok_full)
        self.assertIn("still stopping", res["message"])

        # sessions-1.0 rows carry statement_token built from raw text before redaction.
        secret_stmt = "SET GLOBAL vsql_rest.jwt_secret = 'sessTokenSecret99'"
        pl_rows = [
            [41, "app", "10.0.0.5:40301", "shop", "Query", 20, "updating", full, len(full)],
            [42, "app", "10.0.0.5:40302", "shop", "Query", 10, "executing", secret_stmt, len(secret_stmt)],
            [43, "app", "10.0.0.5:40303", "shop", "Sleep", 5, "", None, None],
        ]
        sconn = _sessions_conn(pl_rows, pl_rows=[r[:8] for r in pl_rows])
        rep = sessions_mod.sessions_report(sconn, source_mode="show_processlist", active_only=False)
        by_id = {s["id"]: s for s in rep["sessions"]}
        self.assertEqual(by_id[41]["statement_token"], tok_full)
        self.assertEqual(by_id[42]["statement_token"], locks.statement_token(secret_stmt))
        self.assertNotIn("sessTokenSecret99", json.dumps(rep))
        self.assertIsNone(by_id[43]["statement_token"])

        # locks-1.1 rows (blocking_tree, transactions, ddl_waits.blockers) carry raw-built statement_token.
        raw_blocker = "UPDATE accounts SET password = 'lockTokSecret1' WHERE id = 1"
        raw_waiter = "ALTER TABLE accounts ADD COLUMN c INT"
        thread_rows = [
            [101, 801, "app", "10.0.0.5:40801", "shop", "Query", 20, "updating", raw_blocker],
            [102, 802, "app", "10.0.0.5:40802", "shop", "Query", 15, "Waiting for table metadata lock", raw_waiter],
        ]
        lock_conn = _LocksFakeConn("8.4.11", [
            ("SELECT @@version, @@performance_schema", _batch([["8.4.11", 1]])),
            ("information_schema.INNODB_TRX", _batch([
                ["501", "RUNNING", "2026-12-08 10:00:00", 20, None, None, None, 801, raw_blocker, None, 1, 1, 1, 2, 1, "REPEATABLE READ", 0],
            ])),
            ("performance_schema.data_lock_waits", ""),
            ("performance_schema.data_locks", ""),
            ("setup_instruments", _batch([
                ["instrument", "YES"],
                ["global_instrumentation", "YES"],
                ["thread_instrumentation", "YES"],
                ["events_statements_current", "YES"],
            ])),
            ("performance_schema.metadata_locks", _batch([
                ["TABLE", "shop", "accounts", "SHARED_WRITE", "TRANSACTION", "GRANTED", "sql_parse.cc:1", 101, 801],
                ["TABLE", "shop", "accounts", "EXCLUSIVE", "TRANSACTION", "PENDING", "sql_parse.cc:2", 102, 802],
            ])),
            ("performance_schema.events_statements_current", ""),
            ("performance_schema.threads", lambda sql: _batch([thread_rows[1]]) if "metadata lock" in sql else _batch(thread_rows)),
            ("events_transactions_current", ""),
            ("SELECT USER(), CURRENT_USER()", _batch([["dba@localhost", "dba@%"]])),
            ("SHOW GRANTS", _batch([["GRANT PROCESS, CONNECTION_ADMIN ON *.* TO `dba`@`%`"]])),
            ("SHOW ENGINE INNODB STATUS", ""),
        ])
        lrep = locks.lock_report(lock_conn)
        self.assertNotIn("lockTokSecret1", json.dumps(lrep))
        self.assertEqual(lrep["transactions"][0]["statement_token"], locks.statement_token(raw_blocker))
        self.assertEqual(lrep["blocking_tree"][0]["statement_token"], locks.statement_token(raw_blocker))
        self.assertEqual(lrep["ddl_waits"][0]["blockers"][0]["statement_token"], locks.statement_token(raw_blocker))

    def test_single_kill_redacts_bare_identifier_secret(self):
        secret = "jwtBareKill555"
        stmt = "SET GLOBAL vsql_rest.jwt_secret = %s" % secret
        row = [77, 301, "app", "10.0.0.5:40301", "shop", "Query", 20, "executing", stmt, 99]
        conn = _KillFakeConn(target_row=row, after_row=row)
        res = locks.kill_session(
            conn, 301, mode="query", settle_s=0, confirmed=True,
            expect=_make_expect(self.connection),
        )
        self.assertEqual(res["status"], "killed")
        self.assertIn("The statement is still stopping", res["message"])
        self.assertNotIn(secret, json.dumps(res))
        self.assertEqual(res["target"]["info"], "SET GLOBAL vsql_rest.jwt_secret = [redacted]")
        self.assertEqual(res["after"]["statement"], "SET GLOBAL vsql_rest.jwt_secret = [redacted]")


class TestSensitiveLocksReport(unittest.TestCase):
    def test_lock_report_redacts_all_statement_projections_and_keeps_raw_checks(self):
        s_blocker_last = "secretBlockerLast101"
        s_waiter_info = "secretWaiterInfo102"
        s_trx_query = "secretTrxQuery103"
        s_ddl = "secretDdlStmt104"
        s_queued_exact = "secretQueuedExact105"
        s_dl_1 = "secretDeadlock106"
        s_dl_2 = "secretDeadlock107"
        s_bare = "secretBareLock108"
        s_long = "L" * 1100

        deadlock_status = (
            "=====================================\n"
            "2026-12-08 10:00:00 0x1 INNODB MONITOR OUTPUT\n"
            "=====================================\n"
            "------------------------\n"
            "LATEST DETECTED DEADLOCK\n"
            "------------------------\n"
            "2026-12-08 09:59:59 0x1\n"
            "*** (1) TRANSACTION:\n"
            "TRANSACTION 5001, ACTIVE 5 sec starting index read\n"
            "mysql tables in use 1, locked 1\n"
            "LOCK WAIT 2 lock struct(s), heap size 1128, 1 row lock(s)\n"
            "MySQL thread id 801, OS thread handle 1, query id 9001 localhost app updating\n"
            "SET GLOBAL vsql_rest.jwt_secret = '%s'\n"
            "*** (1) HOLDS THE LOCK(S):\n"
            "RECORD LOCKS space id 1 page no 4 n bits 72 index PRIMARY of table `shop`.`orders` trx id 5001 lock_mode X locks rec but not gap\n"
            "*** (1) WAITING FOR THIS LOCK TO BE GRANTED:\n"
            "RECORD LOCKS space id 1 page no 4 n bits 72 index PRIMARY of table `shop`.`orders` trx id 5001 lock_mode X locks rec but not gap waiting\n"
            "*** (2) TRANSACTION:\n"
            "TRANSACTION 5002, ACTIVE 4 sec starting index read\n"
            "mysql tables in use 1, locked 1\n"
            "2 lock struct(s), heap size 1128, 1 row lock(s)\n"
            "MySQL thread id 802, OS thread handle 2, query id 9002 localhost app updating\n"
            "UPDATE accounts SET password = '%s' WHERE id = 2\n"
            "*** (2) HOLDS THE LOCK(S):\n"
            "RECORD LOCKS space id 1 page no 4 n bits 72 index PRIMARY of table `shop`.`orders` trx id 5002 lock_mode X locks rec but not gap\n"
            "*** (2) WAITING FOR THIS LOCK TO BE GRANTED:\n"
            "RECORD LOCKS space id 1 page no 4 n bits 72 index PRIMARY of table `shop`.`orders` trx id 5002 lock_mode X locks rec but not gap waiting\n"
            "*** WE ROLL BACK TRANSACTION (2)\n"
            "----------------------------\n"
            "END OF INNODB MONITOR OUTPUT\n"
            "============================\n"
        ) % (s_dl_1, s_dl_2)

        # Conn 10: idle blocker holding row + MDL lock; last_statement has secret.
        # Conn 20: row waiter with secret in INFO and trx_query (long secret to test query_truncated).
        # Conn 30: DDL waiter (CREATE TRIGGER on shop.orders containing a secret).
        # Conn 40: session queued behind the DDL with secret in INFO.
        # Conn 50: session running crafted backslash-in-quotes SELECT (C4 raw transaction_scope test).
        # Conn 60: session running bare-identifier inventory secret SET.
        crafted_c4 = "SELECT * FROM t WHERE password = 'a\\' AND audit_write(id) = 1 -- '"
        ddl_stmt = "CREATE TRIGGER tr_ord AFTER INSERT ON shop.orders FOR EACH ROW SET @password = '%s'" % s_ddl
        trx_rows = [
            ["1001", "RUNNING", "2026-12-08 09:59:00", 60, None, None, None, 10, None, None, 1, 1, 2, 1, 1, "REPEATABLE READ", 0],
            ["1002", "LOCK WAIT", "2026-12-08 09:59:40", 20, "L20", "2026-12-08 09:59:45", 15, 20,
             "UPDATE accounts SET password = '%s%s' WHERE id = 1" % (s_trx_query, s_long),
             "starting index read", 1, 1, 2, 1, 0, "REPEATABLE READ", 0],
            ["1005", "RUNNING", "2026-12-08 09:59:55", 5, None, None, None, 50, crafted_c4,
             None, 1, 1, 2, 1, 3, "REPEATABLE READ", 0],
            ["1006", "RUNNING", "2026-12-08 09:59:50", 10, None, None, None, 60,
             "SET GLOBAL vsql_rest.jwt_secret = %s" % s_bare,
             None, 0, 0, 0, 0, 0, "REPEATABLE READ", 0],
        ]
        waits_rows = [[
            "1002", 200, "L20", "1001", 100, "L10",
            "shop", "orders", None, "PRIMARY", "RECORD", "X,REC_NOT_GAP", "WAITING", "1", 1,
            "shop", "orders", None, "PRIMARY", "RECORD", "X,REC_NOT_GAP", "GRANTED", "1", 1,
        ]]
        mdl_rows = [
            ["TABLE", "shop", "orders", "SHARED_WRITE", "TRANSACTION", "GRANTED", "sql_parse.cc:1", 100, 10],
            ["TABLE", "shop", "orders", "EXCLUSIVE", "TRANSACTION", "PENDING", "sql_parse.cc:2", 300, 30],
            ["TABLE", "shop", "orders", "SHARED_READ", "TRANSACTION", "PENDING", "sql_parse.cc:3", 400, 40],
        ]
        thread_rows = [
            [100, 10, "app", "10.0.0.1:1000", "shop", "Sleep", 40, "", None],
            [200, 20, "app", "10.0.0.2:2000", "shop", "Query", 15, "updating",
             "UPDATE accounts SET password = '%s' WHERE id = 1" % s_waiter_info],
            [300, 30, "app", "10.0.0.3:3000", "shop", "Query", 12, "Waiting for table metadata lock", ddl_stmt],
            [400, 40, "app", "10.0.0.4:4000", "shop", "Query", 8, "Waiting for table metadata lock",
             "SELECT * FROM orders WHERE password = '%s'" % s_queued_exact],
            [500, 50, "app", "10.0.0.5:5000", "shop", "Query", 5, "executing", crafted_c4],
            [600, 60, "app", "10.0.0.6:6000", "shop", "Query", 10, "executing",
             "SET GLOBAL vsql_rest.jwt_secret = %s" % s_bare],
        ]

        def threads_response(sql):
            if "Waiting for %%metadata lock" in sql or "Waiting for %metadata lock" in sql:
                return _batch([thread_rows[2], thread_rows[3]])
            return _batch(thread_rows)

        conn = _LocksFakeConn("8.4.11", [
            ("SELECT @@version, @@performance_schema", _batch([["8.4.11", 1]])),
            ("information_schema.INNODB_TRX", _batch(trx_rows)),
            ("performance_schema.data_lock_waits", _batch(waits_rows)),
            ("performance_schema.data_locks", ""),
            ("setup_instruments", _batch([
                ["instrument", "YES"],
                ["global_instrumentation", "YES"],
                ["thread_instrumentation", "YES"],
                ["events_statements_current", "YES"],
            ])),
            ("performance_schema.metadata_locks", _batch(mdl_rows)),
            ("performance_schema.events_statements_current", _batch([
                [10, "SET GLOBAL vsql_sys_var_sensitive_test.api_token = '%s'" % s_blocker_last, 1],
            ])),
            ("performance_schema.threads", threads_response),
            ("events_transactions_current", ""),
            ("SELECT USER(), CURRENT_USER()", _batch([["dba@localhost", "dba@%"]])),
            ("SHOW GRANTS", _batch([["GRANT PROCESS, CONNECTION_ADMIN ON *.* TO `dba`@`%`"]])),
            ("SHOW ENGINE INNODB STATUS", _batch([["InnoDB", "", deadlock_status]])),
        ])

        report = locks.lock_report(conn)
        blob = json.dumps(report)
        text = locks.format_text(report)
        for secret in (s_blocker_last, s_waiter_info, s_trx_query, s_ddl,
                       s_queued_exact, s_dl_1, s_dl_2, s_bare, s_long):
            self.assertNotIn(secret, blob)
            self.assertNotIn(secret, text)

        # Verify every projection carries the redacted statement text.
        trx_by_cid = {t["connection_id"]: t for t in report["transactions"]}
        self.assertTrue(trx_by_cid[20]["query_truncated"])
        self.assertEqual(trx_by_cid[20]["query"], "UPDATE accounts SET password = '[redacted]' WHERE id = 1")
        self.assertEqual(trx_by_cid[20]["current_statement"], "UPDATE accounts SET password = '[redacted]' WHERE id = 1")
        self.assertEqual(trx_by_cid[10]["last_statement"], "SET GLOBAL vsql_sys_var_sensitive_test.api_token = '[redacted]'")
        self.assertEqual(trx_by_cid[60]["current_statement"], "SET GLOBAL vsql_rest.jwt_secret = [redacted]")

        # Raw transaction_scope check preserved: crafted backslash-in-quotes stays None, not "multi".
        self.assertIsNone(trx_by_cid[50]["trx_scope"])
        self.assertEqual(trx_by_cid[50]["current_statement"], "SELECT * FROM t WHERE password = '[redacted]'")

        # Blocking tree node projections redacted.
        root = report["blocking_tree"][0]
        self.assertEqual(root["last_statement"], "SET GLOBAL vsql_sys_var_sensitive_test.api_token = '[redacted]'")
        waiter_node = next(n for n in root["blocked"] if n["connection_id"] == 20)
        self.assertEqual(waiter_node["query"], "UPDATE accounts SET password = '[redacted]' WHERE id = 1")

        # Row waits and metadata waits projections redacted.
        self.assertEqual(report["waits"][0]["statement"], "UPDATE accounts SET password = '[redacted]' WHERE id = 1")
        mdl_wait_30 = next(w for w in report["metadata_locks"]["waits"] if w["waiting"]["connection_id"] == 30)
        self.assertIn("[redacted]", mdl_wait_30["statement"])

        # DDL wait, its blockers (_view), and queued sessions redacted, while DDL parsing worked on raw text.
        self.assertEqual(len(report["ddl_waits"]), 1)
        ddl = report["ddl_waits"][0]
        self.assertEqual(ddl["kind"], "CREATE TRIGGER")
        self.assertEqual(ddl["table"], "orders")
        self.assertIn("[redacted]", ddl["statement"])
        self.assertEqual(ddl["blockers"][0]["last_statement"],
                         "SET GLOBAL vsql_sys_var_sensitive_test.api_token = '[redacted]'")
        self.assertEqual(ddl["queued"][0]["statement"], "SELECT * FROM orders WHERE password = '[redacted]'")

        # Deadlock statements and raw text redacted, while victim & structure parsed.
        self.assertEqual(report["deadlock"]["victim"], 2)
        self.assertEqual(report["deadlock"]["transactions"][0]["statement"],
                         "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")
        self.assertEqual(report["deadlock"]["transactions"][1]["statement"],
                         "UPDATE accounts SET password = '[redacted]' WHERE id = 2")
        self.assertIn("[redacted]", report["deadlock"]["raw"])

    def test_lock_report_likely_ddl_queued_mentions_runs_on_raw_and_redacts_projection(self):
        # MariaDB / MDL-off path: _ddl_queued uses raw _mentions(s["info"], "orders") then projects redacted statement.
        secret = "secretQueuedLikely201"
        conn = _LocksFakeConn("11.4.13-MariaDB", [
            ("SELECT @@version, @@performance_schema", _batch([["11.4.13-MariaDB", 0]])),
            ("information_schema.INNODB_TRX", ""),
            ("information_schema.INNODB_LOCK_WAITS", ""),
            ("information_schema.INNODB_LOCKS", ""),
            ("information_schema.METADATA_LOCK_INFO", ""),
            ("information_schema.PROCESSLIST", _batch([
                [None, 30, "app", "10.0.0.3:3000", "shop", "Query", 12, "Waiting for table metadata lock",
                 "ALTER TABLE shop.orders ADD COLUMN x INT"],
                [None, 40, "app", "10.0.0.4:4000", "shop", "Query", 8, "Waiting for table metadata lock",
                 "SELECT * FROM orders WHERE password = '%s'" % secret],
            ])),
            ("SELECT USER(), CURRENT_USER()", _batch([["dba@localhost", "dba@%"]])),
            ("SHOW GRANTS", _batch([["GRANT PROCESS, CONNECTION ADMIN ON *.* TO `dba`@`%`"]])),
            ("SHOW ENGINE INNODB STATUS", _batch([["InnoDB", "", ""]])),
        ])
        report = locks.lock_report(conn)
        self.assertNotIn(secret, json.dumps(report))
        self.assertEqual(len(report["ddl_waits"]), 1)
        self.assertEqual(len(report["ddl_waits"][0]["queued"]), 1)
        self.assertEqual(report["ddl_waits"][0]["queued"][0]["statement"],
                         "SELECT * FROM orders WHERE password = '[redacted]'")

    def test_alter_table_preflight_redacts_transactions_and_sessions(self):
        secret_trx = "secretPreflightTrx301"
        secret_sess = "secretPreflightSess302"
        conn = _LocksFakeConn("8.4.11", [
            ("information_schema.TABLES", _batch([["InnoDB", 16384, 0]])),
            ("information_schema.INNODB_TRX", _batch([
                ["2001", "RUNNING", "2026-12-08 09:59:00", 60, None, None, None, 10,
                 "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret_trx,
                 None, 1, 1, 2, 1, 1, "REPEATABLE READ", 0],
                ["2002", "RUNNING", "2026-12-08 09:59:30", 30, None, None, None, 20,
                 "UPDATE accounts SET password = '%s'" % secret_trx,
                 None, 1, 1, 2, 1, 1, "REPEATABLE READ", 0],
            ])),
            ("setup_instruments", _batch([
                ["instrument", "YES"],
                ["global_instrumentation", "YES"],
            ])),
            ("performance_schema.metadata_locks", _batch([
                ["TABLE", "shop", "orders", "SHARED_WRITE", "TRANSACTION", "GRANTED", "sql_parse.cc:1", 100, 10],
            ])),
            ("performance_schema.threads", _batch([
                [100, 10, "app", "10.0.0.1:1000", "shop", "Query", 5, "executing",
                 "SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret_sess],
            ])),
        ])
        res = locks.alter_table_preflight(conn, "shop", "orders", "mysql", "8.4.11", True)
        blob = json.dumps(res)
        self.assertNotIn(secret_trx, blob)
        self.assertNotIn(secret_sess, blob)
        self.assertEqual(res["transactions"][0]["query"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")
        self.assertEqual(res["unattributed_transactions"][0]["query"], "UPDATE accounts SET password = '[redacted]'")
        self.assertEqual(res["sessions"][0]["info"], "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")


class TestSensitiveInnoDBStatus(unittest.TestCase):
    def test_innodb_status_redacts_transactions_fk_deadlock_and_raw(self):
        s_fk = "secretFkStmt401"
        s_dl1 = "secretDlStmt402"
        s_dl2 = "secretDlStmt403"
        s_trx = "secretTrxStmt404"
        s_long = "Z" * 4200

        status_text = (
            "=====================================\n"
            "2026-12-08 10:00:00 0x1 INNODB MONITOR OUTPUT\n"
            "=====================================\n"
            "Per second averages calculated from the last 10 seconds\n"
            "------------------------\n"
            "LATEST FOREIGN KEY ERROR\n"
            "------------------------\n"
            "2026-12-08 09:59:50 0x1 Transaction:\n"
            "TRANSACTION 6001, ACTIVE 1 sec inserting\n"
            "mysql tables in use 1, locked 1\n"
            "MySQL thread id 701, OS thread handle 1, query id 8001 localhost app update\n"
            "UPDATE child SET password = '%s' WHERE parent_id = 999\n"
            "Foreign key constraint fails for table `shop`.`child`:\n"
            ",\n"
            "  CONSTRAINT `fk_parent` FOREIGN KEY (`parent_id`) REFERENCES `parent` (`id`)\n"
            "Trying to add in child table, in index fk_parent tuple:\n"
            "But in parent table `shop`.`parent`, in index PRIMARY, the closest match we can find is record:\n"
            "------------------------\n"
            "LATEST DETECTED DEADLOCK\n"
            "------------------------\n"
            "2026-12-08 09:59:55 0x1\n"
            "*** (1) TRANSACTION:\n"
            "TRANSACTION 6002, ACTIVE 5 sec starting index read\n"
            "mysql tables in use 1, locked 1\n"
            "LOCK WAIT 2 lock struct(s), heap size 1128, 1 row lock(s)\n"
            "MySQL thread id 702, OS thread handle 2, query id 8002 localhost app updating\n"
            "SET GLOBAL vsql_rest.jwt_secret = '%s'\n"
            "*** (1) HOLDS THE LOCK(S):\n"
            "RECORD LOCKS space id 1 page no 4 n bits 72 index PRIMARY of table `shop`.`orders` trx id 6002 lock_mode X locks rec but not gap\n"
            "*** (1) WAITING FOR THIS LOCK TO BE GRANTED:\n"
            "RECORD LOCKS space id 1 page no 4 n bits 72 index PRIMARY of table `shop`.`orders` trx id 6002 lock_mode X locks rec but not gap waiting\n"
            "*** (2) TRANSACTION:\n"
            "TRANSACTION 6003, ACTIVE 3 sec starting index read\n"
            "mysql tables in use 1, locked 1\n"
            "2 lock struct(s), heap size 1128, 1 row lock(s)\n"
            "MySQL thread id 703, OS thread handle 3, query id 8003 localhost app updating\n"
            "UPDATE accounts SET password = '%s' WHERE id = 2\n"
            "*** (2) HOLDS THE LOCK(S):\n"
            "RECORD LOCKS space id 1 page no 4 n bits 72 index PRIMARY of table `shop`.`orders` trx id 6003 lock_mode X locks rec but not gap\n"
            "*** (2) WAITING FOR THIS LOCK TO BE GRANTED:\n"
            "RECORD LOCKS space id 1 page no 4 n bits 72 index PRIMARY of table `shop`.`orders` trx id 6003 lock_mode X locks rec but not gap waiting\n"
            "*** WE ROLL BACK TRANSACTION (2)\n"
            "------------\n"
            "TRANSACTIONS\n"
            "------------\n"
            "Trx id counter 6010\n"
            "Purge done for trx's n:o < 6000 undo n:o < 0 state: running but idle\n"
            "History list length 5\n"
            "LIST OF TRANSACTIONS FOR EACH SESSION:\n"
            "---TRANSACTION 6004, ACTIVE 15 sec\n"
            "mysql tables in use 1, locked 1\n"
            "2 lock struct(s), heap size 1128, 1 row lock(s)\n"
            "MySQL thread id 704, OS thread handle 4, query id 8004 localhost app executing\n"
            "SET GLOBAL vsql_sys_var_sensitive_test.api_token = '%s'\n"
            "---TRANSACTION 6005, ACTIVE 10 sec\n"
            "mysql tables in use 1, locked 1\n"
            "2 lock struct(s), heap size 1128, 1 row lock(s)\n"
            "MySQL thread id 705, OS thread handle 5, query id 8005 localhost app executing\n"
            "SET GLOBAL vsql_rest.jwt_secret = '%s'\n"
            "----------------------------\n"
            "END OF INNODB MONITOR OUTPUT\n"
            "============================\n"
        ) % (s_fk, s_dl1, s_dl2, s_trx, s_long)

        variables = {"version": "8.4.11", "version_comment": "MySQL"}
        status = {"Uptime": "1000"}
        report = innodb_status.compute_report(status_text, variables, status, raw=True)
        blob = json.dumps(report)
        text = innodb_status.format_text(report)
        for secret in (s_fk, s_dl1, s_dl2, s_trx, s_long):
            self.assertNotIn(secret, blob)
            self.assertNotIn(secret, text)

        sections = {s["key"]: s for s in report["sections"]}
        fk = sections["foreign_key_error"]
        self.assertEqual(fk["data"]["statement"], "UPDATE child SET password = '[redacted]' WHERE parent_id = 999")
        fk_stmt_item = next(i for i in fk["items"] if i["key"] == "statement")
        self.assertEqual(fk_stmt_item["value"], "UPDATE child SET password = '[redacted]' WHERE parent_id = 999")
        self.assertEqual(fk_stmt_item["text"], "UPDATE child SET password = '[redacted]' WHERE parent_id = 999")
        self.assertEqual(fk["data"]["kind"], "no_parent_row")
        self.assertEqual(fk["data"]["constraint"], "fk_parent")

        dl = sections["deadlock"]
        self.assertEqual(dl["data"]["victim"], 2)
        self.assertEqual(dl["data"]["transactions"][0]["statement"],
                         "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")
        self.assertEqual(dl["data"]["transactions"][1]["statement"],
                         "UPDATE accounts SET password = '[redacted]' WHERE id = 2")

        trxs = {t["trx_id"]: t for t in sections["transactions"]["data"]["transactions"]}
        self.assertEqual(trxs["6004"]["statement"],
                         "SET GLOBAL vsql_sys_var_sensitive_test.api_token = '[redacted]'")
        self.assertFalse(trxs["6004"]["statement_truncated"])
        self.assertEqual(trxs["6005"]["statement"],
                         "SET GLOBAL vsql_rest.jwt_secret = '[redacted]'")
        self.assertTrue(trxs["6005"]["statement_truncated"])

        self.assertIsNotNone(report["raw"])
        self.assertFalse(report["raw"]["truncated"])
        self.assertIn("[redacted]", report["raw"]["text"])

        report_no_raw = innodb_status.compute_report(status_text, variables, status, raw=False)
        self.assertIsNone(report_no_raw["raw"])

    def test_innodb_status_raw_preserves_truncation_and_redacts_when_over_cap(self):
        secret = "secretHugeRaw601"
        pad = "A" * (innodb_status.RAW_CAP + 500)
        status_text = (
            "=====================================\n"
            "2026-12-08 10:00:00 0x1 INNODB MONITOR OUTPUT\n"
            "=====================================\n"
            "------------\n"
            "TRANSACTIONS\n"
            "------------\n"
            "Trx id counter 6010\n"
            "LIST OF TRANSACTIONS FOR EACH SESSION:\n"
            "---TRANSACTION 6009, ACTIVE 5 sec\n"
            "MySQL thread id 709, OS thread handle 9, query id 8009 localhost app executing\n"
            "SET GLOBAL vsql_rest.jwt_secret = '%s%s'\n"
            "----------------------------\n"
            "END OF INNODB MONITOR OUTPUT\n"
            "============================\n"
        ) % (secret, pad)
        report = innodb_status.compute_report(status_text, {"version": "8.4.11"}, {"Uptime": "1000"}, raw=True)
        self.assertNotIn(secret, json.dumps(report))
        self.assertTrue(report["raw"]["truncated"])
        self.assertIn("[redacted]", report["raw"]["text"])

    def test_innodb_status_raw_redacts_bare_identifier_set_after_header_apostrophe_and_odd_quote(self):
        tok_jwt = "tokLIVEjwt9f8e7d"
        tok_api = "tokLIVEapi4c3b2a"
        tok_odd = "tokLIVEodd7a6b5c"
        tok_fk = "tokLIVEfk1d2e3f"
        tok_dl = "tokLIVEdl8g9h0i"

        status_text = (
            "=====================================\n"
            "2026-12-09 10:00:00 0x1 INNODB MONITOR OUTPUT\n"
            "=====================================\n"
            "Per second averages calculated from the last 10 seconds\n"
            "------------------------\n"
            "LATEST FOREIGN KEY ERROR\n"
            "------------------------\n"
            "2026-12-09 09:59:50 0x1 Transaction:\n"
            "TRANSACTION 6001, ACTIVE 1 sec inserting\n"
            "mysql tables in use 1, locked 1\n"
            "MySQL thread id 701, OS thread handle 1, query id 8001 localhost app update\n"
            "SET GLOBAL vsql_rest.jwt_secret = %s\n"
            "Foreign key constraint fails for table `shop`.`child`:\n"
            "------------------------\n"
            "LATEST DETECTED DEADLOCK\n"
            "------------------------\n"
            "2026-12-09 09:59:55 0x1\n"
            "*** (1) TRANSACTION:\n"
            "TRANSACTION 6002, ACTIVE 5 sec starting index read\n"
            "mysql tables in use 1, locked 1\n"
            "MySQL thread id 702, OS thread handle 2, query id 8002 localhost app updating\n"
            "UPDATE notes SET body = 'unclosed quote cut by server\n"
            "*** (2) TRANSACTION:\n"
            "TRANSACTION 6003, ACTIVE 3 sec starting index read\n"
            "mysql tables in use 1, locked 1\n"
            "MySQL thread id 703, OS thread handle 3, query id 8003 localhost app updating\n"
            "SET GLOBAL vsql_rest.jwt_secret = %s\n"
            "*** WE ROLL BACK TRANSACTION (2)\n"
            "------------\n"
            "TRANSACTIONS\n"
            "------------\n"
            "Trx id counter 6010\n"
            "Purge done for trx's n:o < 6000 undo n:o < 0 state: running but idle\n"
            "History list length 5\n"
            "LIST OF TRANSACTIONS FOR EACH SESSION:\n"
            "---TRANSACTION 6004, ACTIVE 15 sec\n"
            "mysql tables in use 0, locked 0\n"
            "MySQL thread id 704, OS thread handle 4, query id 8004 localhost dba executing\n"
            "SET GLOBAL vsql_rest.jwt_secret = %s\n"
            "---TRANSACTION 6005, ACTIVE 12 sec\n"
            "mysql tables in use 0, locked 0\n"
            "MySQL thread id 705, OS thread handle 5, query id 8005 localhost dba executing\n"
            "SET PERSIST vsql_sys_var_sensitive_test.api_token = %s\n"
            "---TRANSACTION 6006, ACTIVE 10 sec\n"
            "mysql tables in use 1, locked 1\n"
            "MySQL thread id 706, OS thread handle 6, query id 8006 localhost app executing\n"
            "SELECT 'another session odd quote\n"
            "---TRANSACTION 6007, ACTIVE 8 sec\n"
            "mysql tables in use 0, locked 0\n"
            "MySQL thread id 707, OS thread handle 7, query id 8007 localhost dba executing\n"
            "SET GLOBAL vsql_rest.jwt_secret = %s\n"
            "----------------------------\n"
            "END OF INNODB MONITOR OUTPUT\n"
            "============================\n"
        ) % (tok_fk, tok_dl, tok_jwt, tok_api, tok_odd)

        report = innodb_status.compute_report(status_text, {"version": "8.4.11"}, {"Uptime": "1000"}, raw=True)
        blob = json.dumps(report)
        for secret in (tok_fk, tok_dl, tok_jwt, tok_api, tok_odd):
            self.assertNotIn(secret, blob)
        self.assertIn("SET GLOBAL vsql_rest.jwt_secret = [redacted]", report["raw"]["text"])
        self.assertIn("SET PERSIST vsql_sys_var_sensitive_test.api_token = [redacted]", report["raw"]["text"])
        # Also verify the case with NO header apostrophe, only another session's odd quote before the bare SET.
        no_header_quote = status_text.replace("trx's", "trxs")
        report2 = innodb_status.compute_report(no_header_quote, {"version": "8.4.11"}, {"Uptime": "1000"}, raw=True)
        blob2 = json.dumps(report2)
        for secret in (tok_fk, tok_dl, tok_jwt, tok_api, tok_odd):
            self.assertNotIn(secret, blob2)


if __name__ == "__main__":
    unittest.main()
