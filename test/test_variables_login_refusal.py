"""Pre-send login failures use real evidence checks and client-shaped errors."""
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _perf_replay import FakeFactory, fixture
from _reviewed_replay import ReplayConn
from test_variables import mysql_variable
from test_vsql_fix1_fx1 import NAME, NEW, OLD, secret_info
from myflames import dbops, ui, variables as V
from myflames.connector import ConnectorError, PartialReadError
from myflames.workspace_store import WorkspaceStore


LOGIN_REFUSAL = ("mysql client exited 1: ERROR 1045 (28000): "
                 "Access denied for user 'u'@'h' (using password: YES)")


class FailingRead(ReplayConn):
    """Fail at the raw transport, before replay adds any evidence prefix."""

    def __init__(self, error, calls=(), successful_reads=0):
        super(FailingRead, self).__init__(calls)
        self.failure = error
        self.successful_reads = successful_reads
        self.raw_calls = []
        self.writes = []

    def run(self, sql, **kwargs):
        self.raw_calls.append((sql, kwargs))
        if len(self.raw_calls) > self.successful_reads:
            raise self.failure
        return super(FailingRead, self).run(sql, **kwargs)

    def run_write(self, sql, **kwargs):
        self.writes.append(sql)
        raise AssertionError('A failed pre-send read must never send a write')


class TestVariableLoginRefusal(unittest.TestCase):
    def plan(self, secret=False):
        variable = V.describe(secret_info()) if secret else mysql_variable('max_connections')
        plan = V.build_plan(variable, NEW if secret else '300', 'global')
        self.assertEqual(plan['status'], 'ready', plan['problems'])
        return plan

    def apply(self, conn, plan):
        before_send = mock.Mock()
        try:
            return V.apply_change(conn, plan, plan['expect'], confirmed=True,
                                  before_send=before_send)
        finally:
            before_send.assert_not_called()
            self.assertEqual(conn.writes, [])

    def test_login_refusal_raises_connector_error(self):
        conn = FailingRead(ConnectorError(LOGIN_REFUSAL))
        with self.assertRaises(ConnectorError) as caught:
            self.apply(conn, self.plan())
        self.assertEqual(dbops.error_code(str(caught.exception)), 1045)
        self.assertEqual(len(conn.raw_calls), 1, 'Do not retry a failed login')
        self.assertTrue(conn.raw_calls[0][1]['retain_partial_stdout'])

    def test_secret_login_diagnostic_cannot_disclose_values(self):
        # An untrusted diagnostic may quote either current or requested secrets.
        conn = FailingRead(ConnectorError(LOGIN_REFUSAL + ' ' + OLD + ' ' + NEW))
        with self.assertRaises(ConnectorError) as caught:
            self.apply(conn, self.plan(secret=True))
        message = str(caught.exception)
        self.assertEqual(dbops.error_code(message), 1045)
        self.assertIn('Could not complete the sensitive variable change', message)
        self.assertIn(dbops.REDACTED, message)
        for private in (OLD, NEW, OLD.encode().hex(), NEW.encode().hex()):
            self.assertNotIn(private, message)
        self.assertFalse(dbops.may_have_run(caught.exception))
        self.assertEqual(len(conn.raw_calls), 1)

    def test_statement_error_without_identity_remains_refused(self):
        for secret in (False, True):
            with self.subTest(secret=secret):
                # A line-numbered server statement error proves login worked,
                # even though no identity prefix completed.
                error = PartialReadError(
                    'mysql client exited 1: ERROR 1193 (HY000) at line 2: '
                    "Unknown system variable 'server_uuid'", '')
                conn = FailingRead(error)
                result = self.apply(conn, self.plan(secret=secret))
                self.assertEqual((result['status'], result['outcome'], result['sent']),
                                 ('refused', 'identity_unavailable', []))
                self.assertEqual(len(conn.raw_calls), 1)

    def test_later_login_failure_after_valid_evidence_remains_refused(self):
        calls = fixture('variable', 'mysql-8.4-global')['calls']
        conn = FailingRead(ConnectorError(LOGIN_REFUSAL), calls, successful_reads=1)
        result = self.apply(conn, self.plan())
        self.assertEqual((result['status'], result['outcome'], result['sent']),
                         ('refused', 'identity_unavailable', []))
        self.assertEqual(len(conn.raw_calls), 2)

    def test_endpoint_audits_initial_login_failure_as_error(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {
                'HOME': directory, 'USERPROFILE': directory,
                'MYFLAMES_SECRET_BACKEND': 'vault'}):
            workspace = types.SimpleNamespace(store=WorkspaceStore(Path(directory) / 'w.sqlite3'))
            connection = {'host': '127.0.0.1', 'port': 34811, 'user': 'root'}
            for secret in (False, True):
                with self.subTest(secret=secret):
                    previous_ids = {row['id'] for row in dbops.audit_report(workspace.store)['records']}
                    name, value = (NAME, NEW) if secret else ('max_connections', '300')
                    payload = dict(connection=connection, name=name, mode='global', value=value)
                    review_conn = ReplayConn(fixture('variable', 'mysql-8.4-global')['calls'])
                    with mock.patch('myflames.connector.MySQLConnection', FakeFactory(review_conn)):
                        if secret:
                            with mock.patch.object(V, '_read', return_value=secret_info()):
                                plan = ui._variable_response('/api/live/variable/plan', payload, workspace)
                        else:
                            plan = ui._variable_response('/api/live/variable/plan', payload, workspace)
                    self.assertEqual(plan['status'], 'ready', plan['problems'])
                    conn = FailingRead(ConnectorError(LOGIN_REFUSAL + ' ' + OLD + ' ' + NEW))
                    with mock.patch('myflames.connector.MySQLConnection', FakeFactory(conn)):
                        with self.assertRaises(ConnectorError):
                            ui._variable_response('/api/live/variable/apply',
                                dict(payload, expect=plan['expect'], confirmed=True), workspace)
                    records = dbops.audit_report(workspace.store)['records']
                    new_records = [row for row in records if row['id'] not in previous_ids]
                    self.assertEqual(len(new_records), 1)
                    record = new_records[0]
                    self.assertEqual((record['status'], record['outcome'], record['error_code']),
                                     ('error', 'error', 1045))
                    self.assertEqual(conn.writes, [])
                    self.assertEqual(len(conn.raw_calls), 1)
                    self.assertNotIn(plan['expect']['review_token'], json.dumps(record))
                    if secret:
                        for private in (OLD, NEW, OLD.encode().hex(), NEW.encode().hex()):
                            self.assertNotIn(private, json.dumps(record))


if __name__ == '__main__':
    unittest.main()
