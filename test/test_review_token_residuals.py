"""Declining a review must remove its authority before any audit write."""
import json
import os
import sqlite3
import tempfile
import threading
import types
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock

from myflames import dbops, ui, variables
from myflames.review_tokens import ExpiryWindow, ReviewTokens
from myflames.workspace_store import WorkspaceStore
from _perf_replay import FakeFactory
from _reviewed_replay import recorded_body
from test_variables import replay


EXPIRED_REVIEW = ('This review expired, changed or was already used. '
                  'Review the action again; nothing was sent.')
STALE_DECLINE = ('Cancelled. This review had already been used or had expired, '
                 "so check the change's result before retrying.")


class TestDeclinedReviews(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = mock.patch.dict(os.environ, {'HOME': temp.name, 'USERPROFILE': temp.name,
                                          'MYFLAMES_SECRET_BACKEND': 'vault'})
        env.start()
        self.addCleanup(env.stop)
        self.workspace = types.SimpleNamespace(
            store=WorkspaceStore(Path(temp.name) / 'workspace.sqlite3'), token='test-token',
            origin='http://127.0.0.1:34812', cookie_name='myflames-test',
            session_secret='test-session')
        self.connection = {'host': '127.0.0.1', 'port': 34811, 'user': 'root'}

    def post(self, path, payload, headers=None):
        """Run the real HTTP dispatch and error mapping without a listener."""
        handler = object.__new__(ui.WorkspaceHandler)
        handler.path, handler.server = path, self.workspace
        handler.command = 'POST'
        handler.headers = Message()
        body = json.dumps(payload).encode('utf-8')
        request_headers = {
            'Content-Type': 'application/json', 'Content-Length': str(len(body)),
            'Host': '127.0.0.1:34812', 'Origin': self.workspace.origin,
            'Cookie': '%s=%s' % (self.workspace.cookie_name, self.workspace.session_secret),
            'X-Myflames-Token': self.workspace.token,
        }
        request_headers.update(headers or {})
        for name, value in request_headers.items():
            if value is not None:
                handler.headers[name] = value
        handler._read_body = lambda size: body
        handler._send = mock.Mock()
        handler.do_POST()
        handler._send.assert_called_once()
        return handler._send.call_args[0][:2]

    def variable_review(self):
        conn, _ = replay('mysql-8.4', 'global')
        payload = {'connection': self.connection, 'name': 'max_connections',
                   'value': '300', 'mode': 'global'}
        with mock.patch('myflames.connector.MySQLConnection', FakeFactory(conn)):
            plan = ui.api_response('/api/live/variable/plan', payload, self.workspace)
        self.assertEqual(plan['status'], 'ready')
        payload.update(expect=plan['expect'], confirmed=True)
        return conn, plan, payload

    def audit_review(self):
        registry = ui._review_tokens(self.workspace)
        details = {'statements': ['KILL CONNECTION 41']}
        token = registry.issue('kill', 'owner', details)
        payload = {'operation': 'kill', 'statements': details['statements'],
                   'connection': self.connection, 'target': {'connection_id': 41},
                   'review_token': token}
        return registry, token, details, payload

    def assert_audit_token_refused(self, registry, token, details):
        with self.assertRaises(ValueError) as caught:
            registry.check(token, 'kill', 'owner', details)
        self.assertEqual(str(caught.exception), EXPIRED_REVIEW)

    def assert_variable_token_refused(self, payload):
        expect = dict(payload['expect'])
        token = expect.pop('review_token', payload.get('review_token'))
        details = {'name': payload['name'], 'mode': payload['mode'],
                   'requested': payload['value'], 'expect': expect}
        with self.assertRaises(ValueError) as caught:
            ui._review_tokens(self.workspace).check(
                token, 'variable', expect['connection_identity'], details)
        self.assertEqual(str(caught.exception), EXPIRED_REVIEW)

    def test_non_boolean_variable_declines_are_http_400_and_send_nothing(self):
        for bad in ('yes', 1, 0, None, [], {}):
            for location in ('expect', 'top-level'):
                with self.subTest(declined=bad, token_location=location):
                    conn, _, payload = self.variable_review()
                    before = list(conn.calls)
                    if location == 'top-level':
                        payload['review_token'] = payload['expect'].pop('review_token')
                    factory = FakeFactory(conn)
                    with mock.patch('myflames.connector.MySQLConnection', factory):
                        status, result = self.post('/api/live/variable/apply', dict(payload, declined=bad))
                    self.assertEqual(status, 400, result)
                    self.assertIn('declined must be a boolean.', result['error'])
                    self.assert_variable_token_refused(payload)
                    self.assertIsNone(factory.options)
                    self.assertEqual(conn.calls, before)
        self.assertEqual(self.workspace.store.audit_records(), [])

    def test_declined_variable_token_cannot_be_confirmed_again(self):
        conn, plan, payload = self.variable_review()
        before = list(conn.calls)
        factory = FakeFactory(conn)
        with mock.patch('myflames.connector.MySQLConnection', factory):
            status, declined = self.post('/api/live/variable/apply', dict(
                payload, declined=True, reviewed_statement=plan['statement']))
            self.assertEqual((status, declined['status']), (200, 'declined'))
            status, replayed = self.post('/api/live/variable/apply', payload)
        self.assertEqual((status, replayed['status']), (200, 'refused'))
        self.assertEqual(replayed['message'], EXPIRED_REVIEW)
        self.assertIsNone(factory.options)
        self.assertEqual(conn.calls, before)
        records = self.workspace.store.audit_records()
        self.assertEqual(len(records), 2)
        self.assertNotIn(plan['expect']['review_token'], json.dumps(records))

    def test_false_or_omitted_declined_allows_valid_confirmed_apply(self):
        for extra in ({}, {'declined': False}):
            with self.subTest(extra=extra):
                conn, plan, payload = self.variable_review()
                with mock.patch('myflames.connector.MySQLConnection', FakeFactory(conn)):
                    status, result = self.post('/api/live/variable/apply', dict(payload, **extra))
                self.assertEqual((status, result['status']), (200, 'changed'))
                expected = variables.TAG + plan['statement']
                writes = [recorded_body(sql) for sql, _ in conn.calls if expected in sql]
                self.assertEqual(writes, [expected])

    def test_variable_revocation_survives_audit_failure(self):
        conn, plan, payload = self.variable_review()
        before = list(conn.calls)
        factory = FakeFactory(conn)
        with mock.patch('myflames.connector.MySQLConnection', factory):
            with mock.patch.object(dbops.AuditTrail, 'outcome', side_effect=RuntimeError('audit unavailable')):
                with self.assertRaisesRegex(RuntimeError, 'audit unavailable'):
                    ui.api_response('/api/live/variable/apply', dict(
                        payload, declined=True, reviewed_statement=plan['statement']), self.workspace)
            replayed = ui.api_response('/api/live/variable/apply', payload, self.workspace)
        self.assertEqual(replayed['status'], 'refused')
        self.assertEqual(replayed['message'], EXPIRED_REVIEW)
        self.assertIsNone(factory.options)
        self.assertEqual(conn.calls, before)

    def test_non_boolean_audit_declines_are_http_400_without_recording(self):
        with mock.patch('myflames.connector.MySQLConnection') as connect:
            for bad in ('yes', 1, 0, None, [], {}):
                with self.subTest(declined=bad):
                    registry, token, details, payload = self.audit_review()
                    status, result = self.post('/api/audit/declined', dict(payload, declined=bad))
                    self.assertEqual(status, 400, result)
                    self.assertIn('declined must be a boolean.', result['error'])
                    self.assert_audit_token_refused(registry, token, details)
            connect.assert_not_called()
        self.assertEqual(self.workspace.store.audit_records(), [])

    def test_audit_decline_revokes_supplied_token_without_recording_it(self):
        for extra, expected in (({}, 'declined'), ({'declined': False}, 'declined'),
                                ({'declined': True}, 'declined'),
                                ({'reason': 'policy_changed'}, 'refused')):
            with self.subTest(extra=extra):
                registry, token, details, payload = self.audit_review()
                with mock.patch('myflames.connector.MySQLConnection') as connect:
                    status, result = self.post('/api/audit/declined', dict(payload, **extra))
                    connect.assert_not_called()
                self.assertEqual((status, result['status']), (200, expected))
                with self.assertRaises(ValueError) as caught:
                    registry.check(token, 'kill', 'owner', details)
                self.assertEqual(str(caught.exception), EXPIRED_REVIEW)
                self.assertNotIn(token, json.dumps(self.workspace.store.audit_records()))

    def test_audit_endpoint_revokes_before_audit_failure(self):
        registry, token, details, payload = self.audit_review()
        with mock.patch.object(dbops, 'record_outcome', side_effect=RuntimeError('audit unavailable')):
            with self.assertRaisesRegex(RuntimeError, 'audit unavailable'):
                ui.api_response('/api/audit/declined', payload, self.workspace)
        with self.assertRaises(ValueError) as caught:
            registry.check(token, 'kill', 'owner', details)
        self.assertEqual(str(caught.exception), EXPIRED_REVIEW)

    def test_audit_validation_failures_revoke_before_refusing(self):
        invalid = (
            {'operation': ''}, {'operation': None}, {'operation': 'x' * 101},
            {'statements': []}, {'statements': 'KILL CONNECTION 41'},
            {'statements': [None]}, {'statements': ['x' * 200001]},
            {'statements': ['KILL CONNECTION 41'] * 1001}, {'target': []},
            {'reason': 'unknown'}, {'reason': []}, {'reason': {}},
            {'connection': dict(self.connection, profile_id=1)},
            {'connection': dict(self.connection, profile_id=['bad'])},
            {'connection': dict(self.connection, profile_id='x' * 201)},
        )
        for change in invalid:
            with self.subTest(field=next(iter(change)), value_type=type(next(iter(change.values()))).__name__):
                registry, token, details, payload = self.audit_review()
                with mock.patch('myflames.connector.MySQLConnection') as connect:
                    status, result = self.post('/api/audit/declined', dict(payload, **change))
                self.assertEqual(status, 400, result)
                self.assert_audit_token_refused(registry, token, details)
                connect.assert_not_called()
        self.assertEqual(self.workspace.store.audit_records(), [])

    def test_variable_validation_failures_revoke_both_token_locations(self):
        invalid = (
            {'name': ''}, {'name': []}, {'mode': 'bad'}, {'value': []},
            {'reviewed_statement': {}},
            {'reviewed_statement': 'x' * (variables.MAX_VALUE_LENGTH * 3 + 1)},
            {'connection': dict(self.connection, profile_id=1)},
            {'connection': dict(self.connection, profile_id=['bad'])},
            {'connection': dict(self.connection, profile_id='x' * 201)},
        )
        for change in invalid:
            with self.subTest(field=next(iter(change)), value_type=type(next(iter(change.values()))).__name__):
                _, _, payload = self.variable_review()
                registry, top_token, details, _ = self.audit_review()
                declined = dict(payload, declined=True, review_token=top_token)
                declined.update(change)
                with mock.patch('myflames.connector.MySQLConnection') as connect:
                    status, result = self.post('/api/live/variable/apply', declined)
                self.assertEqual(status, 400, result)
                self.assert_variable_token_refused(payload)
                self.assert_audit_token_refused(registry, top_token, details)
                connect.assert_not_called()
        self.assertEqual(self.workspace.store.audit_records(), [])

    def test_declines_revoke_before_locked_store_read_or_write(self):
        for route in ('/api/audit/declined', '/api/live/variable/apply'):
            for method in ('get', 'audit_insert'):
                with self.subTest(route=route, store_method=method):
                    if route == '/api/audit/declined':
                        registry, token, details, payload = self.audit_review()

                        def assert_revoked():
                            self.assert_audit_token_refused(registry, token, details)
                    else:
                        _, plan, payload = self.variable_review()
                        payload = dict(payload, declined=True, reviewed_statement=plan['statement'])

                        def assert_revoked():
                            self.assert_variable_token_refused(payload)
                    if method == 'get':
                        payload = dict(payload, connection=dict(self.connection, profile_id='saved-profile'))
                    revoked_at_store = []

                    def locked(*args, **kwargs):
                        # Assert at the first storage boundary, not only after
                        # the exception has already unwound the request.
                        assert_revoked()
                        revoked_at_store.append(True)
                        raise sqlite3.OperationalError('database is locked')

                    with mock.patch.object(self.workspace.store, method, side_effect=locked) as store_call, \
                            mock.patch('myflames.connector.MySQLConnection') as connect:
                        if route == '/api/live/variable/apply' and method == 'audit_insert':
                            # AuditTrail.outcome deliberately preserves the
                            # action result if the audit write is unavailable.
                            result = ui.api_response(route, payload, self.workspace)
                            self.assertEqual(result['status'], 'declined')
                            self.assertIsNone(result['audit_id'])
                        else:
                            with self.assertRaisesRegex(sqlite3.OperationalError, 'database is locked'):
                                ui.api_response(route, payload, self.workspace)
                    store_call.assert_called_once()
                    self.assertEqual(revoked_at_store, [True])
                    connect.assert_not_called()
                    assert_revoked()
        self.assertEqual(self.workspace.store.audit_records(), [])

    def test_variable_decline_accepts_top_level_token_and_revokes_it(self):
        _, plan, payload = self.variable_review()
        payload['review_token'] = payload['expect'].pop('review_token')
        status, result = self.post('/api/live/variable/apply', dict(
            payload, declined=True, reviewed_statement=plan['statement']))
        self.assertEqual((status, result['status']), (200, 'declined'))
        self.assert_variable_token_refused(payload)
        self.assertNotEqual(result['message'], STALE_DECLINE)
        self.assertNotIn(payload['review_token'], json.dumps(self.workspace.store.audit_records()))

    def test_variable_decline_deduplicates_same_token_in_both_locations(self):
        _, plan, payload = self.variable_review()
        status, result = self.post('/api/live/variable/apply', dict(
            payload, declined=True, review_token=plan['expect']['review_token'],
            reviewed_statement=plan['statement']))
        self.assertEqual((status, result['status']), (200, 'declined'))
        self.assertNotEqual(result['message'], STALE_DECLINE)
        self.assert_variable_token_refused(payload)

    def test_variable_malformed_expect_still_revokes_top_level_token(self):
        for bad in ([], 'invalid', 1):
            with self.subTest(expect=bad):
                _, plan, payload = self.variable_review()
                status, result = self.post('/api/live/variable/apply', dict(
                    payload, declined=True, expect=bad, review_token=plan['expect']['review_token']))
                self.assertEqual(status, 400, result)
                self.assert_variable_token_refused(payload)
        self.assertEqual(self.workspace.store.audit_records(), [])

    def test_decline_of_consumed_or_expired_review_preserves_uncertain_result(self):
        for route in ('/api/audit/declined', '/api/live/variable/apply'):
            for state in ('consumed', 'expired'):
                with self.subTest(route=route, token_state=state):
                    if route == '/api/audit/declined':
                        registry, token, details, payload = self.audit_review()
                        action, identity = 'kill', 'owner'
                    else:
                        _, plan, payload = self.variable_review()
                        payload = dict(payload, declined=True, reviewed_statement=plan['statement'])
                        registry = ui._review_tokens(self.workspace)
                        expect = dict(payload['expect'])
                        token = expect.pop('review_token')
                        action, identity = 'variable', expect['connection_identity']
                        details = {'name': payload['name'], 'mode': payload['mode'],
                                   'requested': payload['value'], 'expect': expect}
                    if state == 'consumed':
                        registry.check(token, action, identity, details, consume=True)
                    else:
                        # The entry remains stored until revoke checks its
                        # window, distinguishing live authority from presence.
                        registry.wall_clock = lambda: 1e20
                    with mock.patch('myflames.connector.MySQLConnection') as connect:
                        status, result = self.post(route, payload)
                    self.assertEqual((status, result['status']), (200, 'declined'))
                    self.assertEqual(result['message'], STALE_DECLINE)
                    connect.assert_not_called()
                    record = self.workspace.store.audit_records(record_id=result['audit_id'])[0]
                    self.assertEqual((record['status'], record['message']), ('declined', STALE_DECLINE))
                    self.assertNotIn(token, json.dumps(record))
                    # Subsequent subtests issue against the normal wall clock.
                    self.workspace.review_tokens = ReviewTokens()

    def test_audit_declined_target_depth_is_bounded_before_serialization(self):
        target = {}
        for _ in range(1199):
            target = {'nested': target}
        registry, token, details, payload = self.audit_review()
        payload['target'] = target
        with mock.patch.object(self.workspace.store, 'audit_insert') as audit, \
                mock.patch.object(self.workspace.store, 'get') as profile:
            with self.assertRaisesRegex(ValueError, 'target'):
                ui.api_response('/api/audit/declined', payload, self.workspace)
        self.assert_audit_token_refused(registry, token, details)
        audit.assert_not_called()
        profile.assert_not_called()

    def test_audit_declined_target_depth_and_size_limits_are_http_400(self):
        nested = {}
        for _ in range(32):
            nested = {'nested': nested}
        for target in (nested, {'value': 'x' * 20001}, {'value': '\u0000' * 4000}):
            with self.subTest(kind='nested' if target is nested else 'text'):
                registry, token, details, payload = self.audit_review()
                status, result = self.post('/api/audit/declined', dict(payload, target=target))
                self.assertEqual(status, 400, result)
                self.assertIn('target', result['error'])
                self.assert_audit_token_refused(registry, token, details)
        self.assertEqual(self.workspace.store.audit_records(), [])

    def test_audit_declined_accepts_bounded_target(self):
        # Exercise both container types at the 32-level boundary.
        target = {'leaf': 'x'}
        for _ in range(15):
            target = {'nested': [target]}
        target = {'nested': target}
        at_size_limit = {'value': 'x' * (20000 - len(json.dumps({'value': ''})))}
        self.assertEqual(len(json.dumps(at_size_limit)), 20000)
        for bounded in (target, at_size_limit):
            with self.subTest(boundary='depth' if bounded is target else 'size'):
                _, _, _, payload = self.audit_review()
                status, result = self.post('/api/audit/declined', dict(payload, target=bounded))
                self.assertEqual((status, result['status']), (200, 'declined'))
                record = self.workspace.store.audit_records(record_id=result['audit_id'])[0]
                self.assertEqual(record['target'], bounded)

    def test_revoke_endpoint_requires_real_authentication_and_local_csrf_proof(self):
        bad_headers = (
            {'Cookie': None}, {'Cookie': '%s=wrong' % self.workspace.cookie_name},
            {'X-Myflames-Token': None}, {'X-Myflames-Token': 'wrong'},
            {'Origin': 'https://example.invalid'}, {'Host': 'example.invalid'},
        )
        registry, token, details, _ = self.audit_review()
        for headers in bad_headers:
            with self.subTest(headers=headers):
                status, result = self.post('/api/review/revoke', {'review_token': token}, headers=headers)
                self.assertEqual(status, 403, result)
                registry.check(token, 'kill', 'owner', details)
        self.assertEqual(self.workspace.store.audit_records(), [])

    def test_revoke_endpoint_removes_authority_without_store_access_or_audit(self):
        registry, token, details, _ = self.audit_review()
        consume = registry.consumer(token, 'kill', 'owner', details)
        with mock.patch.object(self.workspace.store, 'get', side_effect=AssertionError('store read')), \
                mock.patch.object(self.workspace.store, 'audit_insert', side_effect=AssertionError('audit write')):
            status, result = self.post('/api/review/revoke', {'review_token': token})
        self.assertEqual((status, result), (200, {'revoked': True}))
        self.assert_audit_token_refused(registry, token, details)
        with self.assertRaisesRegex(ValueError, 'already used'):
            consume()
        self.assertEqual(self.post('/api/review/revoke', {'review_token': token}), (200, {'revoked': False}))
        self.assertEqual(self.workspace.store.audit_records(), [])

    def test_revoke_endpoint_missing_unknown_invalid_and_non_object_payloads(self):
        registry, token, details, _ = self.audit_review()
        for payload in ({}, {'review_token': 'unknown'}, {'review_token': ''},
                        {'review_token': None}, {'review_token': {}}, {'review_token': []},
                        {'review_token': 1}, {'review_token': True}, {'review_token': 'x' * 129}):
            with self.subTest(payload=payload):
                self.assertEqual(self.post('/api/review/revoke', payload), (200, {'revoked': False}))
                registry.check(token, 'kill', 'owner', details)
        for payload in (None, [], 'token', 1, True):
            with self.subTest(non_object=payload):
                status, result = self.post('/api/review/revoke', payload)
                self.assertEqual(status, 400, result)
                registry.check(token, 'kill', 'owner', details)
        self.assertEqual(self.workspace.store.audit_records(), [])

    def test_revoke_endpoint_enforces_normal_post_content_type_and_body_limits(self):
        registry, token, details, _ = self.audit_review()
        for headers, expected in (({'Content-Type': 'text/plain'}, 415),
                                  ({'Content-Length': str(ui.MAX_BODY + 1)}, 413),
                                  ({'Content-Length': '0'}, 413),
                                  ({'Transfer-Encoding': 'chunked'}, 413)):
            with self.subTest(headers=headers):
                status, result = self.post('/api/review/revoke', {'review_token': token}, headers=headers)
                self.assertEqual(status, expected, result)
                registry.check(token, 'kill', 'owner', details)

    def test_bootstrap_expires_permanently_when_clock_rolls_back_after_progress(self):
        monotonic, wall = [100.0], [1000.0]
        self.workspace.bootstrap_secret = 'launch-secret'
        self.workspace.bootstrap_lock = threading.Lock()
        self.workspace.bootstrap_deadline = ExpiryWindow(
            1800, clock=lambda: monotonic[0], wall_clock=lambda: wall[0])
        headers = {'X-Myflames-Bootstrap': '1', 'Cookie': None, 'X-Myflames-Token': None}
        # A wrong secret observes elapsed wall time without consuming launch.
        wall[0] = 1200.0
        self.assertEqual(self.post('/api/auth/session', {'secret': 'wrong'}, headers=headers)[0], 403)
        self.assertEqual(self.workspace.bootstrap_secret, 'launch-secret')
        for observed in (1100.0, 1201.0):
            wall[0] = observed
            status, result = self.post('/api/auth/session', {'secret': 'launch-secret'}, headers=headers)
            self.assertEqual(status, 403, result)
            self.assertNotIn('token', result)


class TestReviewTokenExpiryResiduals(unittest.TestCase):
    def test_rollback_after_progress_revokes_review_and_prepared_consumer(self):
        monotonic, wall = [100.0], [1000.0]
        registry = ReviewTokens(clock=lambda: monotonic[0], wall_clock=lambda: wall[0])
        token = registry.issue('kill', 'owner', {})
        consume = registry.consumer(token, 'kill', 'owner', {})
        wall[0] = 1200.0
        registry.check(token, 'kill', 'owner', {})
        wall[0] = 1100.0
        with self.assertRaisesRegex(ValueError, 'expired'):
            consume()
        wall[0] = 1201.0
        with self.assertRaisesRegex(ValueError, 'expired'):
            registry.check(token, 'kill', 'owner', {})

    def test_five_second_tolerance_does_not_lower_highest_observed_wall_time(self):
        wall = [1000.0]
        registry = ReviewTokens(clock=lambda: 100.0, wall_clock=lambda: wall[0])
        token = registry.issue('kill', 'owner', {})
        for observed in (1200.0, 1195.0):
            wall[0] = observed
            registry.check(token, 'kill', 'owner', {})
        wall[0] = 1194.99
        with self.assertRaisesRegex(ValueError, 'expired'):
            registry.check(token, 'kill', 'owner', {})

    def test_revoke_reports_only_live_entries_and_invalidates_consumers(self):
        wall = [1000.0]
        registry = ReviewTokens(clock=lambda: 100.0, wall_clock=lambda: wall[0])
        token = registry.issue('kill', 'owner', {})
        consume = registry.consumer(token, 'kill', 'owner', {})
        self.assertIs(registry.revoke(token), True)
        self.assertIs(registry.revoke(token), False)
        with self.assertRaisesRegex(ValueError, 'expired'):
            consume()
        expired = registry.issue('kill', 'owner', {})
        wall[0] = 1300.0
        self.assertIs(registry.revoke(expired), False)
        self.assertNotIn(expired, registry.entries)
        for invalid in (None, '', 'unknown', {}, [], 1, True, b'bytes', 'x' * 129):
            with self.subTest(invalid=invalid):
                self.assertIs(registry.revoke(invalid), False)


if __name__ == '__main__':
    unittest.main()
