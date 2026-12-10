"""Workspace endpoints (ui._lifecycle_*) for upgrade-check, dump, restore, clone.

Replays only: the server answers come from test/fixtures/lifecycle (recorded
live) or ReplayConnection; tool runs are replaced by in-process jobs. HOME is
a temporary directory and the secret backend is the vault, so no test touches
~/.myflames or the keychain.
"""
import io
import json
import os
import tempfile
import threading
import types
import unittest
from unittest import mock

from myflames import dbops, lifecycle as lc, ui
from myflames.connector import ConnectorError
from myflames.workspace_store import WorkspaceStore

from test_lifecycle import ReplayConnection

PASSWORD = 'pw with spaces'


def fake_plan(operation='restore', target='127.0.0.1:3306', ready=True):
    server = {'engine': 'mysql', 'version': '8.4.11', 'variables': {},
              'identity': {'hostname': 'db1', 'server_uuid': 'u1'}}
    return {'schema_version': 'lifecycle-plan-1.0', 'operation': operation, 'request': {}, 'server': server,
            'connection_key': '[]', 'tool': {'name': 'mysql', 'version': 'mysql Ver 8.4.8'}, 'target': target,
            'commands': ['mysql --defaults-extra-file=<0600 file> < /backups/dump.sql'],
            'checks': [{'check': 'privileges', 'status': 'passed', 'reason': 'hint'}],
            'warnings': ['Restore cannot be undone.'], 'ready': ready, 'binding': 'b'}


def finished_job(operation, status='completed'):
    return lc.LifecycleJob(operation, lambda job: {'status': status, 'verification': [
        {'check': 'row_count', 'status': 'passed' if status == 'completed' else 'failed', 'reason': 'exact',
         'schema': 'app', 'table': 't', 'expected': 2, 'actual': 2 if status == 'completed' else 3}]})


class Isolated(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {'HOME': self.tmp.name, 'USERPROFILE': self.tmp.name,
                                           'MYFLAMES_SECRET_BACKEND': 'vault'})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('MYFLAMES_VAULT_PASSPHRASE', None)
        detect = mock.patch.object(lc, 'detect_tools', return_value={'tools': {}})
        detect.start()
        self.addCleanup(detect.stop)

class JobSnapshots(Isolated):
    def test_started_on_keeps_only_the_original_public_destination(self):
        for operation in ('dump', 'restore', 'clone'):
            with self.subTest(operation=operation):
                connection = {'host': 'original.example', 'port': 3310, 'user': 'private-user',
                              'password': PASSWORD, 'ssh_host': 'original-bastion', 'ssh_port': 2222,
                              'ssh_user': 'private-ssh-user', 'ssh_key': '/private/key',
                              'ssh_password': 'private-ssh-password', 'profile_id': 'private-profile'}
                job = lc.LifecycleJob(operation, lambda unused: {'status': 'completed'}, connection)
                # Neither editing the caller's connection nor a returned
                # snapshot may change the endpoint shown by later snapshots.
                connection.update(host='edited.example', port=3311, ssh_host='edited-bastion', ssh_port=2200)
                snapshot = job.snapshot()
                expected = {'host': 'original.example', 'port': 3310,
                            'ssh_host': 'original-bastion', 'ssh_port': 2222}
                self.assertEqual(snapshot['started_on'], expected)
                self.assertIsInstance(snapshot['started_on']['host'], str)
                self.assertIsInstance(snapshot['started_on']['port'], int)
                for private in (PASSWORD, 'private-user', '/private/key', 'private-ssh-password',
                                'private-ssh-user', 'private-profile', 'edited-bastion'):
                    self.assertNotIn(private, json.dumps(snapshot))
                snapshot['started_on'].update(host='spoofed.example', port=3312, ssh_host='spoofed-bastion')
                self.assertEqual(job.run()['started_on'], expected)

    def test_started_on_plain_connection_and_default_ssh_port(self):
        for connection, expected in (({}, {'host': '127.0.0.1', 'port': 3306}),
                                     ({'ssh_host': 'bastion'}, {'host': '127.0.0.1', 'port': 3306,
                                                               'ssh_host': 'bastion', 'ssh_port': 22})):
            with self.subTest(connection=connection):
                self.assertEqual(lc.LifecycleJob('dump', lambda unused: None, connection).snapshot()['started_on'], expected)


    def test_background_failure_categories_classify_connection_and_input(self):
        for exc, category in ((ConnectorError('ERROR 2003: Cannot connect'), 'connection'),
                              (ValueError('Invalid input'), 'input')):
            with self.subTest(category=category):
                def work(job):
                    raise exc
                connection = {'host': '127.0.0.1', 'port': 3306, 'user': 'u'}
                result = lc.LifecycleJob('dump', work, connection).run()
                self.assertEqual(result['state'], 'failed')
                self.assertEqual(result['result']['failure_category'], category)

class Endpoints(Isolated):
    def setUp(self):
        super(Endpoints, self).setUp()
        self.workspace = types.SimpleNamespace(store=WorkspaceStore(), lifecycle=lc.LifecycleJobs())
        self.addCleanup(self.workspace.lifecycle.close)
        self.connection = {'host': '127.0.0.1', 'port': 3306, 'user': 'u', 'password': PASSWORD}

    def reviewed(self, payload):
        payload = dict(payload)
        plan = payload.get('plan')
        if isinstance(plan, dict):
            payload['plan'] = dict(plan)
            payload['plan']['review_token'] = ui._review_tokens(self.workspace).issue('lifecycle',
                ui._review_identity(payload.get('connection'), self.workspace), ui._lifecycle_review_details(plan))
        return payload

    def call(self, path, payload):
        if path == '/api/lifecycle/start':
            payload = self.reviewed(payload)
        return ui.api_response(path, payload, self.workspace)

    def test_paths_are_registered(self):
        self.assertIn('/api/lifecycle/start', ui._WRITE_PATHS)
        for path in ui._LIFECYCLE_READ_PATHS + ui._LIFECYCLE_WRITE_PATHS:
            self.assertIn(path, ui._CONNECTION_PATHS)
        for path in ('/api/lifecycle/status', '/api/lifecycle/cancel', '/api/lifecycle/dump-info'):
            self.assertNotIn(path, ui._CONNECTION_PATHS)
            self.assertIn(path, ui._LIFECYCLE_PATHS)
        self.assertNotIn('/api/lifecycle/dump-info', ui._LIFECYCLE_READ_PATHS)
        # Real HTTP parsing/routing, without a listening socket: sandboxed
        # test runners may prohibit bind even on loopback.
        self.workspace.origin, self.workspace.token = 'http://127.0.0.1:8765', 'test-token'
        self.workspace.cookie_name, self.workspace.session_secret = 'test-cookie', 'test-session'
        request = (b'POST /api/lifecycle/status HTTP/1.0\r\nHost: 127.0.0.1:8765\r\n'
                   b'Origin: http://127.0.0.1:8765\r\nCookie: test-cookie=test-session\r\n'
                   b'Content-Type: application/json\r\nX-Myflames-Token: test-token\r\n'
                   b'Content-Length: 11\r\n\r\n{"id": "x"}')
        connection = mock.Mock()
        connection.makefile.return_value = io.BytesIO(request)
        chunks = []
        connection.sendall.side_effect = chunks.append
        ui.WorkspaceHandler(connection, ('127.0.0.1', 1234), self.workspace)
        response = b''.join(chunks)
        self.assertTrue(response.startswith(b'HTTP/1.0 400'), response)
        self.assertIn(b'No such job', response)

    def test_start_needs_confirmation_and_audits_the_refusal(self):
        with mock.patch.object(lc, '_connect', side_effect=AssertionError('must not connect')):
            result = self.call('/api/lifecycle/start', {'operation': 'restore', 'plan': fake_plan(),
                                                        'connection': self.connection, 'typed_target': 'x'})
        self.assertEqual(result['state'], 'refused')
        self.assertEqual(result['result']['status'], 'needs_confirmation')
        records = self.workspace.store.audit_records()
        self.assertEqual([(r['status'], r['outcome'], r['surface']) for r in records],
                         [('refused', 'needs_confirmation', 'ui')])
        self.assertNotIn(PASSWORD, json.dumps(records))

    def test_read_only_profile_refuses_before_the_saved_password(self):
        profile = self.workspace.store.save('profile', {'name': 'ro', 'host': '127.0.0.1', 'port': 3306,
                                                         'user': 'u', 'read_only': True},
                                            password=PASSWORD, remember=True)
        connection = {'host': '127.0.0.1', 'port': 3306, 'user': 'u', 'profile_id': profile['id']}
        with mock.patch.object(self.workspace.store, 'connection_with_saved_password',
                               side_effect=AssertionError('password read before the policy')):
            result = self.call('/api/lifecycle/start', {'operation': 'dump', 'plan': fake_plan('dump'),
                                                        'connection': connection, 'confirmed': True})
        self.assertEqual(result['state'], 'refused')
        self.assertIn('read-only', result['error'])

    def test_restore_wrong_target_refuses_before_password_or_job(self):
        payload = {'operation': 'restore', 'plan': fake_plan(), 'connection': self.connection,
                   'confirmed': True, 'typed_target': 'wrong'}
        with mock.patch.object(ui, '_with_saved_password') as password, \
                mock.patch.object(lc, 'restore_job') as make, \
                mock.patch.object(ui, '_lifecycle_add') as add:
            with self.assertRaisesRegex(lc.Refused,
                    'Nothing was restored: the typed target does not match 127.0.0.1:3306.'):
                self.call('/api/lifecycle/start', payload)
        password.assert_not_called()
        make.assert_not_called()
        add.assert_not_called()
        records = self.workspace.store.audit_records()
        self.assertEqual([(r['status'], r['outcome']) for r in records], [('refused', 'target_mismatch')])
        self.assertEqual(records[0]['target'], payload['plan']['server']['identity'])
        self.assertNotIn('Partial', json.dumps(records))

    def test_not_ready_plan_is_refused_before_anything_is_sent(self):
        plan = fake_plan(ready=False)
        # The job re-plans in its own thread: the doubles stay until cleanup.
        for patcher in (mock.patch.object(lc, '_connect', return_value=ReplayConnection()),
                        mock.patch.object(lc, 'read_server', return_value=plan['server']),
                        mock.patch.object(lc, 'prepare_restore', return_value=dict(plan))):
            patcher.start()
            self.addCleanup(patcher.stop)
        started = self.call('/api/lifecycle/start', {'operation': 'restore', 'plan': plan,
                                                     'connection': self.connection, 'confirmed': True,
                                                     'typed_target': plan['target']})
        job = self.workspace.lifecycle.get(started['id'])
        job.wait(5)
        snapshot = job.snapshot()
        self.assertEqual(snapshot['state'], 'refused')
        self.assertIn('Preflight has failed checks', snapshot['error'])
        records = self.workspace.store.audit_records()
        self.assertTrue(any(r['status'] == 'refused' for r in records))
        self.assertNotIn(PASSWORD, json.dumps(records))

    def test_prepare_dump_refuses_an_existing_nonempty_directory(self):
        directory = os.path.join(os.path.realpath(self.tmp.name), 'occupied')
        os.mkdir(directory)
        open(os.path.join(directory, 'keep'), 'w').close()
        with mock.patch.object(lc, '_connect', return_value=ReplayConnection()):
            with self.assertRaisesRegex(lc.Refused, 'refusing to overwrite'):
                self.call('/api/lifecycle/prepare', {'operation': 'dump', 'directory': directory,
                                                     'connection': self.connection})

    def test_start_status_and_cancel(self):
        with mock.patch.object(lc, 'restore_job', return_value=finished_job('restore')) as make:
            started = self.call('/api/lifecycle/start', {'operation': 'restore', 'plan': fake_plan(),
                                                         'connection': self.connection, 'confirmed': True,
                                                         'typed_target': '127.0.0.1:3306'})
        self.assertEqual(make.call_args[1]['typed_target'], '127.0.0.1:3306')
        self.assertTrue(make.call_args[1]['confirmed'])
        self.assertEqual(make.call_args[0][0]['password'], PASSWORD)
        job = self.workspace.lifecycle.get(started['id'])
        job.wait(5)
        status = self.call('/api/lifecycle/status', {'id': started['id'], 'connection': self.connection})
        self.assertEqual(status['state'], 'done')
        self.assertEqual(self.call('/api/lifecycle/cancel', {'id': started['id'], 'connection': self.connection})['state'], 'done')
        with self.assertRaises(ValueError):
            self.call('/api/lifecycle/status', {'id': 'gone'})
        with self.assertRaises(ValueError):
            self.call('/api/lifecycle/start', {'operation': 'drop', 'plan': fake_plan()})
        with self.assertRaises(ValueError):
            self.call('/api/lifecycle/start', {'operation': 'dump', 'plan': fake_plan('restore'),
                                               'connection': self.connection, 'confirmed': True})

    def test_status_cancel_require_the_job_owner_without_loading_credentials(self):
        job = finished_job('restore')
        ui._lifecycle_add(self.workspace, job, 'target', self.connection)
        job.wait(5)
        with mock.patch.object(job, 'cancel') as cancel, \
                mock.patch.object(self.workspace.store, 'connection_with_saved_password') as password:
            for route in ('status', 'cancel'):
                for connection in (None, {}, dict(self.connection, host='other'),
                                   dict(self.connection, user='other'), dict(self.connection, port=3307),
                                   dict(self.connection, ssl_mode='REQUIRED'),
                                   dict(self.connection, profile_id='other')):
                    with self.subTest(route=route, connection=connection), self.assertRaisesRegex(ValueError, 'No such job'):
                        self.call('/api/lifecycle/' + route, {'id': job.id, 'connection': connection})
                with self.assertRaisesRegex(ValueError, 'No such job'):
                    self.call('/api/lifecycle/' + route, {'id': 'gone', 'connection': self.connection})
            cancel.assert_not_called()
            for route in ('status', 'cancel'):
                result = self.call('/api/lifecycle/' + route, {'id': job.id, 'connection':
                                   dict(self.connection, type='development', read_only=True, password='changed')})
                self.assertEqual(result['id'], job.id)
            cancel.assert_called_once_with()
            password.assert_not_called()

    def _running_job(self, operation='restore'):
        started = threading.Event()
        def work(job):
            started.set()
            job.cancelled.wait(5)
            job.check_cancel()
            return {'status': 'completed', 'verification': []}
        job = lc.LifecycleJob(operation, work, self.connection)
        return job, started

    def test_unsaved_draft_cannot_use_the_owners_profile_id_until_its_endpoint_is_saved(self):
        store = self.workspace.store
        owner = store.save('profile', {'name': 'primary', 'host': '127.0.0.1', 'port': 3306, 'user': 'u'},
                           password=PASSWORD, remember=True)
        start_conn = {'profile_id': owner['id'], 'host': '127.0.0.1', 'port': 3306, 'user': 'u'}
        running, began = self._running_job('dump')
        with mock.patch.object(lc, 'dump_job', return_value=running):
            started = self.call('/api/lifecycle/start', {'operation': 'dump', 'plan': fake_plan('dump'),
                                                         'connection': start_conn, 'confirmed': True})
        self.addCleanup(running.close)
        self.assertTrue(began.wait(5))
        self.assertEqual(started['started_on'], {'host': '127.0.0.1', 'port': 3306})

        draft = dict(start_conn, host='192.0.2.9', port=3307, user='other')
        drafts = (draft, dict(start_conn, user='other'), dict(start_conn, ssl_mode='REQUIRED'),
                  dict(start_conn, ssh_host='bastion.example', ssh_user='ops', ssh_port=2222),
                  dict(start_conn, host=['invalid'], port='invalid'),
                  dict(start_conn, profile_id={'invalid': owner['id']}))
        with mock.patch.object(running, 'cancel', wraps=running.cancel) as cancel, \
                mock.patch.object(lc, '_connect', side_effect=AssertionError('must not connect')), \
                mock.patch.object(store, 'connection_with_saved_password',
                                  side_effect=AssertionError('must not load passwords')):
            for unsaved in drafts:
                with self.subTest(draft=unsaved):
                    self.assertEqual(self.call('/api/lifecycle/jobs', {'connection': unsaved})['jobs'], [])
                    for route in ('status', 'cancel'):
                        with self.assertRaisesRegex(ValueError, '^No such job\\.$'):
                            self.call('/api/lifecycle/' + route, {'id': running.id, 'connection': unsaved})
            cancel.assert_not_called()
            self.assertFalse(running.cancelled.is_set())

            # Saving the endpoint, rather than merely carrying its profile id,
            # makes the same draft an authorized saved-connection owner.
            store.save('profile', dict(draft, name='primary'), owner['id'], remember=False)
            listed = self.call('/api/lifecycle/jobs', {'connection': draft})['jobs']
            self.assertEqual([job['id'] for job in listed], [running.id])
            self.assertEqual(listed[0]['owner_match'], 'saved_connection')
            self.assertEqual(listed[0]['started_on'], {'host': '127.0.0.1', 'port': 3306})
            status = self.call('/api/lifecycle/status', {'id': running.id, 'connection': draft})
            self.assertEqual(status['owner_match'], 'saved_connection')
            self.assertEqual(status['started_on'], {'host': '127.0.0.1', 'port': 3306})
            self.call('/api/lifecycle/cancel', {'id': running.id, 'connection': draft})
            cancel.assert_called_once_with()
        running.wait(5)
        self.assertEqual(running.snapshot()['state'], 'cancelled')

    def test_stale_group_cannot_list_check_or_cancel_even_with_a_matching_owner(self):
        store = self.workspace.store
        owner = store.save('profile', {'name': 'member', 'host': '127.0.0.1', 'port': 3306, 'user': 'u'})
        store.save_connection_group('before', [owner['id']])
        original = dict(self.connection, profile_id=owner['id'])
        job = lc.LifecycleJob('dump', lambda unused: {'status': 'completed'}, original)
        ui._lifecycle_add(self.workspace, job, 'target', original)
        job.wait(5)
        store.save('profile', dict(owner, host='edited.example'), owner['id'])
        store.save_connection_group('after', [owner['id']])
        edited = dict(original, host='edited.example')
        with mock.patch.object(job, 'cancel', wraps=job.cancel) as cancel, \
                mock.patch.object(lc, '_connect', side_effect=AssertionError('registry must not connect')), \
                mock.patch.object(store, 'connection_with_saved_password',
                                  side_effect=AssertionError('registry must not load passwords')):
            # Both the old endpoint match and the edited saved-owner match
            # must fail under a revoked group claim. A plain open still works.
            for connection in (original, edited):
                for group in ('before', '', 'missing'):
                    stale = dict(connection, group_name=group)
                    with self.subTest(connection=connection, group=group):
                        denied = self.call('/api/lifecycle/jobs', {'connection': stale})
                        self.assertEqual(denied['jobs'], [])
                        self.assertIs(denied['scope_denied'], True)
                        for route in ('status', 'cancel'):
                            with self.assertRaisesRegex(ValueError, 'No such job'):
                                self.call('/api/lifecycle/' + route, {'connection': stale, 'id': job.id})
            cancel.assert_not_called()
            for connection in (original, edited, dict(edited, group_name='after')):
                allowed = self.call('/api/lifecycle/jobs', {'connection': connection})
                self.assertIs(allowed['scope_denied'], False)
                self.assertEqual(allowed['jobs'][0]['id'], job.id)
                self.assertEqual(self.call('/api/lifecycle/status', {'connection': connection, 'id': job.id})['id'], job.id)
            self.call('/api/lifecycle/cancel', {'connection': dict(edited, group_name='after'), 'id': job.id})
            cancel.assert_called_once_with()

    def test_saved_connection_owner_can_check_list_and_cancel_after_endpoint_edit(self):
        store = self.workspace.store
        owner = store.save('profile', {'name': 'primary', 'host': '127.0.0.1', 'port': 3306, 'user': 'u'},
                           password=PASSWORD, remember=True)
        other_old = store.save('profile', {'name': 'same-old', 'host': '127.0.0.1', 'port': 3306, 'user': 'u'},
                               password='other-old-pw', remember=True)
        new_fields = {'host': '10.0.0.2', 'port': 3307, 'user': 'u2', 'ssl_mode': 'REQUIRED',
                      'ssh_host': 'bastion.example', 'ssh_user': 'ops', 'ssh_port': 2222}
        other_new = store.save('profile', dict(new_fields, name='same-new'),
                               password='other-new-pw', remember=True)
        store.save_connection_group('G1', [owner['id'], other_new['id']])

        start_conn = {'profile_id': owner['id'], 'host': '127.0.0.1', 'port': 3306, 'user': 'u', 'group_name': 'G1'}
        running, began = self._running_job('dump')
        with mock.patch.object(lc, 'dump_job', return_value=running):
            started = self.call('/api/lifecycle/start', {'operation': 'dump', 'plan': fake_plan('dump'),
                                                         'connection': start_conn, 'confirmed': True,
                                                         'typed_target': '127.0.0.1:3306'})
        self.assertTrue(began.wait(5))
        job = self.workspace.lifecycle.get(started['id'])
        self.addCleanup(job.close)

        # Edit the owner's saved endpoint and rename its connection group.
        store.save('profile', dict(new_fields, name='primary'), owner['id'],
                   password='new-owner-pw', remember=True)
        store.save_connection_group('G2', [owner['id'], other_new['id']], previous_name='G1')

        edited_owner_group = dict(new_fields, profile_id=owner['id'], group_name='G2')
        edited_owner_plain = dict(new_fields, profile_id=owner['id'])
        same_start_renamed_group = dict(start_conn, group_name='G2', type='development', read_only=True)
        strangers = (
            dict(new_fields, profile_id=other_new['id'], group_name='G2'),
            dict(new_fields, profile_id=other_new['id']),
            {'profile_id': other_old['id'], 'host': '127.0.0.1', 'port': 3306, 'user': 'u'},
            dict(new_fields, group_name='G2'),
            dict(new_fields),
            dict(new_fields, profile_id=''),
            {'host': '127.0.0.1', 'port': 3306, 'user': 'u', 'group_name': 'G2'},
            {'host': '127.0.0.1', 'port': 3306, 'user': 'u', 'profile_id': ''},
            dict(new_fields, profile_id=123),
            dict(new_fields, profile_id=[owner['id']]),
            dict(new_fields, profile_id='x' * 201),
        )
        with mock.patch.object(job, 'cancel', wraps=job.cancel) as cancel, \
                mock.patch.object(lc, '_connect', side_effect=AssertionError('cancel/status must not connect')), \
                mock.patch.object(store, 'connection_with_saved_password',
                                  side_effect=AssertionError('cancel/status must not load passwords')):
            # Abuse cases: another saved connection with the same new/old
            # endpoint, an unsaved connection, and malformed profile ids are
            # all refused without calling cancel.
            for stranger in strangers:
                with self.subTest(stranger=stranger):
                    self.assertEqual(self.call('/api/lifecycle/jobs', {'connection': stranger})['jobs'], [])
                    for route in ('status', 'cancel'):
                        with self.assertRaisesRegex(ValueError, 'No such job'):
                            self.call('/api/lifecycle/' + route, {'id': job.id, 'connection': stranger})
            cancel.assert_not_called()
            self.assertFalse(job.cancelled.is_set())

            # Endpoint-equal requests (including after a group rename or policy
            # edit) and the owner's edited saved connection keep access.
            for allowed, expected_match in ((same_start_renamed_group, 'endpoint'),
                                            (edited_owner_group, 'saved_connection'),
                                            (edited_owner_plain, 'saved_connection')):
                with self.subTest(allowed=allowed):
                    listed = self.call('/api/lifecycle/jobs', {'connection': allowed})['jobs']
                    self.assertEqual([j['id'] for j in listed], [job.id])
                    self.assertEqual(listed[0]['owner_match'], expected_match)
                    self.assertEqual(listed[0]['started_on'], {'host': '127.0.0.1', 'port': 3306})
                    status = self.call('/api/lifecycle/status', {'id': job.id, 'connection': allowed})
                    self.assertEqual(status['id'], job.id)
                    self.assertEqual(status['state'], 'running')
                    self.assertEqual(status['owner_match'], expected_match)
                    self.assertEqual(status['started_on'], {'host': '127.0.0.1', 'port': 3306})

            # Owner cancels the running job using its edited saved connection.
            cancelled = self.call('/api/lifecycle/cancel', {'id': job.id, 'connection': edited_owner_group})
            self.assertEqual(cancelled['id'], job.id)
            cancel.assert_called_once_with()
        job.wait(5)
        self.assertEqual(job.snapshot()['state'], 'cancelled')

    def test_saved_connection_owner_can_cancel_running_restore_and_clone_after_endpoint_edit(self):
        store = self.workspace.store
        owner = store.save('profile', {'name': 'recipient', 'host': '127.0.0.1', 'port': 3306,
                                       'user': 'u', 'ssl_mode': 'REQUIRED'},
                           password=PASSWORD, remember=True)
        owner_conn = {'profile_id': owner['id'], 'host': '127.0.0.1', 'port': 3306,
                      'user': 'u', 'ssl_mode': 'REQUIRED'}
        edited_conn = {'profile_id': owner['id'], 'host': '10.0.0.9', 'port': 3308,
                       'user': 'u2', 'ssl_mode': 'VERIFY_CA'}
        for operation in ('restore', 'clone'):
            with self.subTest(operation=operation):
                running, began = self._running_job(operation)
                if operation == 'restore':
                    payload = {'operation': 'restore', 'plan': fake_plan('restore'),
                               'connection': owner_conn, 'confirmed': True,
                               'typed_target': '127.0.0.1:3306'}
                    patch_target = 'restore_job'
                else:
                    saved_conn = self.connection
                    self.connection = dict(owner_conn)
                    try:
                        payload = self.clone_payload()
                    finally:
                        self.connection = saved_conn
                    patch_target = 'clone_job'
                with mock.patch.object(lc, patch_target, return_value=running):
                    started = self.call('/api/lifecycle/start', payload)
                self.assertTrue(began.wait(5))
                job = self.workspace.lifecycle.get(started['id'])
                self.addCleanup(job.close)
                store.save('profile', dict(edited_conn, name='recipient'), owner['id'],
                           password='new-pw', remember=True)
                with mock.patch.object(lc, '_connect', side_effect=AssertionError('must not connect')), \
                        mock.patch.object(store, 'connection_with_saved_password',
                                          side_effect=AssertionError('must not load passwords')):
                    status = self.call('/api/lifecycle/status', {'id': job.id, 'connection': edited_conn})
                    self.assertEqual(status['state'], 'running')
                    self.assertEqual(status['owner_match'], 'saved_connection')
                    self.assertEqual(status['started_on'], {'host': '127.0.0.1', 'port': 3306})
                    self.call('/api/lifecycle/cancel', {'id': job.id, 'connection': edited_conn})
                job.wait(5)
                self.assertEqual(job.snapshot()['state'], 'cancelled')
                # Restore saved profile endpoint for the next iteration.
                store.save('profile', dict(owner_conn, name='recipient'), owner['id'],
                           password=PASSWORD, remember=True)

    def test_owner_isolation_when_two_saved_connections_share_new_endpoint(self):
        store = self.workspace.store
        first = store.save('profile', {'name': 'first', 'host': '10.0.0.1', 'port': 3306, 'user': 'u'},
                           password='pw1', remember=True)
        second = store.save('profile', {'name': 'second', 'host': '10.0.0.2', 'port': 3306, 'user': 'u'},
                            password='pw2', remember=True)
        first_start = {'profile_id': first['id'], 'host': '10.0.0.1', 'port': 3306, 'user': 'u'}
        second_start = {'profile_id': second['id'], 'host': '10.0.0.2', 'port': 3306, 'user': 'u'}
        job1, began1 = self._running_job('dump')
        job2, began2 = self._running_job('dump')
        ui._lifecycle_add(self.workspace, job1, 'target-1', first_start)
        ui._lifecycle_add(self.workspace, job2, 'target-2', second_start)
        self.addCleanup(job1.close)
        self.addCleanup(job2.close)
        self.assertTrue(began1.wait(5))
        self.assertTrue(began2.wait(5))

        # Edit first to the exact same endpoint as second.
        store.save('profile', {'name': 'first', 'host': '10.0.0.2', 'port': 3306, 'user': 'u'},
                   first['id'], password='pw1-new', remember=True)
        first_edited = {'profile_id': first['id'], 'host': '10.0.0.2', 'port': 3306, 'user': 'u'}

        self.assertEqual([j['id'] for j in self.call('/api/lifecycle/jobs', {'connection': first_edited})['jobs']],
                         [job1.id])
        self.assertEqual([j['id'] for j in self.call('/api/lifecycle/jobs', {'connection': second_start})['jobs']],
                         [job2.id])
        for route in ('status', 'cancel'):
            with self.assertRaisesRegex(ValueError, 'No such job'):
                self.call('/api/lifecycle/' + route, {'id': job2.id, 'connection': first_edited})
            with self.assertRaisesRegex(ValueError, 'No such job'):
                self.call('/api/lifecycle/' + route, {'id': job1.id, 'connection': second_start})
        self.call('/api/lifecycle/cancel', {'id': job1.id, 'connection': first_edited})
        self.call('/api/lifecycle/cancel', {'id': job2.id, 'connection': second_start})
        job1.wait(5)
        job2.wait(5)
        self.assertEqual((job1.snapshot()['state'], job2.snapshot()['state']), ('cancelled', 'cancelled'))

    def test_unsaved_or_unknown_profile_start_keeps_strict_endpoint_ownership(self):
        ghost_conn = dict(self.connection, profile_id='not-in-store')
        job = finished_job('dump')
        with mock.patch.object(lc, 'dump_job', return_value=job):
            started = self.call('/api/lifecycle/start', {'operation': 'dump', 'plan': fake_plan('dump'),
                                                         'connection': ghost_conn, 'confirmed': True,
                                                         'typed_target': '127.0.0.1:3306'})
        self.workspace.lifecycle.get(started['id']).wait(5)
        # Exact start endpoint still works (endpointKey-equal).
        self.assertEqual(self.call('/api/lifecycle/status', {'id': started['id'], 'connection': ghost_conn})['id'],
                         started['id'])
        # A nonexistent profile_id is not a saved connection: endpoint edits do not match.
        moved_ghost = dict(ghost_conn, host='10.0.0.2')
        self.assertEqual(self.call('/api/lifecycle/jobs', {'connection': moved_ghost})['jobs'], [])
        for route in ('status', 'cancel'):
            with self.assertRaisesRegex(ValueError, 'No such job'):
                self.call('/api/lifecycle/' + route, {'id': started['id'], 'connection': moved_ghost})
        # A saved profile_id whose endpoint already did not match at start time
        # does not grant saved-connection ownership across other endpoints either.
        saved = self.workspace.store.save('profile', {'name': 'real', 'host': '10.0.0.1', 'port': 3306, 'user': 'u'},
                                          password='saved-pw', remember=True)
        mismatched_start = dict(self.connection, profile_id=saved['id'])
        job2 = finished_job('dump')
        with mock.patch.object(lc, 'dump_job', return_value=job2):
            started2 = self.call('/api/lifecycle/start', {'operation': 'dump', 'plan': fake_plan('dump'),
                                                          'connection': mismatched_start, 'confirmed': True,
                                                          'typed_target': '127.0.0.1:3306'})
        self.workspace.lifecycle.get(started2['id']).wait(5)
        self.assertEqual(self.call('/api/lifecycle/status',
                                   {'id': started2['id'], 'connection': mismatched_start})['id'], started2['id'])
        saved_endpoint = {'profile_id': saved['id'], 'host': '10.0.0.1', 'port': 3306, 'user': 'u'}
        self.assertEqual(self.call('/api/lifecycle/jobs', {'connection': saved_endpoint})['jobs'], [])
        for route in ('status', 'cancel'):
            with self.assertRaisesRegex(ValueError, 'No such job'):
                self.call('/api/lifecycle/' + route, {'id': started2['id'], 'connection': saved_endpoint})

    def test_owner_match_and_started_on_are_reported_per_job(self):
        store = self.workspace.store
        owner = store.save('profile', {'name': 'primary', 'host': '127.0.0.1', 'port': 3306, 'user': 'u'})
        original = dict(self.connection, profile_id=owner['id'])
        edited = dict(original, host='192.0.2.9', port=3307)
        jobs = []
        for connection in (original, edited):
            store.save('profile', dict(connection, name='primary'), owner['id'])
            job = lc.LifecycleJob('dump', lambda unused: {'status': 'completed', 'verification': []}, connection)
            with mock.patch.object(lc, 'dump_job', return_value=job):
                started = self.call('/api/lifecycle/start', {'operation': 'dump', 'plan': fake_plan('dump'),
                                                             'connection': connection, 'confirmed': True})
            job.wait(5)
            self.assertEqual(started['started_on'], {'host': connection['host'], 'port': connection['port']})
            jobs.append(job)

        listed = self.call('/api/lifecycle/jobs', {'connection': edited})['jobs']
        self.assertEqual([job['id'] for job in listed], [job.id for job in jobs])
        self.assertEqual([job['owner_match'] for job in listed], ['saved_connection', 'endpoint'])
        self.assertEqual([job['started_on'] for job in listed],
                         [{'host': '127.0.0.1', 'port': 3306}, {'host': '192.0.2.9', 'port': 3307}])
        for job, expected in zip(jobs, listed):
            status = self.call('/api/lifecycle/status', {'id': job.id, 'connection': edited})
            self.assertEqual(status['owner_match'], expected['owner_match'])
            self.assertEqual(status['started_on'], expected['started_on'])
        # Both the endpoint and saved id match the newest job. Endpoint wins
        # so lost-reply recovery can distinguish it from the old endpoint's job.
        current = self.call('/api/lifecycle/status', {'id': jobs[1].id, 'connection': edited})
        self.assertEqual(current['owner_match'], 'endpoint')

    def test_unreadable_or_deleted_profile_keeps_only_endpoint_ownership(self):
        store = self.workspace.store
        owner = store.save('profile', {'name': 'primary', 'host': '127.0.0.1', 'port': 3306, 'user': 'u'})
        original = dict(self.connection, profile_id=owner['id'])
        edited = dict(original, host='192.0.2.9', port=3307)
        job = lc.LifecycleJob('dump', lambda unused: {'status': 'completed', 'verification': []}, original)
        with mock.patch.object(lc, 'dump_job', return_value=job):
            self.call('/api/lifecycle/start', {'operation': 'dump', 'plan': fake_plan('dump'),
                                                'connection': original, 'confirmed': True})
        job.wait(5)
        store.save('profile', dict(edited, name='primary'), owner['id'])
        for unavailable in ('invalid record', 'deleted'):
            if unavailable == 'deleted':
                store.delete('profile', owner['id'])
            # A malformed stored record may raise ValueError; a deleted one
            # returns None. Neither may authenticate the claimed profile id.
            with self.subTest(profile=unavailable), \
                    mock.patch.object(store, 'get', side_effect=ValueError('Invalid saved profile')
                                      if unavailable == 'invalid record' else None, wraps=store.get), \
                    mock.patch.object(job, 'cancel') as cancel, \
                    mock.patch.object(lc, '_connect', side_effect=AssertionError('must not connect')), \
                    mock.patch.object(store, 'connection_with_saved_password',
                                      side_effect=AssertionError('must not load passwords')):
                self.assertEqual(self.call('/api/lifecycle/jobs', {'connection': edited})['jobs'], [])
                for route in ('status', 'cancel'):
                    with self.assertRaisesRegex(ValueError, '^No such job\\.$'):
                        self.call('/api/lifecycle/' + route, {'id': job.id, 'connection': edited})
                cancel.assert_not_called()
                listed = self.call('/api/lifecycle/jobs', {'connection': original})['jobs']
                self.assertEqual([entry['id'] for entry in listed], [job.id])
                self.assertEqual(listed[0]['owner_match'], 'endpoint')
                status = self.call('/api/lifecycle/status', {'id': job.id, 'connection': original})
                self.assertEqual(status['owner_match'], 'endpoint')

    def clone_payload(self, ssl_mode=None):
        value = {'name': 'donor', 'host': '127.0.0.1', 'port': 3308, 'user': 'd',
                 'type': 'development', 'read_only': True}
        if ssl_mode:
            value['ssl_mode'] = ssl_mode
        profile = self.workspace.store.save('profile', value, password='donor-secret', remember=True)
        donor = dict(value, profile_id=profile['id'])
        donor.pop('name')
        payload = {'operation': 'clone', 'connection': dict(self.connection, ssl_mode='REQUIRED'),
                   'donor': donor, 'require_ssl': True}
        with mock.patch.object(lc, '_connect', return_value=ReplayConnection()), \
                mock.patch.object(lc, 'detect_tools', return_value={'tools': {
                    'mysql': {'available': True, 'path': '/fake/mysql', 'engine': 'mysql', 'version': '8.4.11'}}}):
            plan = self.call('/api/lifecycle/prepare', payload)
        return dict(payload, plan=plan, confirmed=True, typed_target=plan['target'])

    def test_clone_saved_donor_never_released_to_recipient_without_tls(self):
        payload = self.clone_payload('VERIFY_IDENTITY')
        for mode in (None, 'DISABLED', 'PREFERRED'):
            value = dict(payload, connection=dict(payload['connection'], ssl_mode=mode))
            with self.subTest(mode=mode), \
                    mock.patch.object(self.workspace.store, 'connection_with_saved_password') as secret:
                with self.assertRaisesRegex(lc.Refused, 'recipient'):
                    ui._lifecycle_donor(value, self.workspace, [])
                secret.assert_not_called()
        for mode in ('REQUIRED', 'VERIFY_CA', 'VERIFY_IDENTITY'):
            value = dict(payload, connection=dict(payload['connection'], ssl_mode=mode))
            options = ui._lifecycle_donor(value, self.workspace, [])
            self.assertEqual(options['password'], 'donor-secret')
            self.assertIs(options['_saved_password'], True)
        value = dict(payload, connection=dict(payload['connection'], ssl_mode='DISABLED'),
                     donor=dict(payload['donor'], password='explicit-password'))
        options = ui._lifecycle_donor(value, self.workspace, [])
        self.assertEqual(options['password'], 'explicit-password')
        self.assertNotIn('_saved_password', options)

    def test_clone_donor_policy_is_recorded_before_saved_secret_is_read(self):
        original = dbops.connection_safety
        seen = []
        def safety(profile=None, connection=None, store=None, target_profile=None):
            result = original(profile, connection, store=store, target_profile=target_profile)
            seen.append(result)
            return result
        saved = self.workspace.store.connection_with_saved_password
        def fill(connection):
            self.assertTrue(any(item['profile_id'] == connection['profile_id'] for item in seen))
            return saved(connection)
        with mock.patch.object(dbops, 'connection_safety', side_effect=safety), \
                mock.patch.object(self.workspace.store, 'connection_with_saved_password', side_effect=fill):
            payload = self.clone_payload()
            with mock.patch.object(lc, 'clone_job', return_value=finished_job('clone')) as make:
                result = self.call('/api/lifecycle/start', payload)
        self.workspace.lifecycle.get(result['id']).wait(5)
        donor = payload['plan']['expect']['donor']
        self.assertEqual((donor['endpoint'], donor['type'], donor['read_only']),
                         ('127.0.0.1:3308', 'development', True))
        self.assertEqual(payload['plan']['expect']['recipient']['endpoint'], '127.0.0.1:3306')
        self.assertEqual(make.call_args[0][0]['password'], 'donor-secret')

    def test_clone_changed_pair_or_policy_refused_before_secret_lookup(self):
        payload = self.clone_payload()
        changed = dict(payload, connection=dict(payload['connection'], port=3310))
        recipient_key = json.loads(payload['plan']['expect']['recipient']['connection_key'])
        recipient_key[2] = 3310
        recipient_key = json.dumps(recipient_key, separators=(',', ':'))
        forged_expect = dict(payload['plan']['expect'], recipient=dict(payload['plan']['expect']['recipient'],
                            endpoint='127.0.0.1:3310', connection_key=recipient_key))
        changed['plan'] = dict(payload['plan'], expect=forged_expect, connection_key=recipient_key)
        with mock.patch.object(self.workspace.store, 'connection_with_saved_password') as secret:
            with self.assertRaisesRegex(ValueError, 'Confirm both endpoints'):
                self.call('/api/lifecycle/start', changed)
            secret.assert_not_called()
        for key, fields in (('donor', {'host': 'other'}), ('donor', {'user': 'other'}),
                            ('connection', {'port': 3310}), ('donor', {'ssl_mode': 'REQUIRED'})):
            changed = dict(payload, **{key: dict(payload[key], **fields)})
            with self.subTest(key=key, fields=fields), \
                    mock.patch.object(self.workspace.store, 'connection_with_saved_password') as secret, \
                    mock.patch.object(lc, 'clone_job') as make:
                with self.assertRaisesRegex(ValueError, 'Confirm both endpoints'):
                    self.call('/api/lifecycle/start', changed)
                secret.assert_not_called()
                make.assert_not_called()
        profile = self.workspace.store.get('profile', payload['donor']['profile_id'])
        self.workspace.store.save('profile', dict(profile, type='production'), profile['id'])
        with mock.patch.object(self.workspace.store, 'connection_with_saved_password') as secret:
            with self.assertRaisesRegex(ValueError, 'Confirm both endpoints'):
                self.call('/api/lifecycle/start', payload)
            secret.assert_not_called()

    def test_clone_donor_tls_cannot_be_downgraded(self):
        payload = self.clone_payload('REQUIRED')
        for route in ('prepare', 'start'):
            changed = dict(payload, require_ssl=False)
            changed['plan'] = dict(payload['plan'], request=dict(payload['plan']['request'], require_ssl=False))
            with self.subTest(route=route), mock.patch.object(lc, '_connect', return_value=ReplayConnection()), \
                    mock.patch.object(self.workspace.store, 'connection_with_saved_password') as secret:
                with self.assertRaisesRegex(ValueError, 'donor requires TLS'):
                    self.call('/api/lifecycle/' + route, changed)
                secret.assert_not_called()

    def test_clone_errors_and_audits_redact_both_passwords(self):
        self.connection['ssl_mode'] = 'REQUIRED'
        recipient = self.workspace.store.save('profile', dict(self.connection, name='recipient'),
                                               password=PASSWORD, remember=True)
        self.connection = dict(self.connection, profile_id=recipient['id'])
        self.connection.pop('password')
        payload = self.clone_payload()
        message = PASSWORD + ' donor-secret'
        for route, function in (('prepare', 'prepare_clone'), ('start', 'clone_job')):
            with self.subTest(route=route), mock.patch.object(lc, '_connect', return_value=ReplayConnection()), \
                    mock.patch.object(lc, function, side_effect=RuntimeError(message)):
                with self.assertRaises(RuntimeError) as caught:
                    self.call('/api/lifecycle/' + route, payload)
                text = str(caught.exception) + json.dumps(self.workspace.store.audit_records())
                self.assertNotIn(PASSWORD, text)
                self.assertNotIn('donor-secret', text)
        # Refusals before any secret lookup still scrub both submitted passwords.
        payload['connection']['password'] = PASSWORD
        payload['donor']['password'] = 'donor-secret'
        payload['plan']['commands'] = ['invalid ' + message]
        payload['confirmed'] = False
        self.call('/api/lifecycle/start', payload)
        text = json.dumps(self.workspace.store.audit_records())
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn('donor-secret', text)

    def test_clone_start_http_failure_scrubs_saved_donor_in_audit(self):
        payload = self.clone_payload()
        self.workspace.origin, self.workspace.token = 'http://127.0.0.1:8765', 'test-token'
        self.workspace.cookie_name, self.workspace.session_secret = 'test-cookie', 'test-session'
        for function in ('clone_job', '_lifecycle_add'):
            for error in (ValueError, ConnectorError):
                with self.subTest(function=function, error=error):
                    body = json.dumps(self.reviewed(payload)).encode('utf-8')
                    request = (b'POST /api/lifecycle/start HTTP/1.0\r\nHost: 127.0.0.1:8765\r\n'
                               b'Origin: http://127.0.0.1:8765\r\nCookie: test-cookie=test-session\r\n'
                   b'Content-Type: application/json\r\nX-Myflames-Token: test-token\r\n'
                               b'Content-Length: ' + str(len(body)).encode('ascii') + b'\r\n\r\n' + body)
                    connection = mock.Mock()
                    connection.makefile.return_value = io.BytesIO(request)
                    chunks = []
                    connection.sendall.side_effect = chunks.append
                    module = lc if function == 'clone_job' else ui
                    with mock.patch.object(lc, 'clone_job', return_value=finished_job('clone')), \
                            mock.patch.object(module, function,
                                              side_effect=error('Rejected ' + PASSWORD + ' donor-secret')):
                        ui.WorkspaceHandler(connection, ('127.0.0.1', 1234), self.workspace)
                    response = b''.join(chunks).decode('utf-8')
                    self.assertTrue(response.startswith('HTTP/1.0 400'), response)
                    records = self.workspace.store.audit_records()
                    self.assertTrue(records)
                    for secret in (PASSWORD, 'donor-secret'):
                        self.assertNotIn(secret, response + json.dumps(records))
                    self.assertIn('[redacted]', response)

    def test_clone_progress_rows_redacted_in_status_and_jobs(self):
        secret = 'donor-progress-secret'
        progress = {'schema_version': 'clone-progress-1.0',
                    'status': [['Failed', '1', PASSWORD + ' ' + secret]],
                    'progress': [['FILE COPY', secret, '100', '10']]}
        job = lc.LifecycleJob('clone', lambda j: {'status': 'completed', 'clone_progress': progress},
                               self.connection, passwords=(secret,))
        job.detail = progress
        ui._lifecycle_add(self.workspace, job, 'target', self.connection)
        job.wait(5)
        for route in ('status', 'jobs'):
            result = self.call('/api/lifecycle/' + route, {'id': job.id, 'connection': self.connection})
            text = json.dumps(result)
            self.assertNotIn(PASSWORD, text)
            self.assertNotIn(secret, text)
            self.assertIn('[redacted]', text)

    NOT_FULL = ('dumps', './dumps', '.\\dumps', '../dumps', 'C:dumps', '\\dumps', 'sub/dumps', '~other/dumps')

    def test_prepare_refuses_a_folder_that_is_not_a_full_path_before_anything_else_happens(self):
        """The packaged Windows app runs from its own resources folder: "dumps", "C:dumps" and "\\dumps"
        must never resolve there. Refused before the connection, the saved password, any plan or any file."""
        for operation in ('dump', 'restore'):
            for key in ('directory', 'staging_directory'):
                if operation == 'dump' and key == 'staging_directory':
                    continue
                for value in self.NOT_FULL + ((5, ['x']) if key == 'directory' else ()):
                    with self.subTest(operation=operation, key=key, value=value), \
                            mock.patch.object(lc, '_connect', side_effect=AssertionError('connected')), \
                            mock.patch.object(lc, '_absolute', side_effect=AssertionError('touched a path')), \
                            mock.patch.object(lc, 'prepare_dump', side_effect=AssertionError('planned')), \
                            mock.patch.object(lc, 'prepare_restore', side_effect=AssertionError('planned')), \
                            mock.patch.object(self.workspace.store, 'connection_with_saved_password',
                                              side_effect=AssertionError('read the saved password')):
                        payload = {'operation': operation, 'connection': self.connection, 'directory': 'unused'}
                        payload[key] = value
                        if key == 'staging_directory':
                            payload['directory'] = os.path.join(os.path.realpath(self.tmp.name), 'backup')
                        with self.assertRaises(ValueError) as caught:
                            self.call('/api/lifecycle/prepare', payload)
                        self.assertEqual(str(caught.exception), 'Choose a full folder path, for example with Browse.')
        # A dump without a folder gets the same answer (it used to resolve to the working folder).
        with mock.patch.object(lc, '_connect', side_effect=AssertionError('connected')):
            for value in ('', None):
                with self.subTest(empty=value), self.assertRaises(ValueError) as caught:
                    self.call('/api/lifecycle/prepare', {'operation': 'dump', 'connection': self.connection,
                                                         'directory': value})
                self.assertEqual(str(caught.exception), lc.FULL_PATH_MESSAGE)

    def test_prepare_passes_a_full_path_on_and_a_restore_without_a_folder_keeps_its_own_message(self):
        full = os.path.join(os.path.realpath(self.tmp.name), 'dumps')
        for operation, name in (('dump', 'prepare_dump'), ('restore', 'prepare_restore')):
            with self.subTest(operation=operation), mock.patch.object(lc, '_connect', return_value=ReplayConnection()), \
                    mock.patch.object(lc, name, return_value=fake_plan(operation)) as prepare:
                self.call('/api/lifecycle/prepare', {'operation': operation, 'connection': self.connection,
                                                     'directory': full})
            self.assertEqual(prepare.call_args[0][2], full)
        with mock.patch.object(lc, '_connect', return_value=ReplayConnection()):
            with self.assertRaisesRegex(lc.Refused, 'Choose a dump folder containing myflames-manifest.json'):
                self.call('/api/lifecycle/prepare', {'operation': 'restore', 'connection': self.connection})

    def test_a_tilde_is_the_real_home_never_the_backends_isolated_one(self):
        """The desktop backend runs with an isolated HOME (a private folder inside the app's data):
        "~/dumps" is the person's own folder (MYFLAMES_SSH_HOME, also the default dump folder's parent)."""
        real = os.path.join(os.path.realpath(self.tmp.name), 'real-home')
        isolated = os.path.join(os.path.realpath(self.tmp.name), 'isolated-home')
        with mock.patch.dict(os.environ, {'MYFLAMES_SSH_HOME': real, 'HOME': isolated, 'USERPROFILE': isolated}), \
                mock.patch.object(lc, '_connect', return_value=ReplayConnection()), \
                mock.patch.object(lc, 'prepare_dump', return_value=fake_plan('dump')) as prepare:
            for typed, expected in (('~/dumps', os.path.join(real, 'dumps')), ('~', real)):
                self.call('/api/lifecycle/prepare', {'operation': 'dump', 'connection': self.connection,
                                                     'directory': typed})
                self.assertEqual(prepare.call_args[0][2], expected)
        # dump-info reads the same folder.
        with mock.patch.dict(os.environ, {'MYFLAMES_SSH_HOME': real, 'HOME': isolated}), \
                mock.patch.object(lc, 'dump_info', return_value={}) as info:
            self.call('/api/lifecycle/dump-info', {'directory': '~/dumps'})
        info.assert_called_once_with(os.path.join(real, 'dumps'))

    def test_a_tilde_without_an_absolute_real_home_is_refused_never_the_isolated_one(self):
        """Without an absolute MYFLAMES_SSH_HOME, ssh_home would fall back to HOME, the backend's
        isolated home: "~" and "~/dumps" are refused before anything else happens."""
        isolated = os.path.join(os.path.realpath(self.tmp.name), 'isolated-home')
        for real in (None, '', 'relative-home'):
            env = {'HOME': isolated, 'USERPROFILE': isolated}
            if real is not None:
                env['MYFLAMES_SSH_HOME'] = real
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(lc, '_connect', side_effect=AssertionError('connected')), \
                    mock.patch.object(lc, 'prepare_dump', side_effect=AssertionError('planned')), \
                    mock.patch.object(lc, 'dump_info', side_effect=AssertionError('read')):
                if real is None:
                    os.environ.pop('MYFLAMES_SSH_HOME', None)
                for typed in ('~', '~/dumps'):
                    for path, payload in (('/api/lifecycle/prepare', {'operation': 'dump',
                                                                      'connection': self.connection,
                                                                      'directory': typed}),
                                          ('/api/lifecycle/dump-info', {'directory': typed})):
                        with self.subTest(real=real, typed=typed, path=path), \
                                self.assertRaises(ValueError) as caught:
                            self.call(path, payload)
                        self.assertEqual(str(caught.exception), lc.FULL_PATH_MESSAGE)

    def test_dump_info_refuses_a_folder_that_is_not_a_full_path_without_reading_anything(self):
        for value in self.NOT_FULL:
            with self.subTest(value=value), mock.patch.object(lc, '_absolute', side_effect=AssertionError('touched')), \
                    mock.patch.object(lc, 'dump_info', side_effect=AssertionError('read')):
                with self.assertRaises(ValueError) as caught:
                    self.call('/api/lifecycle/dump-info', {'directory': value})
                self.assertEqual(str(caught.exception), lc.FULL_PATH_MESSAGE)
        # No folder yet (a restore picks one later): the reader's own message.
        for payload in ({}, {'directory': ''}):
            with self.subTest(payload=payload), self.assertRaisesRegex(lc.Refused, 'Choose a dump folder'):
                self.call('/api/lifecycle/dump-info', payload)

    def test_start_refuses_a_plan_whose_folders_are_not_full_paths(self):
        for key in ('directory', 'staging_directory'):
            for value in ('dumps', 'C:dumps', '\\dumps', '~/dumps'):
                plan = dict(fake_plan(), request={key: value})
                with self.subTest(key=key, value=value), \
                        mock.patch.object(lc, 'restore_job', side_effect=AssertionError('started')):
                    with self.assertRaises(ValueError) as caught:
                        self.call('/api/lifecycle/start', {'operation': 'restore', 'plan': plan,
                                                           'connection': self.connection, 'confirmed': True,
                                                           'typed_target': '127.0.0.1:3306'})
                    self.assertEqual(str(caught.exception), lc.FULL_PATH_MESSAGE)
        self.assertEqual(self.workspace.store.audit_records(), [])

    def test_the_library_keeps_resolving_a_relative_folder_against_the_working_folder(self):
        """Only the workspace entry points demand a full path: what lifecycle functions do with
        a relative one (a script or a test calling them) is unchanged."""
        self.assertEqual(lc._output_path('relative-dump'),
                         os.path.join(os.path.realpath(os.getcwd()), 'relative-dump'))

    def test_http_config_path_is_rejected_before_connecting(self):
        for route in ('upgrade-check', 'prepare'):
            for value in ('/etc/passwd', '/home/user/my.cnf', [], ''):
                with self.subTest(route=route, value=value), mock.patch.object(lc, '_connect') as connect:
                    with self.assertRaisesRegex(ValueError, 'config_path is not accepted over HTTP'):
                        self.call('/api/lifecycle/' + route, {'connection': self.connection, 'config_path': value})
                    connect.assert_not_called()

    def test_jobs_lists_this_connections_jobs_so_a_lost_start_reply_is_recovered(self):
        """A page whose Start reply was lost (or that reloaded) finds the job by
        its connection instead of starting it again; the policy flags do not
        change the owner, another endpoint sees nothing, expired jobs drop out."""
        self.assertIn('/api/lifecycle/jobs', ui._LIFECYCLE_PATHS)
        self.assertNotIn('/api/lifecycle/jobs', ui._CONNECTION_PATHS)
        self.assertNotIn('/api/lifecycle/jobs', ui._WRITE_PATHS)
        empty = self.call('/api/lifecycle/jobs', {'connection': self.connection})
        self.assertEqual(empty['jobs'], [])
        self.assertIs(empty['scope_denied'], False)
        with mock.patch.object(lc, 'restore_job', return_value=finished_job('restore')):
            started = self.call('/api/lifecycle/start', {'operation': 'restore', 'plan': fake_plan(),
                                                         'connection': self.connection, 'confirmed': True,
                                                         'typed_target': '127.0.0.1:3306'})
        self.workspace.lifecycle.get(started['id']).wait(5)
        listed = self.call('/api/lifecycle/jobs', {'connection': dict(self.connection, password='other')})
        self.assertEqual(listed['schema_version'], 'lifecycle-jobs-1.0')
        self.assertEqual([(j['id'], j['operation'], j['state']) for j in listed['jobs']],
                         [(started['id'], 'restore', 'done')])
        self.assertNotIn(PASSWORD, json.dumps(listed))
        development = dict(self.connection, type='development', read_only=True)
        self.assertEqual([j['id'] for j in self.call('/api/lifecycle/jobs', {'connection': development})['jobs']],
                         [started['id']])
        for other in (dict(self.connection, host='db2'), dict(self.connection, port=3307),
                      dict(self.connection, user='v'), dict(self.connection, profile_id='p1')):
            self.assertEqual(self.call('/api/lifecycle/jobs', {'connection': other})['jobs'], [])
        with self.assertRaises(ValueError):
            self.call('/api/lifecycle/jobs', {})
        # A job the registry let go of (an hour old, or past 20) drops out of the list.
        self.workspace.lifecycle.jobs.pop(started['id'])
        self.assertEqual(self.call('/api/lifecycle/jobs', {'connection': self.connection})['jobs'], [])
        self.assertNotIn(started['id'], self.workspace.lifecycle_owners)

    def test_jobs_forgets_an_owner_when_the_registry_refuses_the_job(self):
        with mock.patch.object(lc, 'restore_job', return_value=finished_job('restore')), \
                mock.patch.object(self.workspace.lifecycle, 'add',
                                  side_effect=ValueError('Two lifecycle operations are running.')):
            with self.assertRaises(ValueError):
                self.call('/api/lifecycle/start', {'operation': 'restore', 'plan': fake_plan(),
                                                   'connection': self.connection, 'confirmed': True,
                                                   'typed_target': '127.0.0.1:3306'})
        self.assertEqual(self.call('/api/lifecycle/jobs', {'connection': self.connection})['jobs'], [])
        self.assertEqual(getattr(self.workspace, 'lifecycle_owners', {}), {})

    def test_read_endpoints_fill_saved_passwords_for_both_connections(self):
        store = self.workspace.store
        recipient = store.save('profile', {'name': 'r', 'host': '127.0.0.1', 'port': 3307, 'user': 'u', 'ssl_mode': 'REQUIRED'},
                               password='recipient-pw', remember=True)
        donor = store.save('profile', {'name': 'd', 'host': '127.0.0.1', 'port': 3308, 'user': 'c'},
                           password='donor-pw', remember=True)
        seen = []
        def connect(factory, options):
            seen.append(options)
            return ReplayConnection()
        with mock.patch.object(lc, '_connect', side_effect=connect), \
                mock.patch.object(lc, 'prepare_clone', return_value=fake_plan('clone')) as prepare:
            plan = self.call('/api/lifecycle/prepare', {
                'operation': 'clone', 'donor_address': 'primary:3306', 'data_directory': '/copy',
                'connection': {'host': '127.0.0.1', 'port': 3307, 'user': 'u', 'profile_id': recipient['id'], 'ssl_mode': 'REQUIRED'},
                'donor': {'host': '127.0.0.1', 'port': 3308, 'user': 'c', 'profile_id': donor['id']}})
        self.assertEqual(plan['operation'], 'clone')
        self.assertEqual(sorted(o['password'] for o in seen), ['donor-pw', 'recipient-pw'])
        self.assertEqual(prepare.call_args[1], {'data_directory': '/copy', 'require_ssl': True,
                                                'donor_address': 'primary:3306'})
        tools = self.call('/api/lifecycle/tools', {})
        self.assertEqual(tools, {'tools': {}})

    def test_upgrade_check_endpoint_redacts_password_in_errors(self):
        class Denied(ReplayConnection):
            def run(self, sql, extra_flags=None, timeout=None):
                raise ConnectorError('ERROR 1045 (28000): Access denied (password %s)' % PASSWORD)
        with mock.patch.object(lc, '_connect', return_value=Denied()):
            with self.assertRaises(ConnectorError) as caught:
                self.call('/api/lifecycle/upgrade-check', {'connection': self.connection, 'target_version': '8.4.0'})
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_review_restore_endpoints_forward_staging_and_typed_acknowledgement(self):
        backup, chosen = (os.path.join(os.path.realpath(self.tmp.name), name) for name in ('backup', 'chosen'))
        with mock.patch.object(lc, '_connect', return_value=ReplayConnection()), \
                mock.patch.object(lc, 'prepare_restore', return_value=fake_plan()) as prepare:
            self.call('/api/lifecycle/prepare', {'operation': 'restore', 'connection': self.connection,
                                                'directory': backup, 'staging_directory': chosen})
        self.assertEqual(prepare.call_args[0][2], backup)
        self.assertEqual(prepare.call_args[1]['staging_directory'], chosen)
        required = 'REPLACE mysql SYSTEM TABLES ON 127.0.0.1:3306'
        with mock.patch.object(lc, 'restore_job', return_value=finished_job('restore')) as make:
            result = self.call('/api/lifecycle/start', {'operation': 'restore', 'plan': fake_plan(),
                               'connection': self.connection, 'confirmed': True, 'typed_target': '127.0.0.1:3306',
                               'typed_acknowledgement': required})
        self.assertEqual(make.call_args[1]['typed_acknowledgement'], required)
        self.workspace.lifecycle.get(result['id']).wait(5)


if __name__ == '__main__':
    unittest.main()
