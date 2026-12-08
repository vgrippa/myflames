"""Remote management action routes through the real HTTP handler (RM-API).

/api/remote/action/plan, run, cancel and acknowledge run through
WorkspaceHandler.do_POST, the real dispatch, remote_actions, the real
WorkspaceStore, review tokens and audit. Only the SSH, SFTP and SQL transports
are replayed (the harness of test_remote_service_actions). The Phase 3 module
(remote_cluster_actions) belongs to another lane: it is replaced by a recording
double here. Responses are validated against docs/schemas/remote-action-1.0.json.
"""
import datetime
import io
import json
import threading
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from myflames import cluster_recovery, dbops, remote_actions, secret_store, ui
from myflames.workspace_store import remote_unit
from test_chart_data import validate
from test_remote_service_actions import RemoteActionsHarness, _fake_ssh_pubkey_line, _show_block

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((ROOT / 'docs' / 'schemas' / 'remote-action-1.0.json').read_text(encoding='utf-8'))
BASE = '/api/remote/action/'
LEAKS = ('ssh-secret-value-99', 'db-secret-value-42')
CLUSTER_ACTIONS = ('galera_bootstrap', 'galera_rejoin', 'galera_rolling_restart', 'ic_restart_member')


class RouteHarness(RemoteActionsHarness):
    """The Phase 2 transport harness plus a POST helper that runs do_POST."""

    def post(self, path, payload=None, headers=None, raw=None, schema=True):
        body = raw if raw is not None else json.dumps(payload).encode('utf-8')
        values = {'Host': '127.0.0.1:12345', 'Origin': self.workspace.origin,
                  'Cookie': '%s=%s' % (self.workspace.cookie_name, self.workspace.session_secret),
                  'X-Myflames-Token': self.workspace.token, 'Content-Type': 'application/json',
                  'Content-Length': str(len(body))}
        values.update(headers or {})
        handler = object.__new__(ui.WorkspaceHandler)
        handler.server = self.workspace
        handler.connection = mock.Mock()
        handler.path, handler.command = path, 'POST'
        handler.request_version = 'HTTP/1.1'
        handler.requestline = 'POST %s HTTP/1.1' % path
        handler.headers = Message()
        for key, value in values.items():
            if value is not None:
                handler.headers[key] = value
        handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()
        handler.do_POST()
        head, content = handler.wfile.getvalue().split(b'\r\n\r\n', 1)
        status = int(head.decode('ascii').split('\r\n', 1)[0].split()[1])
        text = content.decode('utf-8')
        for leak in LEAKS:
            self.assertNotIn(leak, text, 'a secret reached the response of %s' % path)
        parsed = json.loads(text)
        if schema and path in (BASE + 'plan', BASE + 'run') and (
                status == 200 or (status in (400, 500) and ('code' in parsed or 'audit_id' in parsed))):
            validate(parsed, SCHEMA)
        return status, parsed

    def plan(self, action='service_restart', **kwargs):
        status, planned = self.post(BASE + 'plan', self._plan_payload(action, **kwargs))
        self.assertEqual(status, 200, planned)
        return planned

    def run_payload(self, planned, typed='db1-prod', **kwargs):
        return self._run_payload(planned, typed=typed, **kwargs)

    def no_host_io(self):
        """Nothing may reach the secret store, SQL or SSH."""
        self.assertEqual(self.sql_opens, [])
        self.assertEqual(self.ro_cmds, [])
        self.assertEqual(self.write_cmds, [])

    def audits(self):
        return self.store.audit_records()


class RouteTableTests(unittest.TestCase):
    def test_route_classification(self):
        paths = tuple(BASE + name for name in ('plan', 'run', 'cancel', 'acknowledge'))
        self.assertEqual(ui._REMOTE_ACTION_PATHS, paths)
        # Only run changes server state: policy, token and audit apply to it.
        self.assertIn(BASE + 'run', ui._WRITE_PATHS)
        for name in ('plan', 'cancel', 'acknowledge'):
            self.assertNotIn(BASE + name, ui._WRITE_PATHS)
        # plan reads the host and may be abandoned by the caller; nothing else may be.
        self.assertIn(BASE + 'plan', ui._CANCELLABLE_READ_PATHS)
        for name in ('run', 'cancel', 'acknowledge'):
            self.assertNotIn(BASE + name, ui._CANCELLABLE_READ_PATHS)
        # Cancelling a host command cannot prove that it did not run.
        self.assertIn(BASE + 'cancel', ui._SQL_OUTCOME_PATHS)
        self.assertNotIn(BASE + 'acknowledge', ui._SQL_OUTCOME_PATHS)
        # The routes fill credentials themselves: no active-login pre-check.
        for path in paths:
            self.assertNotIn(path, ui._CONNECTION_PATHS)

    def test_the_schema_file_is_strict_and_names_every_action(self):
        self.assertEqual(set(SCHEMA['$defs']['action']['enum']),
                         set(remote_actions.ACTIONS) | set(ui._REMOTE_CLUSTER_ACTIONS))
        for name in ('plan', 'result', 'step', 'plan_command', 'refusal', 'unknown_outcome', 'cancel', 'acknowledge'):
            self.assertIs(SCHEMA['$defs'][name]['additionalProperties'], False, name)


class RouteBoundaryTests(RouteHarness):
    def test_auth_origin_content_type_and_size_are_refused_before_any_handler(self):
        payload = self._plan_payload()
        with mock.patch.object(ui, '_remote_action_response', side_effect=AssertionError('dispatched')), \
                mock.patch.object(secret_store, 'get_secret', side_effect=AssertionError('secret read')):
            for path in (BASE + 'plan', BASE + 'run', BASE + 'cancel', BASE + 'acknowledge'):
                with self.subTest(path=path):
                    for headers in ({'X-Myflames-Token': None}, {'X-Myflames-Token': 'wrong'},
                                    {'X-Myflames-Token': ''}, {'Cookie': None},
                                    {'Cookie': 'session=wrong-secret'}):
                        status, body = self.post(path, payload, headers=headers)
                        self.assertEqual(status, 403, headers)
                        self.assertIn('error', body)
                    for headers in ({'Origin': None}, {'Origin': 'null'},
                                    {'Origin': self.workspace.origin + '9'},
                                    {'Origin': 'https://example.com'}, {'Host': 'evil.example'}):
                        self.assertEqual(self.post(path, payload, headers=headers)[0], 403, headers)
                    status, body = self.post(path, payload, headers={'Content-Type': 'text/plain'})
                    self.assertEqual(status, 415)
                    # Over the 12 MiB limit: refused from the header, the body is never parsed.
                    status, body = self.post(path, headers={'Content-Length': str(ui.MAX_BODY + 1)}, raw=b'{}')
                    self.assertEqual(status, 413)
                    self.assertEqual(self.post(path, headers={'Content-Length': '0'}, raw=b'')[0], 413)
                    self.assertEqual(self.post(path, headers={'Transfer-Encoding': 'chunked'}, raw=b'{}')[0], 413)
                    # Malformed JSON and non-object JSON never reach the handler.
                    status, body = self.post(path, raw=b'{not json')
                    self.assertEqual(status, 400)
                    for scalar in (b'[]', b'"x"', b'7', b'null'):
                        self.assertEqual(self.post(path, raw=scalar)[0], 400, scalar)
        self.no_host_io()
        self.assertEqual(self.audits(), [])

    def test_unregistered_action_paths_are_not_found(self):
        for path in (BASE + 'bogus', BASE, BASE + 'run/', '/api/remote/action', BASE + 'PLAN'):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, {})[0], 404)

    def test_unknown_actions_are_refused_before_module_store_or_secret_access(self):
        cluster = mock.Mock(side_effect=AssertionError('cluster module imported'))
        with mock.patch.object(ui, '_remote_action_cluster_module', cluster), \
                mock.patch.object(secret_store, 'get_secret', side_effect=AssertionError('secret read')):
            for operation in ('plan', 'run'):
                for action in ('service_reload', 'galera_new_cluster', 'galera_bootstrap ', 'SERVICE_RESTART',
                               '../service_restart', '', None, 7, ['service_restart'], {'a': 1}):
                    with self.subTest(operation=operation, action=action):
                        payload = (self._plan_payload(action) if operation == 'plan'
                                   else dict(self._run_payload({'profile_id': 'p1', 'action': action,
                                                               'review_token': 'tok', 'progress_id': 'a' * 32},
                                                              typed=None)))
                        status, body = self.post(BASE + operation, payload)
                        self.assertEqual(status, 400, body)
                        self.assertEqual(body['code'], 'invalid_action')
                        self.assertEqual(set(body), {'error', 'code', 'fix', 'sudoers_line'})
        cluster.assert_not_called()
        self.no_host_io()

    def test_t1_tampered_fields_are_refused_at_the_route_for_every_operation(self):
        conn = self._conn_dict()
        valid = {
            'plan': self._plan_payload(),
            'run': {'connection': conn, 'profile_id': 'p1', 'action': 'service_restart', 'options': {},
                    'review_token': 'tok', 'typed': 'db1-prod', 'progress_id': 'a' * 32},
            'cancel': {'connection': conn, 'profile_id': 'p1', 'progress_id': 'a' * 32},
            'acknowledge': {'connection': conn, 'profile_id': 'p1'},
        }
        with mock.patch.object(secret_store, 'get_secret', side_effect=AssertionError('secret read')), \
                mock.patch.object(ui, '_remote_action_cluster_module', side_effect=AssertionError('imported')):
            for operation, payload in valid.items():
                for extra in ('argv', 'command', 'unit', 'sudo', 'module', 'host', 'unexpected'):
                    with self.subTest(operation=operation, extra=extra):
                        status, body = self.post(BASE + operation, dict(payload, **{extra: ['id']}))
                        self.assertEqual(status, 400, body)
                        self.assertEqual(body['code'], 'invalid_request')
                for missing in payload:
                    with self.subTest(operation=operation, missing=missing):
                        short = {k: v for k, v in payload.items() if k != missing}
                        status, body = self.post(BASE + operation, short)
                        self.assertEqual(status, 400, body)
                        self.assertEqual(body['code'], 'invalid_request')
            # options accept an empty object for service actions only: tampering is refused.
            for options in ({'argv': ['id']}, {'unit': 'x.service'}, {'command': 'id'}, [], 'x', None):
                with self.subTest(options=options):
                    status, body = self.post(BASE + 'plan', self._plan_payload(options=options))
                    self.assertEqual(status, 400, body)
        self.no_host_io()
        self.assertEqual(self.audits(), [])

    def test_t2_injected_unit_never_reaches_the_host(self):
        # The unit is the saved link's, validated at save; a request cannot name one.
        for unit in ('foo;id.service', '-x.service', '=foo.service', 'a\\x2db.service', 'u' * 201 + '.service',
                     'restart -- unit'):
            with self.subTest(unit=unit):
                with self.assertRaises(ValueError):
                    remote_unit(unit)
                status, body = self.post(BASE + 'plan', dict(self._plan_payload(), unit=unit))
                self.assertEqual((status, body['code']), (400, 'invalid_request'))
        self.no_host_io()


class RoutePlanRunTests(RouteHarness):
    def test_plan_run_cancel_and_acknowledge_answer_the_documented_shapes(self):
        planned = self.plan()
        self.assertEqual(planned['commands'][0]['argv'], ['sudo', '-n', '--', 'systemctl', 'restart', 'mysql.service'])
        self.assertEqual(planned['typed_guard'], 'db1-prod')
        status, result = self.post(BASE + 'run', self.run_payload(planned))
        self.assertEqual(status, 200, result)
        self.assertEqual((result['status'], result['outcome']), ('done', 'ok'))
        self.assertEqual(result['progress_id'], planned['progress_id'])
        self.assertEqual(len(self.write_cmds), 1)
        # Nothing is running now, and nothing is pending to acknowledge.
        status, cancelled = self.post(BASE + 'cancel', {
            'connection': self._conn_dict(), 'profile_id': 'p1', 'progress_id': planned['progress_id']})
        self.assertEqual((status, cancelled), (200, {'cancelled': False}))
        validate(cancelled, SCHEMA['$defs']['cancel'])
        status, body = self.post(BASE + 'acknowledge', {'connection': self._conn_dict(), 'profile_id': 'p1'})
        self.assertEqual((status, body['code']), (400, 'no_pending'))
        validate(body, SCHEMA)

    def test_token_replay_is_refused_audited_and_sends_nothing(self):
        planned = self.plan()
        self.assertEqual(self.post(BASE + 'run', self.run_payload(planned))[1]['status'], 'done')
        self.assertEqual(len(self.write_cmds), 1)
        status, replay = self.post(BASE + 'run', self.run_payload(planned))
        self.assertEqual(status, 200, replay)
        self.assertEqual((replay['status'], replay['outcome']), ('refused', 'review'))
        self.assertEqual(replay['steps'][0]['outcome'], 'not_sent')
        self.assertEqual(len(self.write_cmds), 1)
        self.assertEqual([a['status'] for a in self.audits()][:2], ['refused', 'ok'])

    def test_a_token_binds_the_action_the_unit_and_the_profile(self):
        planned = self.plan('service_restart')
        # The same token cannot run another verb, another progress id or another profile.
        stop = dict(self.run_payload(planned), action='service_stop')
        status, result = self.post(BASE + 'run', stop)
        self.assertEqual((status, result['status']), (200, 'refused'))
        status, result = self.post(BASE + 'run', dict(self.run_payload(planned), profile_id='other'))
        self.assertEqual((status, result['status']), (200, 'refused'))
        self.assertEqual(self.write_cmds, [])
        # The original, untampered request still runs once.
        self.assertEqual(self.post(BASE + 'run', self.run_payload(planned))[1]['status'], 'done')
        self.assertEqual(len(self.write_cmds), 1)

    def test_t3_typed_guard_read_only_flip_and_edited_endpoint_are_audited_refusals(self):
        planned = self.plan()
        for typed in ('wrong-name', '', None, 'DB1-PROD', 'db1-prod '):
            with self.subTest(typed=typed):
                status, result = self.post(BASE + 'run', self.run_payload(planned, typed=typed))
                self.assertEqual((status, result['status'], result['outcome']), (200, 'refused', 'typed_guard'))
        self.assertEqual(self.write_cmds, [])
        # A wrong guess did not burn the token: the right one still runs.
        self.assertEqual(self.post(BASE + 'run', self.run_payload(planned))[1]['status'], 'done')

        planned = self.plan()
        self.store.save('profile', {'name': 'db1-prod', 'host': 'db1.example', 'port': 3306, 'user': 'ops',
                                    'type': 'production', 'read_only': True},
                        'p1', password='db-secret-value-42', remember=True)
        status, result = self.post(BASE + 'run', self.run_payload(planned))
        self.assertEqual((status, result['status'], result['outcome']), (200, 'refused', 'read_only'))
        status, body = self.post(BASE + 'plan', self._plan_payload())
        self.assertEqual(status, 400, body)
        self.assertEqual(len(self.write_cmds), 1)

    def test_t4_proof_t5_sudo_and_t6_transport_refusals_are_http_400_without_a_token(self):
        def refused(action, code, *, sudoers=None):
            status, body = self.post(BASE + 'plan', self._plan_payload(action))
            self.assertEqual((status, body['code']), (400, code), body)
            self.assertNotIn('review_token', body)
            if sudoers:
                self.assertIn(sudoers, body['sudoers_line'])
            self.assertEqual(self.write_cmds, [])

        # T4: a running server whose proof is not "proved", and a stopped one without last_proved.
        self.default_sql = dict(self.default_sql, main_pid=[['999']])
        refused('service_restart', 'proof_failed')
        self.default_sql = dict(self.default_sql, main_pid=[['104']])
        self.show_text = _show_block(active='inactive', sub='dead', pid=0, started='')
        self.default_sql = dict(self.default_sql, down=True)
        refused('service_start', 'proof_missing')
        self.show_text = _show_block(pid=104, started='@1700000000')
        self.default_sql = dict(self.default_sql, down=False)
        # T5: restart-only sudoers refuses stop with the line to copy.
        self.sudo_verbs_ok = {'restart'}
        refused('service_stop', 'sudo_denied', sudoers='systemctl stop mysql.service')
        self.sudo_verbs_ok = {'restart', 'start', 'stop'}
        # T6: ssh -G reporting ProxyCommand, and known_hosts edited between plan and run.
        self.ssh_g_extra = {'proxycommand': 'nc %h %p'}
        refused('service_restart', 'transport_untrusted')
        self.ssh_g_extra = None
        planned = self.plan()
        alternate, _ = _fake_ssh_pubkey_line('db1.example', seed=b'attacker-key')
        self.kh_path.write_text(alternate, encoding='utf-8')
        status, result = self.post(BASE + 'run', self.run_payload(planned))
        self.assertEqual((status, result['status'], result['outcome']), (200, 'refused', 'review'))
        self.assertEqual(self.write_cmds, [])
        self.assertEqual(self.audits()[0]['status'], 'refused')

    def test_a_refused_plan_has_the_exact_400_shape_and_no_token(self):
        self.sudo_verbs_ok = {'restart'}
        status, body = self.post(BASE + 'plan', self._plan_payload('service_stop'))
        self.assertEqual(status, 400, body)
        self.assertEqual(set(body), {'error', 'code', 'fix', 'sudoers_line'})
        self.assertNotIn('review_token', body)
        self.assertTrue(body['sudoers_line'])
        self.assertEqual(self.write_cmds, [])

    def test_unknown_outcome_after_spawn_is_http_500_with_audit_and_progress(self):
        planned = self.plan()

        def boom(argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            on_spawn()
            raise RuntimeError('local crash leaking ssh-secret-value-99 and db-secret-value-42')

        self.write_handler = boom
        status, body = self.post(BASE + 'run', self.run_payload(planned))
        self.write_handler = None
        self.assertEqual(status, 500, body)
        self.assertEqual(set(body), {'error', 'status', 'outcome', 'audit_id', 'progress_id'})
        self.assertEqual((body['status'], body['outcome']), ('unknown', 'unknown'))
        self.assertEqual(body['progress_id'], planned['progress_id'])
        validate(body, SCHEMA)
        audit = next(row for row in self.audits() if row['id'] == body['audit_id'])
        self.assertEqual(audit['status'], 'unknown')
        self.assertNotIn('ssh-secret-value-99', json.dumps(audit))
        self.assertIn('It may have run', body['error'])
        self.assertIn('[redacted]', body['error'])

    def test_a_timeout_after_spawn_is_status_unknown_and_never_refused(self):
        planned = self.plan()

        def timeout(argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            on_spawn()
            return {'exit_code': None, 'output': 'x' * 10 + 'db-secret-value-42', 'truncated': False,
                    'outcome': 'unknown', 'reason': 'SSH timed out'}

        self.write_handler = timeout
        status, result = self.post(BASE + 'run', self.run_payload(planned))
        self.write_handler = None
        self.assertEqual((status, result['status'], result['outcome']), (200, 'unknown', 'unknown'))
        self.assertEqual(result['steps'][0]['outcome'], 'unknown')

    def test_t8_pending_claim_blocks_plan_and_run_until_acknowledged(self):
        planned = self.plan()

        def boom(argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            on_spawn()
            raise RuntimeError('crash after spawn')

        self.write_handler = boom
        self.assertEqual(self.post(BASE + 'run', self.run_payload(planned))[0], 500)
        self.write_handler = None
        # The audit finished as unknown, so the claim is resolved; make an abandoned one.
        audit = dbops.AuditTrail(self.store, remote_actions.OPERATION, 'ui', connection=self._conn_dict())
        pending_id = audit.attempt(
            ['sudo -n -- systemctl restart mysql.service'],
            target={'action': 'service_restart', 'profile_id': 'p1', 'unit': 'mysql.service',
                    'ssh_id': self.ssh['id'],
                    'spawned_at': datetime.datetime.now(datetime.timezone.utc).isoformat()})
        status, body = self.post(BASE + 'plan', self._plan_payload())
        self.assertEqual((status, body['code']), (400, 'pending_audit'))
        status, body = self.post(BASE + 'acknowledge', {'connection': self._conn_dict(), 'profile_id': 'p1'})
        self.assertEqual((status, body['code']), (400, 'too_soon'))
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=2000)).isoformat()
        connection = self.store._transaction()
        try:
            row = connection.execute('SELECT target FROM audit WHERE id = ?', (pending_id,)).fetchone()
            target = dict(json.loads(row[0]), spawned_at=old)
            connection.execute('UPDATE audit SET attempted_at = ?, target = ? WHERE id = ?',
                               (old, json.dumps(target), pending_id))
            connection.execute('COMMIT')
        finally:
            connection.close()
        status, body = self.post(BASE + 'acknowledge', {'connection': self._conn_dict(), 'profile_id': 'p1'})
        self.assertEqual((status, body), (200, {'acknowledged': True, 'audit_id': pending_id}))
        validate(body, SCHEMA['$defs']['acknowledge'])
        self.assertEqual(next(r for r in self.audits() if r['id'] == pending_id)['status'], 'unknown')
        # With the claim resolved, the node accepts a plan again.
        self.plan()

    def test_cancel_before_spawn_says_nothing_was_run(self):
        planned = self.plan()
        started, proceed = threading.Event(), threading.Event()
        original = remote_actions._claim_attempt

        def pause_before_spawn(*args, **kwargs):
            result = original(*args, **kwargs)
            started.set()
            proceed.wait(3.0)
            return result

        holder = {}

        def worker():
            with mock.patch.object(remote_actions, '_claim_attempt', side_effect=pause_before_spawn):
                holder['answer'] = self.post(BASE + 'run', self.run_payload(planned))

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        self.assertTrue(started.wait(3.0), holder)
        cancel = {'connection': self._conn_dict(), 'profile_id': 'p1', 'progress_id': planned['progress_id']}
        # Another request id cannot cancel this run.
        status, body = self.post(BASE + 'cancel', dict(cancel, progress_id='b' * 32))
        self.assertEqual((status, body['code']), (400, 'not_owner'))
        # Another endpoint cannot cancel it either.
        other = dict(cancel, connection=dict(self._conn_dict(), host='elsewhere.example'))
        status, body = self.post(BASE + 'cancel', other)
        self.assertEqual((status, body['code']), (400, 'not_owner'))
        self.assertTrue(thread.is_alive())
        self.assertEqual(self.post(BASE + 'cancel', cancel), (200, {'cancelled': True}))
        proceed.set()
        thread.join(5.0)
        status, result = holder['answer']
        self.assertEqual((status, result['status'], result['outcome']), (200, 'refused', 'cancelled'))
        self.assertEqual(result['steps'][0]['outcome'], 'not_sent')
        self.assertEqual(self.write_cmds, [])
        self.assertEqual(self.audits()[0]['status'], 'refused')

    def test_acknowledge_is_refused_while_a_run_is_in_flight(self):
        planned = self.plan()
        again = self.plan()  # Planned before the claim: a pending claim also refuses a new plan.
        started, proceed = threading.Event(), threading.Event()
        original = remote_actions._claim_attempt

        def pause(*args, **kwargs):
            result = original(*args, **kwargs)
            started.set()
            proceed.wait(3.0)
            return result

        holder = {}

        def worker():
            with mock.patch.object(remote_actions, '_claim_attempt', side_effect=pause):
                holder['answer'] = self.post(BASE + 'run', self.run_payload(planned))

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        self.assertTrue(started.wait(3.0))
        # A second run on the same node is busy, not queued; the first keeps its claim.
        status, busy = self.post(BASE + 'run', self.run_payload(again))
        self.assertEqual((status, busy['status'], busy['outcome']), (200, 'refused', 'busy'))
        status, body = self.post(BASE + 'acknowledge', {'connection': self._conn_dict(), 'profile_id': 'p1'})
        self.assertEqual((status, body['code']), (400, 'busy'))
        self.post(BASE + 'cancel', {'connection': self._conn_dict(), 'profile_id': 'p1',
                                    'progress_id': planned['progress_id']})
        proceed.set()
        thread.join(5.0)
        self.assertEqual(holder['answer'][1]['outcome'], 'cancelled')


class RouteClusterDispatchTests(RouteHarness):
    """Cluster action ids go to remote_cluster_actions; everything else never does."""

    def fake_module(self):
        module = SimpleNamespace(calls=[])

        def make(name):
            def call(payload, workspace):
                module.calls.append((name, payload, workspace))
                return {'echo': name}
            return call

        module.plan, module.run = make('plan'), make('run')
        return module

    def test_cluster_actions_dispatch_to_the_cluster_module_with_the_same_payload(self):
        module = self.fake_module()
        with mock.patch.object(ui, '_remote_action_cluster_module', return_value=module), \
                mock.patch.object(remote_actions, 'plan', side_effect=AssertionError('phase 2 plan')), \
                mock.patch.object(remote_actions, 'run', side_effect=AssertionError('phase 2 run')):
            for action in CLUSTER_ACTIONS:
                for operation in ('plan', 'run'):
                    with self.subTest(action=action, operation=operation):
                        payload = (self._plan_payload(action) if operation == 'plan' else
                                   self._run_payload({'profile_id': 'p1', 'action': action,
                                                      'review_token': 'tok', 'progress_id': 'a' * 32}))
                        status, body = self.post(BASE + operation, payload, schema=False)
                        self.assertEqual((status, body), (200, {'echo': operation}))
                        name, seen, workspace = module.calls[-1]
                        self.assertEqual((name, seen), (operation, payload))
                        self.assertIs(workspace, self.workspace)

    def test_phase_2_actions_never_import_the_cluster_module(self):
        with mock.patch.object(ui, '_remote_action_cluster_module', side_effect=AssertionError('imported')):
            for action in ('service_restart', 'service_stop'):
                self.assertEqual(self.plan(action)['action'], action)

    def test_cluster_module_refusal_and_unknown_outcome_use_the_route_error_shapes(self):
        module = self.fake_module()
        module.plan = mock.Mock(side_effect=remote_actions.RemoteActionRefusal(
            'Peers are not Synced.', code='galera_peer_state', fix='Wait for the peers.', sudoers_line=None))
        module.run = mock.Mock(side_effect=cluster_recovery.RunOutcomeUnknown(
            'The host command outcome is unknown.', audit_id='audit-1', progress_id='p' * 32))
        with mock.patch.object(ui, '_remote_action_cluster_module', return_value=module):
            status, body = self.post(BASE + 'plan', self._plan_payload('galera_rolling_restart'))
            self.assertEqual((status, body), (400, {
                'error': 'Peers are not Synced.', 'code': 'galera_peer_state',
                'fix': 'Wait for the peers.', 'sudoers_line': None}))
            payload = self._run_payload({'profile_id': 'p1', 'action': 'galera_rolling_restart',
                                         'review_token': 'tok', 'progress_id': 'p' * 32})
            status, body = self.post(BASE + 'run', payload)
            self.assertEqual(status, 500)
            self.assertEqual(body, {'error': 'The host command outcome is unknown.', 'status': 'unknown',
                                    'outcome': 'unknown', 'audit_id': 'audit-1', 'progress_id': 'p' * 32})
            validate(body, SCHEMA)

    def test_a_missing_cluster_module_is_a_refusal_never_a_guess(self):
        import myflames
        with mock.patch.dict('sys.modules', {'myflames.remote_cluster_actions': None}), \
                mock.patch.dict(myflames.__dict__):
            myflames.__dict__.pop('remote_cluster_actions', None)
            status, body = self.post(BASE + 'plan', self._plan_payload('galera_bootstrap'))
        self.assertEqual((status, body['code']), (400, 'unavailable'))
        self.no_host_io()

    def register_cluster_run(self, owner, progress_id='c' * 32, key=('t', 'rolling', 'p1')):
        event = threading.Event()
        with cluster_recovery._RUN_LOCK:
            cluster_recovery._RUNS[key] = {'owner': owner, 'profile_id': 'p1', 'progress_id': progress_id,
                                           'event': event, 'kind': remote_actions.CLUSTER_OPERATION}
        return event

    def test_cancel_reaches_a_cluster_run_by_progress_id_and_owner(self):
        owner = remote_actions._owner_key(self._conn_dict(), 'p1', None)
        event = self.register_cluster_run(owner)
        cancel = {'connection': self._conn_dict(), 'profile_id': 'p1', 'progress_id': 'c' * 32}
        # Wrong progress id: nothing to cancel. Wrong endpoint: not the owner.
        self.assertEqual(self.post(BASE + 'cancel', dict(cancel, progress_id='d' * 32)), (200, {'cancelled': False}))
        status, body = self.post(BASE + 'cancel', dict(cancel, connection=dict(self._conn_dict(), host='other.example')))
        self.assertEqual((status, body['code']), (400, 'not_owner'))
        self.assertFalse(event.is_set())
        self.assertEqual(self.post(BASE + 'cancel', cancel), (200, {'cancelled': True}))
        self.assertTrue(event.is_set())

    def test_cancel_never_stops_a_phase_2_run_through_the_cluster_fallback(self):
        # A Phase 2 entry has its own kind: only remote_actions.cancel may stop it.
        event = threading.Event()
        owner = remote_actions._owner_key(self._conn_dict(), 'p1', None)
        with cluster_recovery._RUN_LOCK:
            cluster_recovery._RUNS[('t', 'phase2', 'p1')] = {
                'owner': owner, 'profile_id': 'p1', 'progress_id': 'e' * 32, 'event': event,
                'kind': 'cluster_recovery'}
        status, body = self.post(BASE + 'cancel', {'connection': self._conn_dict(), 'profile_id': 'p1',
                                                   'progress_id': 'e' * 32})
        self.assertEqual((status, body), (200, {'cancelled': False}))
        self.assertFalse(event.is_set())


if __name__ == '__main__':
    unittest.main()
