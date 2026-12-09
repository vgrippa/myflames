"""Abuse cases for confirmation-bound replication loops.

The server reads below are controlled fixtures. Classification, write policy,
review-token validation, loop registration and the skip guards remain real.
No database, worker service or client subprocess is started.
"""
import copy
import json
import threading
import types
import unicodedata
from unittest import mock

import test_replication as fixtures
from myflames import privileges, read_cancel, replication as rp, ui


REVIEW = '/api/live/replication/skip-loop/review'
START = '/api/live/replication/skip-loop/start'
REAL_THREAD = threading.Thread


class TestConfirmedReviewRefusals(fixtures.ReplicationCase):
    def request(self, loop):
        self.fresh_store()
        workspace = types.SimpleNamespace(store=self.store)
        report = fixtures.fake_report(1062)
        plan = rp.plan_skip(report, '')
        body = {'connection': {'host': 'db', 'port': 3306, 'user': 'u', 'password': 'hunter2-not-real'},
                'channel': '', 'expect': plan['identity'], 'statements': plan['statements'], 'confirmed': True}
        if loop:
            body.update(first_failure=plan['identity'], codes=[1062], max_skips=2, poll_s=2,
                        max_minutes=10, receiver_guard='off',
                        expect={'engine': report['engine'], 'server_identity': plan['identity']['server_identity']})
        path = REVIEW if loop else '/api/live/replication/skip/review'
        return workspace, report, body, path

    def test_cancelled_confirmed_reviews_audit_once_and_reraise_without_issuing_a_token(self):
        for loop in (False, True):
            with self.subTest(loop=loop):
                workspace, _report, body, path = self.request(loop)
                conn = fixtures.TestReviewGateSurfaces.connection()
                cancelled = read_cancel.CancelledRead()
                with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                        mock.patch.object(rp, 'read_status', side_effect=cancelled):
                    with self.assertRaises(read_cancel.CancelledRead) as caught:
                        ui.api_response(path, body, workspace)
                self.assertIs(caught.exception, cancelled, 'HTTP cancellation must retain its original exception')
                records = self.records()
                self.assertEqual(len(records), 1)
                self.assertEqual((records[0]['status'], records[0]['outcome']), ('refused', 'unsent'))
                self.assertEqual(records[0]['operation'], rp.OPERATION_LOOP if loop else rp.OPERATION_SKIP)
                self.assertIn('Cancelled before sending.', records[0]['message'])
                self.assertEqual(records[0]['statements'], [rp.SKIP_TAG + sql for sql in body['statements']])
                self.assertEqual(dict(ui._review_tokens(workspace).entries), {})
                conn.run_write.assert_not_called()
                conn.run.assert_not_called()
                conn.__exit__.assert_called_once()

    def test_audited_server_refusal_reasons_strip_controls_and_redact_split_secrets(self):
        controls = ('\x1b', '\u200b', '\x1b]52;c;ZXZpbA==\x07', '\x9b31m\x9d52;c;ZXZpbA==\x9c',
                    '\u202e\u200b\ufeff\u2028\u2029\x00\x7f')
        for loop in (False, True):
            for control in controls:
                with self.subTest(loop=loop, control=repr(control)):
                    workspace, report, body, path = self.request(loop)
                    # A changed message is named, never quoted (identity binds its
                    # raw-text token); a changed time is server text in the reason.
                    report['channels'][0]['sql']['error']['message'] = (
                        'Changed failure %s hunter%s2-not-real.' % (control, control))
                    report['channels'][0]['sql']['error']['timestamp'] = (
                        'Changed time %s hunter%s2-not-real.' % (control, control))
                    conn = fixtures.TestReviewGateSurfaces.connection()
                    with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                            mock.patch.object(rp, 'read_status', return_value=report):
                        with self.assertRaisesRegex(ValueError, 'changed since you confirmed'):
                            ui.api_response(path, body, workspace)
                    records = self.records()
                    self.assertEqual(len(records), 1)
                    self.assertEqual((records[0]['status'], records[0]['outcome']), ('refused', 'unsent'))
                    self.assertIn('the error message changed', records[0]['message'])
                    self.assertNotIn('Changed failure', records[0]['message'])
                    self.assertIn('Changed time', records[0]['message'])
                    self.assertFalse(any(unicodedata.category(ch) in ('Cc', 'Cf', 'Zl', 'Zp')
                                         for ch in records[0]['message']))
                    self.assertNotIn('hunter2-not-real', json.dumps(records))
                    self.assertEqual(dict(ui._review_tokens(workspace).entries), {})
                    conn.run_write.assert_not_called()


class TestLoopReviewAbuse(fixtures.ReplicationCase):
    def setUp(self):
        self.reset_workspace()

    def reset_workspace(self):
        self.fresh_store()
        self.registry = rp.SkipLoopRegistry()
        self.workspace = types.SimpleNamespace(store=self.store, replication_loops=self.registry)
        self.connection = {'host': 'db', 'port': 3306, 'user': 'u'}
        self.addCleanup(self.registry.stop_all, wait=True)

    def reviewed(self, report=None, **options):
        report = fixtures.replan(copy.deepcopy(report or fixtures.fake_report(1062)))
        name = report['channels'][0]['name']
        plan = rp.plan_skip(report, name)
        self.assertTrue(plan['available'], plan['message'])
        body = {'connection': dict(self.connection), 'channel': name,
                'expect': {'engine': report['engine'], 'server_identity': plan['identity']['server_identity']},
                'first_failure': plan['identity'], 'statements': plan['statements'],
                'codes': [1062], 'max_skips': 2, 'max_minutes': 10, 'poll_s': 2,
                'receiver_guard': 'off', 'confirmed': True}
        body.update(options)
        conn = fixtures.TestReviewGateSurfaces.connection()
        with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                mock.patch.object(rp, 'read_status', return_value=report):
            review = ui.api_response(REVIEW, body, self.workspace)
        conn.run_write.assert_not_called()
        conn.run.assert_not_called()
        body['review_token'] = review['review_token']
        return report, body

    def check_token(self, body, identity=None):
        ui._review_tokens(self.workspace).check(body['review_token'], 'replication_skip_loop',
            identity or ui._review_identity(body['connection'], self.workspace),
            ui._replication_review_details(body, loop=True))

    def assert_spent(self, body):
        with self.assertRaisesRegex(ValueError, 'expired, changed or was already used'):
            self.check_token(body)

    @staticmethod
    def synchronous_worker(thread):
        # Execute deterministically without leaving a background worker behind.
        thread.return_value.start.side_effect = lambda: thread.call_args[1]['target']()

    def test_changed_options_or_displayed_failure_refuse_before_any_login(self):
        _report, body = self.reviewed()
        changes = (
            ('codes', [1062, 1032]), ('max_skips', 1000), ('max_minutes', None),
            ('poll_s', 60), ('receiver_guard', 'on'),
            ('first_failure', dict(body['first_failure'], gtid=fixtures.U + ':2')),
            ('statements', body['statements'][:-1] + ["START REPLICA SQL_THREAD FOR CHANNEL 'other'"]),
        )
        for field, value in changes:
            with self.subTest(field=field):
                changed = copy.deepcopy(body)
                changed[field] = value
                with mock.patch('myflames.connector.MySQLConnection') as connect, \
                        mock.patch.object(ui, '_with_saved_password') as password, \
                        mock.patch.object(rp, 'read_status') as read:
                    with self.assertRaisesRegex(ValueError, 'expired, changed or was already used'):
                        ui.api_response(START, changed, self.workspace)
                connect.assert_not_called()
                password.assert_not_called()
                read.assert_not_called()
                self.check_token(body)
        self.assertEqual(self.registry.status(ui._review_identity(self.connection, self.workspace))['loops'], [])
        self.assertTrue(all(r['status'] == 'refused' and r['outcome'] == 'unsent' for r in self.records()))

    def test_equivalent_options_use_the_same_canonical_review(self):
        report, body = self.reviewed(codes=[1062, 1032, 1062], max_minutes=None)
        body['codes'] = [1032, 1062]
        body['poll_s'] = 2.0
        body.pop('max_minutes')
        conn = fixtures.TestReviewGateSurfaces.connection()
        with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                mock.patch.object(rp, 'read_status', return_value=report), \
                mock.patch.object(rp.threading, 'Thread') as thread:
            answer = ui.api_response(START, body, self.workspace)
        self.assertEqual(answer['codes'], [1032, 1062])
        self.assertEqual(answer['poll_s'], 2.0)
        self.assertIsNone(answer['max_duration_s'])
        thread.return_value.start.assert_called_once_with()
        conn.run_write.assert_not_called()
        self.assert_spent(body)

    def test_passive_multichannel_status_reads_never_issue_or_evict_reviews(self):
        report, body = self.reviewed()
        report['channels'] = [dict(copy.deepcopy(report['channels'][0]), name='channel-%d' % n)
                              for n in range(130)]
        for row in report['channels']:
            row['skip_plan'] = rp.plan_skip(report, row['name'])
        tokens = ui._review_tokens(self.workspace)
        existing = dict(tokens.entries)
        conn = fixtures.TestReviewGateSurfaces.connection()
        with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                mock.patch.object(rp, 'read_status', side_effect=lambda *a, **kw: copy.deepcopy(report)):
            for _ in range(2):
                answer = ui.api_response('/api/live/replication', {'connection': self.connection}, self.workspace)
                for row in answer['channels']:
                    self.assertNotIn('review_token', row['skip_plan'])
                    self.assertNotIn('loop_review_token', row['skip_plan'])
        self.assertEqual(dict(tokens.entries), existing)
        self.check_token(body)
        conn.run_write.assert_not_called()

    def test_changed_first_failure_refuses_at_every_read_before_the_first_skip(self):
        phases = ('preflight', 'prepare', 'first_iteration', 'skip_recheck', 'final_recheck')
        grants = privileges.parse_grants([
            'GRANT SESSION_VARIABLES_ADMIN, REPLICATION_SLAVE_ADMIN ON *.* TO `operator`@`%`'],
            engine='mysql', version='8.4.11')
        for phase, before in zip(phases, range(len(phases))):
            with self.subTest(phase=phase):
                self.reset_workspace()
                report, body = self.reviewed()
                changed = fixtures.fake_report(1062, gtid=fixtures.U + ':2', pos=200)
                conn = fixtures.TestReviewGateSurfaces.connection()
                with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                        mock.patch.object(rp, 'read_status', side_effect=[report] * before + [changed]), \
                        mock.patch.object(privileges, 'read_privileges', return_value=grants), \
                        mock.patch.object(rp.threading, 'Thread') as thread:
                    self.synchronous_worker(thread)
                    if phase == 'preflight':
                        with self.assertRaisesRegex(ValueError, 'changed since you confirmed'):
                            ui.api_response(START, body, self.workspace)
                    else:
                        answer = ui.api_response(START, body, self.workspace)
                        self.assertEqual(answer['skips_done'], 0)
                        self.assertIn('changed since you confirmed', answer['message'])
                        if phase == 'prepare':
                            self.assertEqual((answer['state'], answer['job_id']), ('refused', None))
                        else:
                            self.assertEqual(answer['state'], 'stopped')
                    if before < 2:
                        thread.assert_not_called()
                conn.run_write.assert_not_called()
                conn.run.assert_not_called()
                conn.close.assert_called_once_with()
                if before < 2:
                    self.check_token(body)
                    self.assertEqual(self.registry.status(ui._review_identity(self.connection, self.workspace))['loops'], [])
                else:
                    self.assert_spent(body)

    def test_receiver_preflight_refusal_keeps_only_the_original_review_usable(self):
        report, body = self.reviewed(receiver_guard='on')
        conn = fixtures.TestReviewGateSurfaces.connection()
        with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                mock.patch.object(rp, 'read_status', return_value=report), \
                mock.patch.object(rp, 'read_receiver_identity', return_value=None), \
                mock.patch.object(rp.threading, 'Thread') as thread:
            answer = ui.api_response(START, body, self.workspace)
        self.assertEqual((answer['state'], answer['job_id'], answer['stop_reason']),
                         ('refused', None, 'receiver_unverified'))
        thread.assert_not_called()
        conn.run_write.assert_not_called()
        conn.close.assert_called_once_with()
        self.check_token(body)
        changed = dict(body, receiver_guard='off')
        with mock.patch('myflames.connector.MySQLConnection') as connect:
            with self.assertRaisesRegex(ValueError, 'expired, changed or was already used'):
                ui.api_response(START, changed, self.workspace)
        connect.assert_not_called()
        self.check_token(body)
        retry = fixtures.TestReviewGateSurfaces.connection()
        with mock.patch('myflames.connector.MySQLConnection', return_value=retry), \
                mock.patch.object(rp, 'read_status', return_value=report), \
                mock.patch.object(rp.threading, 'Thread') as thread:
            accepted = ui.api_response(START, body, self.workspace)
        self.assertEqual(accepted['state'], 'starting')
        thread.return_value.start.assert_called_once_with()
        retry.run_write.assert_not_called()
        self.assert_spent(body)

    def test_resolved_or_missing_first_failure_is_a_controlled_unsent_refusal(self):
        grants = privileges.parse_grants([
            'GRANT SESSION_VARIABLES_ADMIN, REPLICATION_SLAVE_ADMIN ON *.* TO `operator`@`%`'],
            engine='mysql', version='8.4.11')
        phases = ('preflight', 'prepare', 'first_iteration', 'skip_recheck', 'final_recheck')
        for condition in ('healthy', 'channel_gone'):
            for phase, before in zip(phases, range(len(phases))):
                with self.subTest(condition=condition, phase=phase):
                    self.reset_workspace()
                    report, body = self.reviewed()
                    current = fixtures.fake_report(0, running='Yes')
                    if condition == 'channel_gone':
                        current['channels'] = []
                    conn = fixtures.TestReviewGateSurfaces.connection()
                    with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                            mock.patch.object(rp, 'read_status', side_effect=[report] * before + [current]), \
                            mock.patch.object(privileges, 'read_privileges', return_value=grants), \
                            mock.patch.object(rp.threading, 'Thread') as thread:
                        self.synchronous_worker(thread)
                        if phase == 'preflight':
                            with self.assertRaises(ValueError):
                                ui.api_response(START, body, self.workspace)
                        else:
                            answer = ui.api_response(START, body, self.workspace)
                            self.assertEqual(answer['skips_done'], 0)
                            self.assertEqual(answer['stop_reason'], 'refused')
                            self.assertEqual(answer['state'], 'refused' if phase == 'prepare' else 'stopped')
                        if before < 2:
                            thread.assert_not_called()
                    conn.run_write.assert_not_called()
                    conn.run.assert_not_called()
                    conn.close.assert_called_once_with()
                    records = self.records()
                    self.assertEqual(len(records), 1)
                    self.assertEqual(records[0]['status'], 'refused')
                    if before < 2:
                        self.check_token(body)
                    else:
                        self.assert_spent(body)

    def test_successful_first_skip_allows_a_later_selected_failure_with_one_review(self):
        first, body = self.reviewed(max_skips=2)
        second = fixtures.fake_report(1062, gtid=fixtures.U + ':2', pos=200)
        second['channels'][0]['position']['executed_gtid_set'] = fixtures.U + ':1'
        healthy = fixtures.fake_report(0, running='Yes', pos=300)
        healthy['channels'][0]['position']['executed_gtid_set'] = fixtures.U + ':1-2'
        conn = fixtures.TestReviewGateSurfaces.connection()
        grants = privileges.parse_grants([
            'GRANT SESSION_VARIABLES_ADMIN, REPLICATION_SLAVE_ADMIN ON *.* TO `operator`@`%`'],
            engine='mysql', version='8.4.11')
        # Startup and all three first-skip reads see the reviewed failure.
        # The first readback sees a new selected failure; the next iteration
        # plans it independently, then verifies that it too was passed.
        reports = [first] * 5 + [second] * 4 + [healthy]
        with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                mock.patch.object(rp, 'read_status', side_effect=reports) as read, \
                mock.patch.object(privileges, 'read_privileges', return_value=grants), \
                mock.patch.object(rp.SkipLoop, '_wait'), mock.patch.object(rp.time, 'sleep'), \
                mock.patch.object(rp.threading, 'Thread') as thread:
            self.synchronous_worker(thread)
            answer = ui.api_response(START, body, self.workspace)
        self.assertEqual((answer['state'], answer['stop_reason'], answer['skips_done']),
                         ('stopped', 'max_skips', 2))
        self.assertEqual([skip['gtid'] for skip in answer['skips']], [fixtures.U + ':1', fixtures.U + ':2'])
        self.assertTrue(all(skip['passed'] for skip in answer['skips']))
        self.assertEqual(read.call_count, 10)
        self.assertEqual(conn.run_write.call_count, 2)
        scripts = [call[0][0] for call in conn.run_write.call_args_list]
        for statement in body['statements']:
            self.assertIn(rp.SKIP_TAG + statement, scripts[0])
        for statement in rp.plan_skip(second, body['channel'])['statements']:
            self.assertIn(rp.SKIP_TAG + statement, scripts[1])
        self.assertNotIn("SET GTID_NEXT = '%s:2'" % fixtures.U, scripts[0])
        self.assertNotIn("SET GTID_NEXT = '%s:1'" % fixtures.U, scripts[1])
        self.assertEqual([(r['operation'], r['status']) for r in self.records()],
                         [(rp.OPERATION_LOOP, 'ok'), (rp.OPERATION_LOOP, 'ok')])
        self.assert_spent(body)
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        conn.close.assert_called_once_with()

    def test_concurrent_starts_register_one_loop_and_preserve_a_losing_distinct_token(self):
        for same_token in (True, False):
            with self.subTest(same_token=same_token):
                self.reset_workspace()
                report, first = self.reviewed()
                second = copy.deepcopy(first) if same_token else self.reviewed()[1]
                requests = (first, second)
                barrier = threading.Barrier(2)
                local = threading.local()
                clients, answers, errors = {}, {}, {}
                lock = threading.Lock()

                def connection_factory(**kwargs):
                    client = fixtures.TestReviewGateSurfaces.connection()
                    with lock:
                        clients[threading.current_thread().name] = client
                    return client

                def read(conn):
                    local.reads = getattr(local, 'reads', 0) + 1
                    if local.reads == 2:
                        # Both callers passed the nonconsuming token check and
                        # duplicate check before either may finish preflight.
                        barrier.wait(timeout=5)
                    return copy.deepcopy(report)

                def start(index):
                    try:
                        answers[index] = ui.api_response(START, requests[index], self.workspace)
                    except BaseException as exc:
                        errors[index] = exc

                with mock.patch('myflames.connector.MySQLConnection', side_effect=connection_factory), \
                        mock.patch.object(rp, 'read_status', side_effect=read), \
                        mock.patch.object(rp.threading, 'Thread') as worker:
                    callers = [REAL_THREAD(target=start, args=(n,), name='review-start-%d' % n) for n in range(2)]
                    for caller in callers:
                        caller.start()
                    for caller in callers:
                        caller.join(10)
                    self.assertTrue(all(not caller.is_alive() for caller in callers), 'all callers finished')
                    self.assertEqual(len(answers), 1, repr(errors))
                    self.assertEqual(len(errors), 1)
                    loser = next(iter(errors))
                    self.assertIsInstance(errors[loser], ValueError)
                    self.assertIn('already running', str(errors[loser]))
                    worker.return_value.start.assert_called_once_with()
                identity = ui._review_identity(self.connection, self.workspace)
                self.assertEqual(len(self.registry.status(identity)['loops']), 1)
                for client in clients.values():
                    client.run_write.assert_not_called()
                    client.run.assert_not_called()
                winner = next(iter(answers))
                self.assert_spent(requests[winner])
                if not same_token:
                    self.check_token(requests[loser])
                    with self.assertRaises(ValueError):
                        self.check_token(dict(requests[loser], max_skips=1000))

    def test_saved_read_only_flip_during_preflight_cannot_consume_or_launch(self):
        for flip_read in (1, 2):
            with self.subTest(flip_read=flip_read):
                self.reset_workspace()
                profile = self.store.save('profile', dict(self.connection, name='replica', type='development'))
                self.connection['profile_id'] = profile['id']
                report, body = self.reviewed()
                review_identity = ui._review_identity(self.connection, self.workspace)
                conn = fixtures.TestReviewGateSurfaces.connection()
                reads = [0]

                def read(connection):
                    reads[0] += 1
                    if reads[0] == flip_read:
                        self.store.save('profile', dict(profile, read_only=True), key=profile['id'])
                    return report

                with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                        mock.patch.object(rp, 'read_status', side_effect=read), \
                        mock.patch.object(rp.threading, 'Thread') as thread:
                    with self.assertRaisesRegex(ValueError, 'write policy changed'):
                        ui.api_response(START, body, self.workspace)
                thread.assert_not_called()
                conn.run_write.assert_not_called()
                conn.run.assert_not_called()
                conn.close.assert_called_once_with()
                self.assertEqual(self.registry.status(review_identity)['loops'], [])
                self.check_token(body, identity=review_identity)
                self.store.save('profile', dict(profile, read_only=False), key=profile['id'])
                self.check_token(body)

    def test_shutdown_during_preflight_prevents_late_registration_and_consumption(self):
        report, body = self.reviewed()
        conn = fixtures.TestReviewGateSurfaces.connection()
        reads = [0]

        def read(connection):
            reads[0] += 1
            if reads[0] == 2:
                self.registry.stop_all()
            return report

        with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                mock.patch.object(rp, 'read_status', side_effect=read), \
                mock.patch.object(rp.threading, 'Thread') as thread:
            with self.assertRaisesRegex(ValueError, 'clos|shut|stop'):
                ui.api_response(START, body, self.workspace)
        thread.assert_not_called()
        conn.run_write.assert_not_called()
        conn.close.assert_called_once_with()
        self.check_token(body)
        self.assertEqual(self.registry.status(ui._review_identity(self.connection, self.workspace))['loops'], [])

    def test_denied_status_reports_the_denial_even_with_incomplete_wsrep_identity(self):
        for engine, fixture_name in (('mysql', 'mysql-8.4-gtid-error'), ('mariadb', 'mariadb-11.4-error')):
            for phase in ('preflight', 'prepare', 'first_iteration', 'final_recheck'):
                with self.subTest(engine=engine, phase=phase):
                    self.reset_workspace()
                    original, _ = fixtures.status(fixture_name)
                    original['settings']['server_identity']['wsrep_gcomm_uuid'] = fixtures.U
                    if engine == 'mariadb':
                        original['settings']['server_identity']['wsrep_node_name'] = 'reviewed-node'
                    original.pop('server_identity', None)
                    report, body = self.reviewed(original)
                    denied, _ = fixtures.status(engine + ('-8.4-denied' if engine == 'mysql' else '-11.4-denied'))
                    self.assertFalse(denied['available'])
                    self.assertNotEqual(denied['settings']['server_identity'], body['expect']['server_identity'])
                    before = {'preflight': 0, 'prepare': 1, 'first_iteration': 2, 'final_recheck': 4}[phase]
                    conn = fixtures.TestReviewGateSurfaces.connection()
                    grants = privileges.parse_grants(['GRANT ALL PRIVILEGES ON *.* TO `operator`@`%`'],
                                                     engine=engine, version=report['server_version'])
                    with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                            mock.patch.object(rp, 'read_status', side_effect=[report] * before + [denied]), \
                            mock.patch.object(privileges, 'read_privileges', return_value=grants), \
                            mock.patch.object(rp.threading, 'Thread') as thread:
                        self.synchronous_worker(thread)
                        if phase == 'preflight':
                            with self.assertRaises(ValueError) as error:
                                ui.api_response(START, body, self.workspace)
                            message = str(error.exception)
                        else:
                            answer = ui.api_response(START, body, self.workspace)
                            message = answer['message']
                            self.assertEqual(answer['skips_done'], 0)
                    self.assertIn(denied['message'], message)
                    self.assertNotIn('identity changed', message)
                    conn.run_write.assert_not_called()
                    conn.run.assert_not_called()

    @staticmethod
    def changed_worker(report, field):
        changed = copy.deepcopy(report)
        row = changed['channels'][0]
        if field == 'table':
            # read_status extracts the underlying worker's table here while
            # retaining the coordinator's original error number/text/time.
            row['sql']['error']['table'] = 'shop.other_table'
        else:
            key = 'message' if field == 'message_token' else field
            value = {
                'errno': 1032, 'message': 'Different underlying worker failure',
                'timestamp': '2026-11-27 12:00:00.000001',
            }[key]
            for error in (row['worker']['error'], row['worker']['failed'][0]):
                error[key] = value
                if key == 'message':
                    # A fresh read binds the new raw text's token.
                    error['message_token'] = rp.error_token(value)
        return fixtures.replan(changed)

    def test_3030_review_requires_and_binds_every_displayed_worker_field(self):
        original, _ = fixtures.status('mysql-8.4-mta-3030-error')
        report, body = self.reviewed(original, codes=[1062, 1032])
        plan = rp.plan_skip(report, body['channel'])
        worker = plan['identity']['worker_error']
        self.assertEqual(worker, {
            'errno': plan['error']['errno'], 'message_token': rp.effective_error(report['channels'][0])['message_token'],
            'timestamp': report['channels'][0]['worker']['error']['timestamp'], 'table': plan['error']['table']})
        self.assertEqual(rp.check_expect(plan['identity']), plan['identity'])
        for field in (None, 'errno', 'message_token', 'timestamp', 'table'):
            with self.subTest(missing=field):
                incomplete = copy.deepcopy(plan['identity'])
                if field is None:
                    del incomplete['worker_error']
                else:
                    del incomplete['worker_error'][field]
                with self.assertRaisesRegex(ValueError, 'complete identity'):
                    rp.check_expect(incomplete)
        for field, value in (('errno', True), ('errno', 0), ('errno', 3030), ('message_token', {}),
                             ('message_token', 'Different underlying worker failure'),
                             ('timestamp', 1), ('table', [])):
            with self.subTest(malformed=field, value=value):
                malformed = copy.deepcopy(plan['identity'])
                malformed['worker_error'][field] = value
                with self.assertRaises(ValueError):
                    rp.check_expect(malformed)
        for field in worker:
            with self.subTest(field=field):
                changed = self.changed_worker(report, field)
                conn = fixtures.TestReviewGateSurfaces.connection()
                with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                        mock.patch.object(rp, 'read_status', return_value=changed):
                    with self.assertRaisesRegex(ValueError, 'worker error'):
                        ui.api_response(REVIEW, body, self.workspace)
                conn.run_write.assert_not_called()
                substituted = copy.deepcopy(body)
                substituted['first_failure'] = rp.plan_skip(changed, body['channel'])['identity']
                with mock.patch('myflames.connector.MySQLConnection') as connect, \
                        mock.patch.object(ui, '_with_saved_password') as password:
                    with self.assertRaisesRegex(ValueError, 'expired, changed or was already used'):
                        ui.api_response(START, substituted, self.workspace)
                connect.assert_not_called()
                password.assert_not_called()
                self.check_token(body)

    def test_3030_worker_changes_refuse_at_every_loop_read_even_with_both_codes_selected(self):
        original, _ = fixtures.status('mysql-8.4-mta-3030-error')
        phases = ('preflight', 'prepare', 'first_iteration', 'skip_recheck', 'final_recheck')
        grants = privileges.parse_grants(['GRANT ALL PRIVILEGES ON *.* TO `operator`@`%`'],
                                         engine='mysql', version=original['server_version'])
        for field in ('errno', 'message', 'timestamp', 'table'):
            for before, phase in enumerate(phases):
                with self.subTest(field=field, phase=phase):
                    self.reset_workspace()
                    report, body = self.reviewed(original, codes=[1062, 1032])
                    changed = self.changed_worker(report, field)
                    conn = fixtures.TestReviewGateSurfaces.connection()
                    with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                            mock.patch.object(rp, 'read_status', side_effect=[report] * before + [changed]), \
                            mock.patch.object(privileges, 'read_privileges', return_value=grants), \
                            mock.patch.object(rp.threading, 'Thread') as thread:
                        self.synchronous_worker(thread)
                        if phase == 'preflight':
                            with self.assertRaisesRegex(ValueError, 'worker error'):
                                ui.api_response(START, body, self.workspace)
                        else:
                            answer = ui.api_response(START, body, self.workspace)
                            self.assertEqual(answer['skips_done'], 0)
                            self.assertIn('worker error', answer['message'])
                            self.assertEqual(answer['state'], 'refused' if phase == 'prepare' else 'stopped')
                    conn.run_write.assert_not_called()
                    conn.run.assert_not_called()
                    conn.close.assert_called_once_with()
                    if before < 2:
                        self.check_token(body)
                    else:
                        self.assert_spent(body)

    def test_single_skip_3030_review_token_and_both_presend_checks_bind_worker_fields(self):
        original, _ = fixtures.status('mysql-8.4-mta-3030-error')
        grants = privileges.parse_grants(['GRANT ALL PRIVILEGES ON *.* TO `operator`@`%`'],
                                         engine='mysql', version=original['server_version'])
        for field in ('errno', 'message', 'timestamp', 'table'):
            for before in (0, 1):
                with self.subTest(field=field, before=before):
                    self.reset_workspace()
                    plan = rp.plan_skip(original, original['channels'][0]['name'])
                    body = {'connection': self.connection, 'channel': plan['channel'], 'expect': plan['identity'],
                            'statements': plan['statements'], 'confirmed': True}
                    conn = fixtures.TestReviewGateSurfaces.connection()
                    with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                            mock.patch.object(rp, 'read_status', return_value=original):
                        body.update(ui.api_response('/api/live/replication/skip/review', body, self.workspace))
                    changed = self.changed_worker(original, field)
                    tampered = dict(body, expect=rp.plan_skip(changed, plan['channel'])['identity'])
                    with mock.patch('myflames.connector.MySQLConnection') as connect, \
                            mock.patch.object(ui, '_with_saved_password') as password:
                        with self.assertRaisesRegex(ValueError, 'expired, changed or was already used'):
                            ui.api_response('/api/live/replication/skip', tampered, self.workspace)
                    connect.assert_not_called()
                    password.assert_not_called()
                    with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                            mock.patch.object(rp, 'read_status', side_effect=[original] * before + [changed]), \
                            mock.patch.object(privileges, 'read_privileges', return_value=grants):
                        answer = ui.api_response('/api/live/replication/skip', body, self.workspace)
                    self.assertEqual(answer['status'], 'refused')
                    self.assertIn('worker error', answer['message'])
                    conn.run_write.assert_not_called()
                    ui._review_tokens(self.workspace).check(body['review_token'], rp.OPERATION_SKIP,
                        ui._review_identity(self.connection, self.workspace), ui._replication_review_details(body))

    @staticmethod
    def summary_reports():
        original, _ = fixtures.status('mysql-8.4-on-permissive-error')
        def edit(sql, text, n):
            return text.replace("Duplicate entry '31'", "Duplicate entry '32'") \
                if 'replication_applier_status_by_worker' in sql else text
        changed, _ = fixtures.status('mysql-8.4-on-permissive-error', edit=edit)
        return original, changed

    def test_summary_worker_identity_validation_keeps_and_checks_all_fields(self):
        original, _changed = self.summary_reports()
        identity = rp.plan_skip(original, '')['identity']
        self.assertEqual(rp.check_expect(identity), identity)
        for field in ('errno', 'message_token', 'timestamp', 'table'):
            with self.subTest(missing=field):
                incomplete = copy.deepcopy(identity)
                del incomplete['worker_error'][field]
                with self.assertRaisesRegex(ValueError, 'complete identity'):
                    rp.check_expect(incomplete)
        for field, value in (('errno', True), ('errno', 0), ('errno', -1), ('errno', 3030),
                             ('message_token', {}), ('message_token', 'raw text'), ('timestamp', 1), ('table', [])):
            with self.subTest(malformed=field, value=value):
                malformed = copy.deepcopy(identity)
                malformed['worker_error'][field] = value
                with self.assertRaisesRegex(ValueError, 'complete identity'):
                    rp.check_expect(malformed)

    def test_summary_worker_changes_refuse_at_every_loop_read(self):
        original, changed = self.summary_reports()
        self.assertEqual(original['channels'][0]['sql']['error'], changed['channels'][0]['sql']['error'])
        grants = privileges.parse_grants(['GRANT ALL PRIVILEGES ON *.* TO `operator`@`%`'],
                                         engine='mysql', version=original['server_version'])
        phases = ('preflight', 'prepare', 'first_iteration', 'skip_recheck', 'final_recheck')
        for before, phase in enumerate(phases):
            with self.subTest(phase=phase):
                self.reset_workspace()
                _report, body = self.reviewed(original)
                conn = fixtures.TestReviewGateSurfaces.connection()
                with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                        mock.patch.object(rp, 'read_status', side_effect=[original] * before + [changed]), \
                        mock.patch.object(privileges, 'read_privileges', return_value=grants), \
                        mock.patch.object(rp.threading, 'Thread') as thread:
                    self.synchronous_worker(thread)
                    if phase == 'preflight':
                        with self.assertRaisesRegex(ValueError, 'worker error message'):
                            ui.api_response(START, body, self.workspace)
                    else:
                        answer = ui.api_response(START, body, self.workspace)
                        self.assertEqual(answer['skips_done'], 0)
                        self.assertIn('worker error message', answer['message'])
                conn.run_write.assert_not_called()
                conn.run.assert_not_called()
                if before < 2:
                    self.check_token(body)
                else:
                    self.assert_spent(body)

    def test_summary_worker_single_skip_token_and_presend_reads_bind_cause(self):
        original, changed = self.summary_reports()
        grants = privileges.parse_grants(['GRANT ALL PRIVILEGES ON *.* TO `operator`@`%`'],
                                         engine='mysql', version=original['server_version'])
        for before in (0, 1):
            with self.subTest(before=before):
                self.reset_workspace()
                plan = rp.plan_skip(original, '')
                body = {'connection': self.connection, 'channel': '', 'expect': plan['identity'],
                        'statements': plan['statements'], 'confirmed': True}
                conn = fixtures.TestReviewGateSurfaces.connection()
                with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                        mock.patch.object(rp, 'read_status', return_value=original):
                    body.update(ui.api_response('/api/live/replication/skip/review', body, self.workspace))
                for remove in (False, True):
                    substituted = copy.deepcopy(body)
                    if remove:
                        del substituted['expect']['worker_error']
                    else:
                        substituted['expect'] = rp.plan_skip(changed, '')['identity']
                    with mock.patch('myflames.connector.MySQLConnection') as connect, \
                            mock.patch.object(ui, '_with_saved_password') as password:
                        with self.assertRaisesRegex(ValueError, 'expired, changed or was already used'):
                            ui.api_response('/api/live/replication/skip', substituted, self.workspace)
                    connect.assert_not_called()
                    password.assert_not_called()
                with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                        mock.patch.object(rp, 'read_status', side_effect=[original] * before + [changed]), \
                        mock.patch.object(privileges, 'read_privileges', return_value=grants):
                    answer = ui.api_response('/api/live/replication/skip', body, self.workspace)
                self.assertEqual(answer['status'], 'refused')
                self.assertIn('worker error message', answer['message'])
                conn.run_write.assert_not_called()
                ui._review_tokens(self.workspace).check(body['review_token'], rp.OPERATION_SKIP,
                    ui._review_identity(self.connection, self.workspace), ui._replication_review_details(body))

    def test_worker_launch_failure_keeps_same_review_and_expiry_then_retry_consumes_once(self):
        for failure in ('constructor', 'start'):
            with self.subTest(failure=failure):
                self.reset_workspace()
                report, body = self.reviewed()
                tokens = ui._review_tokens(self.workspace)
                entry = tokens.entries[body['review_token']]
                conn = fixtures.TestReviewGateSurfaces.connection()
                with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                        mock.patch.object(rp, 'read_status', return_value=report), \
                        mock.patch.object(rp.threading, 'Thread') as thread:
                    thread.return_value.ident = None
                    if failure == 'constructor':
                        thread.side_effect = RuntimeError('worker creation failed')
                    else:
                        thread.return_value.start.side_effect = RuntimeError('worker creation failed')
                    with self.assertRaisesRegex(RuntimeError, 'worker creation failed'):
                        ui.api_response(START, body, self.workspace)
                identity = ui._review_identity(self.connection, self.workspace)
                self.assertEqual(self.registry.status(identity)['loops'], [])
                self.assertEqual(tokens.entries[body['review_token']], entry)
                self.check_token(body)
                conn.run_write.assert_not_called()
                conn.close.assert_called_once_with()
                with mock.patch('myflames.connector.MySQLConnection') as connect:
                    with self.assertRaisesRegex(ValueError, 'expired, changed or was already used'):
                        ui.api_response(START, dict(body, max_skips=1000), self.workspace)
                connect.assert_not_called()
                retry = fixtures.TestReviewGateSurfaces.connection()
                with mock.patch('myflames.connector.MySQLConnection', return_value=retry), \
                        mock.patch.object(rp, 'read_status', return_value=report), \
                        mock.patch.object(rp.threading, 'Thread') as thread:
                    answer = ui.api_response(START, body, self.workspace)
                self.assertEqual(answer['state'], 'starting')
                self.assertEqual(len(self.registry.status(identity)['loops']), 1)
                thread.return_value.start.assert_called_once_with()
                self.assert_spent(body)
                with mock.patch('myflames.connector.MySQLConnection') as connect:
                    with self.assertRaisesRegex(ValueError, 'expired, changed or was already used'):
                        ui.api_response(START, body, self.workspace)
                connect.assert_not_called()

    def test_expired_commit_after_real_worker_launch_cancels_worker_before_any_read(self):
        report, body = self.reviewed()
        tokens = ui._review_tokens(self.workspace)
        expiry = tokens.entries[body['review_token']][1]
        launched = []

        class ExpiringThread(REAL_THREAD):
            def start(worker):
                REAL_THREAD.start(worker)
                launched.append(worker)
                # Simulate expiry while the successfully launched worker is
                # parked behind the authorization lock. Keep real token logic.
                tokens.clock = lambda: expiry + 1

        conn = fixtures.TestReviewGateSurfaces.connection()
        with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                mock.patch.object(rp, 'read_status', return_value=report) as read, \
                mock.patch.object(rp.threading, 'Thread', ExpiringThread):
            with self.assertRaisesRegex(ValueError, 'expired, changed or was already used'):
                ui.api_response(START, body, self.workspace)
        self.assertEqual(read.call_count, 2, 'only caller preflight and prepare may read')
        self.assertEqual(len(launched), 1)
        self.assertFalse(launched[0].is_alive())
        self.assertEqual(self.registry.status(ui._review_identity(self.connection, self.workspace))['loops'], [])
        conn.run_write.assert_not_called()
        conn.run.assert_not_called()
        conn.close.assert_called_once_with()
        self.assertEqual([(row['status'], row['outcome']) for row in self.records()], [('refused', 'unsent')])

    def test_concurrent_retry_after_launch_failure_commits_only_one_worker(self):
        report, body = self.reviewed()
        barrier = threading.Barrier(2)
        local = threading.local()
        answers, errors, clients = [], [], []

        def connection_factory(**kwargs):
            conn = fixtures.TestReviewGateSurfaces.connection()
            clients.append(conn)
            return conn

        def read(conn):
            local.reads = getattr(local, 'reads', 0) + 1
            if local.reads == 2:
                barrier.wait(timeout=5)
            return report

        def start():
            try:
                answers.append(ui.api_response(START, body, self.workspace))
            except BaseException as exc:
                errors.append(exc)

        with mock.patch('myflames.connector.MySQLConnection', side_effect=connection_factory), \
                mock.patch.object(rp, 'read_status', side_effect=read), \
                mock.patch.object(rp.threading, 'Thread') as worker:
            worker.return_value.ident = None
            worker.return_value.start.side_effect = [RuntimeError('worker creation failed'), None]
            callers = [REAL_THREAD(target=start, name='launch-retry-%d' % n) for n in range(2)]
            for caller in callers:
                caller.start()
            for caller in callers:
                caller.join(10)
            self.assertTrue(all(not caller.is_alive() for caller in callers))
            self.assertEqual(len(answers), 1, repr(errors))
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], RuntimeError)
            self.assertEqual(str(errors[0]), 'worker creation failed')
            self.assertEqual(worker.return_value.start.call_count, 2)
        self.assert_spent(body)
        loops = self.registry.status(ui._review_identity(self.connection, self.workspace))['loops']
        self.assertEqual(len(loops), 1)
        self.assertEqual(loops[0]['state'], 'starting')
        for client in clients:
            client.run_write.assert_not_called()
            client.run.assert_not_called()

    def test_single_threaded_review_and_skip_send_applying_gtid_not_statement_text(self):
        src = fixtures.TestServerWrittenTransactionFields.SRC84
        true_gtid, evil_gtid = src + ':13', src + ':999'
        text = ("Error 'Table 'ignored_db.t1' doesn't exist' on query. Default database: 'shop'. "
                "Query: 'CREATE TABLE shop.t2 LIKE ignored_db.t1 /* failed executing transaction '%s' */'" % evil_gtid)
        report, _ = fixtures.status('mysql-8.4-gtid-error',
                                    edit=fixtures.TestServerWrittenTransactionFields.sts84_edit(text, errno='1146'))
        plan = rp.plan_skip(report, '')
        self.assertTrue(plan['available'], plan['message'])
        self.assertEqual(plan['identity']['gtid'], true_gtid)
        self.assertEqual(plan['statements'][0], "SET GTID_NEXT = '%s'" % true_gtid)
        body = {'connection': dict(self.connection, password='hunter2-not-real'), 'channel': '',
                'expect': copy.deepcopy(plan['identity']), 'statements': list(plan['statements']), 'confirmed': True}
        grants = privileges.parse_grants(['GRANT ALL PRIVILEGES ON *.* TO `operator`@`%`'],
                                         engine='mysql', version='8.4.11')
        conn = fixtures.TestReviewGateSurfaces.connection()
        with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                mock.patch.object(rp, 'read_status', side_effect=[copy.deepcopy(report)]), \
                mock.patch.object(privileges, 'read_privileges', return_value=grants), \
                mock.patch.object(rp, 'read_receiver_identity', return_value=((1, 'version-check', 1),)):
            review = ui.api_response('/api/live/replication/skip/review', body, self.workspace)
        self.assertIn('review_token', review)
        body['review_token'] = review['review_token']
        conn = fixtures.TestReviewGateSurfaces.connection()
        with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                mock.patch.object(rp, 'read_status', side_effect=[copy.deepcopy(report) for _ in range(3)]), \
                mock.patch.object(privileges, 'read_privileges', return_value=grants), \
                mock.patch.object(rp, 'read_receiver_identity', return_value=((1, 'version-check', 1),)):
            answer = ui.api_response('/api/live/replication/skip', body, self.workspace)
        self.assertEqual(answer['status'], 'skipped')
        self.assertIn('the failing GTID', answer['verified'])
        script = conn.run_write.call_args_list[0].args[0]
        self.assertIn("SET GTID_NEXT = '%s'" % true_gtid, script)
        self.assertNotIn(evil_gtid, script)

    def test_conflicting_transaction_evidence_refuses_skip_and_loop_review(self):
        original, _ = fixtures.status('mysql-8.4-gtid-error')
        plan = rp.plan_skip(original, '')
        src = fixtures.TestServerWrittenTransactionFields.SRC84
        worker_conflict, _ = fixtures.status(
            'mysql-8.4-gtid-error',
            edit=lambda sql, out, n: out.replace('\t%s:13\t2026-10-15 16:11:00.529635' % src,
                                                 '\t%s:14\t2026-10-15 16:11:00.529635' % src)
            if isinstance(out, str) and 'replication_applier_status_by_worker' in sql else out)
        text = ("Error 'Table 'ignored_db.t1' doesn't exist' on query. Default database: 'shop'. "
                "Query: 'CREATE TABLE shop.t2 LIKE ignored_db.t1'")
        sts_conflict, _ = fixtures.status(
            'mysql-8.4-gtid-error',
            edit=fixtures.TestServerWrittenTransactionFields.sts84_edit(text, errno='1146', relay_gtid=src + ':14'))
        for label, bad_report in (('worker_conflict', worker_conflict), ('applier_relay_conflict', sts_conflict)):
            for loop in (False, True):
                with self.subTest(case=label, loop=loop):
                    self.reset_workspace()
                    body = {'connection': dict(self.connection), 'channel': '',
                            'statements': list(plan['statements']), 'confirmed': True}
                    if loop:
                        body.update(expect={'engine': original['engine'],
                                            'server_identity': plan['identity']['server_identity']},
                                    first_failure=copy.deepcopy(plan['identity']),
                                    codes=[1062, 1146], max_skips=2, max_minutes=10, poll_s=2,
                                    receiver_guard='off')
                        path = REVIEW
                    else:
                        body['expect'] = copy.deepcopy(plan['identity'])
                        path = '/api/live/replication/skip/review'
                    conn = fixtures.TestReviewGateSurfaces.connection()
                    with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                            mock.patch.object(rp, 'read_status', return_value=copy.deepcopy(bad_report)):
                        with self.assertRaisesRegex(ValueError, 'APPLYING_TRANSACTION'):
                            ui.api_response(path, body, self.workspace)
                    self.assertEqual(dict(ui._review_tokens(self.workspace).entries), {})
                    conn.run_write.assert_not_called()

