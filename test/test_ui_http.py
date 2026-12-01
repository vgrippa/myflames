"""Exercise the real HTTP POST handler using streams, never a listening socket."""
import contextlib
import copy
from email.message import Message
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import _cluster_fixtures as CF
from myflames import accounts_api, cluster, cluster_shell, dbops, editor_session, lifecycle, managed_shell, ui
# These handlers load lazily in ui.py and retain connector static helpers.
# Import before replacing the factory so no module caches a test mock when
# this suite runs before the server-view suites in the same interpreter.
from myflames import locks, replication, variables  # noqa: F401
from myflames.connector import ConnectorError
from myflames.workspace_store import SessionTooLarge, WorkspaceStore
from test_accounts import FakeConn, actor
from test_locks import KillScenario, bound_kill_expect
from test_replication import status as replication_status


# Minimal reviewed requests: validation and policy are real, only I/O is guarded.
WRITES = {
    '/api/live/kill': {'connection_id': 41},
    '/api/live/replication/skip': {'channel': ''},
    '/api/live/variable/apply': {
        'name': 'max_connections', 'mode': 'global', 'value': '300',
        'expect': {'name': 'max_connections', 'mode': 'global',
                   'statement': 'SET GLOBAL max_connections = 300',
                   'persisted_state': {}, 'source_metadata': {}, 'server_identity': {},
                   'engine': 'mysql', 'server_version': '8.4.6'}},
    '/api/accounts/apply': {},  # Filled by /api/accounts/plan before apply dispatch.
    '/api/lifecycle/start': {
        'operation': 'dump', 'plan': {'operation': 'dump', 'commands': ['mysqldump shop']}},
    '/api/editor/run': {'tab_id': 'http-write', 'sql': 'DELETE FROM t'},
}


class TestWriteHTTP(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = mock.patch.dict(os.environ, {'HOME': temp.name, 'USERPROFILE': temp.name,
                                          'MYFLAMES_SECRET_BACKEND': 'vault'})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('MYFLAMES_VAULT_PASSPHRASE', None)
        self.server = SimpleNamespace(origin='http://127.0.0.1:8765', token='test-session-token',
                                      cookie_name='myflames_test', session_secret='test-cookie-secret',
                                      store=WorkspaceStore(),
                                      editor=editor_session.EditorSessions(reap_every=0))
        self.addCleanup(self.server.editor.close)
        accounts_api._PLANS.clear()
        self.addCleanup(accounts_api._PLANS.clear)
        self.connection = {'host': 'db.internal', 'port': 3306, 'user': 'admin',
                           'password': 'http-connection-secret'}
        self.kill_expect = bound_kill_expect(KillScenario().conn, connection=self.connection)
        report, _ = replication_status('mysql-8.4-gtid-error')
        self.skip_plan = replication.plan_skip(report, '')
        # Even a regression past the connection guards cannot open a socket.
        for name in ('socket.socket', 'socket.create_connection'):
            guard = mock.patch(name, side_effect=AssertionError('HTTP tests must not open sockets'))
            guard.start()
            self.addCleanup(guard.stop)

    def payload(self, path):
        payload = copy.deepcopy(WRITES[path])
        payload['connection'] = dict(self.connection)
        if path == '/api/live/kill':
            payload['expect'] = copy.deepcopy(self.kill_expect)
        elif path == '/api/live/replication/skip':
            # Full reviewed identities are validated before the policy gate.
            payload['expect'] = copy.deepcopy(self.skip_plan['identity'])
            payload['statements'] = list(self.skip_plan['statements'])
        elif path == '/api/live/variable/apply':
            payload['expect']['connection_identity'] = dbops.connection_identity(self.connection)
        return payload

    def test_disabled_cluster_catalog_actions_return_exact_400_without_a_token(self):
        shell = {'path': '/opt/mysqlsh/bin/mysqlsh', 'version': '8.4.6', 'version_tuple': [8, 4, 6]}
        cases = (
            ('galera-11.8-healthy', 'bootstrap_pc', 'local', shell, False),
            ('galera-11.8-healthy', 'desync_node', 'remote', shell, False),
            ('ic-8.4-healthy', 'switchover', 'primary', shell, False),
            ('ic-8.4-healthy', 'switch_to_multi_primary', 'overview', None, False),
            ('ic-8.4-healthy', 'switch_to_multi_primary', 'overview',
             dict(shell, version_tuple=[8, 0, 13]), False),
            ('ic-8.4-healthy', 'switch_to_multi_primary', 'overview', shell, True),
            ('ic-8.4-healthy', 'set_primary_cluster', 'overview', shell, False),
            ('ic-8.4-member-offline', 'stop_member', 'missing', shell, False),
            ('ic-8.4-read-replica-local', 'switchover', 'local', shell, False),
        )
        tokens = ui._review_tokens(self.server)
        for scenario, aid, who, installed, ssh in cases:
            with self.subTest(scenario=scenario, action=aid, shell=installed, ssh=ssh):
                conn = CF.conn(scenario)
                conn.ssh_host = 'bastion.example' if ssh else None
                with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                        mock.patch.object(cluster_shell, 'find_shell', return_value=installed):
                    status, report = self.post('/api/live/cluster', {'connection': self.connection})
                    self.assertEqual(status, 200, report)
                    target = None if who == 'overview' else next(x for x in report['members'] if
                        (x['local'] if who == 'local' else not x['local'] if who == 'remote' else
                         x['role'] == 'PRIMARY' if who == 'primary' else x['state'] == 'MISSING'))
                    actions = report['actions'] if target is None else target['actions']
                    action = next(a for a in actions if a['id'] == aid)
                    self.assertFalse(action['enabled'])
                    expected = action['why_not'] + ' ' + action['fix']
                    before = dict(tokens.entries)
                    with mock.patch.object(tokens, 'issue', wraps=tokens.issue) as issue:
                        status, response = self.post('/api/live/cluster/plan', {
                            'connection': self.connection, 'action': aid,
                            'member_key': target['key'] if target else None,
                            'enabled': True, 'why_not': None, 'fix': None})
                    self.assertEqual((status, response), (400, {'error': expected}))
                    self.assertNotIn('review_token', response)
                    issue.assert_not_called()
                    self.assertEqual(dict(tokens.entries), before)

    def test_cluster_plan_reads_current_state_instead_of_trusting_the_catalog(self):
        current = [CF.conn('galera-11.8-healthy')]
        tokens = ui._review_tokens(self.server)
        with mock.patch('myflames.connector.MySQLConnection', side_effect=lambda **kw: current[0]):
            status, report = self.post('/api/live/cluster', {'connection': self.connection})
            self.assertEqual(status, 200)
            target = next(x for x in report['members'] if x['local'])
            action = next(a for a in target['actions'] if a['id'] == 'desync_node')
            self.assertTrue(action['enabled'])
            current[0] = CF.conn('galera-11.8-donor')
            fresh = CF.report('galera-11.8-donor')
            fresh_target = next(x for x in fresh['members'] if x['local'])
            disabled = next(a for a in cluster.available_actions(fresh, fresh_target['key']) if a['id'] == 'desync_node')
            with mock.patch.object(tokens, 'issue', wraps=tokens.issue) as issue:
                status, response = self.post('/api/live/cluster/plan', {
                    'connection': self.connection, 'action': action['id'], 'member_key': target['key']})
            self.assertEqual((status, response), (400, {'error': disabled['why_not'] + ' ' + disabled['fix']}))
            issue.assert_not_called()

    def test_privilege_disabled_cluster_plan_returns_400_with_grant_and_no_token(self):
        from test_cluster_privileges import GrantsClient as BaseGrantsClient

        class GrantsClient(BaseGrantsClient):
            # Special methods must be on the fake itself; __getattr__ cannot
            # forward a context manager while retaining its grant overrides.
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.close()

        conn = GrantsClient()
        tokens = ui._review_tokens(self.server)
        before = dict(tokens.entries)
        expected = ('Needs GROUP_REPLICATION_ADMIN or SUPER. '
                    'Run the statement below as an administrator, then Refresh. '
                    'GRANT GROUP_REPLICATION_ADMIN ON *.* TO `monitor`@`%`;')
        with mock.patch('myflames.connector.MySQLConnection', return_value=conn), \
                mock.patch.object(conn, 'close', wraps=conn.close) as close, \
                mock.patch.object(tokens, 'issue', wraps=tokens.issue) as issue:
            status, response = self.post('/api/live/cluster/plan', {
                'connection': self.connection, 'action': 'switch_to_multi_primary',
                'enabled': True, 'missing_privileges': [], 'grant_sql': 'GRANT SUPER ON *.* TO attacker;'})
        self.assertEqual((status, response), (400, {'error': expected}))
        self.assertNotIn('review_token', response)
        issue.assert_not_called()
        self.assertEqual(dict(tokens.entries), before)
        self.assertEqual(conn.writes, [])
        close.assert_called_once_with()
        self.assertEqual(conn.reads.count(dbops._grants_read_sql(cluster.CLUSTER_TAG)), 1)

    def test_dump_info_http_reads_folder_and_refuses_unsafe_manifest(self):
        self.assertIn('/api/lifecycle/dump-info', ui._LIFECYCLE_PATHS)
        self.assertNotIn('/api/lifecycle/dump-info', ui._LIFECYCLE_READ_PATHS)
        self.assertNotIn('/api/lifecycle/dump-info', ui._CONNECTION_PATHS)
        folder = Path(os.environ['HOME']) / 'dump'
        folder.mkdir()
        sql = b'CREATE TABLE t(id INT);'
        (folder / 'dump.sql').write_bytes(sql)
        manifest = {'schema_version': 'lifecycle-manifest-1.0', 'complete': True,
                    'source': {'engine': 'mysql'}, 'tool': {'name': 'mysqldump', 'version': '8.4.13'},
                    'scope': {'schemas': ['app'], 'tables': ['t']},
                    'files': [{'path': 'dump.sql', 'size_bytes': len(sql),
                               'sha256': hashlib.sha256(sql).hexdigest()}]}
        metadata = folder / lifecycle.MANIFEST
        metadata.write_text(json.dumps(manifest))
        with mock.patch.object(lifecycle, '_connect', side_effect=AssertionError('must not connect')), \
                mock.patch.object(self.server.store, 'connection_with_saved_password',
                                  side_effect=AssertionError('folder facts must not read saved passwords')):
            status, result = self.post('/api/lifecycle/dump-info', {'directory': str(folder)})
            self.assertEqual(status, 200)
            self.assertEqual(result['schema_version'], 'lifecycle-dump-info-1.0')
            self.assertTrue(result['remap_allowed'])
            self.assertFalse(result['structure_only'], 'old manifests default to dumps with rows')
            manifest['files'][0]['path'] = '../outside.sql'
            metadata.write_text(json.dumps(manifest))
            status, result = self.post('/api/lifecycle/dump-info', {'directory': str(folder)})
            self.assertEqual(status, 400)
            self.assertIn('unsafe relative file path', result['error'])
            self.assertIn('Choose a completed dump folder', result['error'])

    def test_dump_info_http_rejects_extra_keys_before_password_lookup_or_folder_read(self):
        path = '/api/lifecycle/dump-info'
        for key, value in (('connection', {'profile_id': 'saved'}), ('unexpected', True), ('password', 'secret')):
            with self.subTest(key=key), \
                    mock.patch.object(self.server.store, 'connection_with_saved_password',
                                      side_effect=AssertionError('saved password was read')), \
                    mock.patch.object(lifecycle, 'dump_info') as read:
                status, result = self.post(path, {'directory': 'unused', key: value})
                self.assertEqual(status, 400)
                self.assertIsInstance(result['error'], str)
                read.assert_not_called()

    def test_dump_info_http_refusal_and_authentication_without_connection(self):
        path = '/api/lifecycle/dump-info'
        payload = {'directory': str(Path(os.environ['HOME']) / 'missing')}
        with mock.patch.object(lifecycle, '_connect', side_effect=AssertionError('must not connect')):
            status, result = self.post(path, payload)
            self.assertEqual(status, 400)
            self.assertIn('manifest', result['error'])
            self.assertIn('choose a completed dump folder', result['error'])
            with mock.patch.object(lifecycle, 'dump_info') as read:
                status, result = self.post(path, payload, headers={'X-Myflames-Token': 'wrong'})
                self.assertEqual(status, 403)
                read.assert_not_called()
            status, result = self.post(path, {})
            self.assertEqual(status, 400)
            self.assertIn('Choose a dump folder', result['error'])

    def test_index_suggestion_http_uses_server_digest_and_read_only_connection(self):
        from test_index_hint import fake
        conn = fake()
        payload = {'connection': dict(self.connection, read_only=True), 'digest': 'd' * 64, 'schema': 'shop',
                   'sql': 'DROP TABLE orders'}
        with mock.patch('myflames.connector.MySQLConnection', return_value=conn) as factory:
            status, result = self.post('/api/live/index-suggestion', payload)
        self.assertEqual(status, 200)
        self.assertEqual(result['status'], 'suggestion')
        self.assertIn('/api/live/index-suggestion', ui._SERVER_VIEW_PATHS)
        self.assertEqual(factory.call_args[1]['query_timeout'], 12)
        self.assertEqual(len(conn.sql('EXPLAIN FORMAT=JSON')), 1)
        self.assertFalse(any('DROP' in sql for sql, _ in conn.calls))

    def test_index_suggestion_http_auth_rejects_before_connection(self):
        with mock.patch('myflames.connector.MySQLConnection') as factory:
            status, result = self.post('/api/live/index-suggestion',
                {'connection': self.connection, 'digest': 'd' * 64, 'schema': 'shop'},
                headers={'X-Myflames-Token': 'wrong'})
        self.assertEqual(status, 403)
        factory.assert_not_called()

    def test_index_suggestion_http_rejects_nonselect_without_explain(self):
        from test_index_hint import fake, row
        conn = fake(row(digest_text='DELETE FROM orders', sample_text='DELETE FROM orders'))
        with mock.patch('myflames.connector.MySQLConnection', return_value=conn):
            status, result = self.post('/api/live/index-suggestion',
                {'connection': self.connection, 'digest': 'd' * 64, 'schema': 'shop'})
        self.assertEqual(status, 200)
        self.assertEqual(result['status'], 'not_explainable')
        self.assertEqual(conn.sql('EXPLAIN'), [])
        self.assertEqual(conn.sql('STATISTICS'), [])

    def test_socket_setup_preserves_headers_and_authenticated_json_body(self):
        plan = Path(__file__).with_name('mysql-explain-json-sample.json').read_text(encoding="utf-8")
        body = json.dumps({'plan': plan}).encode('utf-8')
        headers = ('POST /api/analyze HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n'
                   'Origin: %s\r\nCookie: myflames_test=test-cookie-secret\r\n'
                   'X-Myflames-Token: %s\r\nContent-Type: application/json\r\n'
                   'Content-Length: %d\r\n\r\n' % (self.server.origin, self.server.token, len(body)))
        for buffered in (False, True):
            with self.subTest(buffered=buffered):
                request, sent = mock.Mock(), []
                raw = io.BytesIO(headers.encode('ascii') + body)
                request.makefile.return_value = io.BufferedReader(raw) if buffered else raw
                request.sendall.side_effect = sent.append
                # Exercise setup, the stdlib HTTP parser, dispatch and finish,
                # using memory streams even when socket binding is forbidden.
                ui.WorkspaceHandler(request, ('127.0.0.1', 1234), self.server)
                head, content = b''.join(sent).split(b'\r\n\r\n', 1)
                self.assertIn(b' 200 ', head.split(b'\r\n', 1)[0])
                self.assertIn('analysis', json.loads(content))
                self.assertTrue(raw.closed)

    def reviewed_payload(self, path, connection=None):
        """Review accounts over HTTP before installing apply-time I/O guards."""
        payload = self.payload(path)
        if connection is not None:
            payload['connection'] = dict(connection)
        if path == '/api/accounts/apply':
            conn = FakeConn(name='app')
            with mock.patch.object(accounts_api, 'MySQLConnection', return_value=conn), \
                    mock.patch.object(accounts_api.privileges, 'read_privileges',
                                      side_effect=lambda conn: actor(conn.engine)):
                status, plan = self.post('/api/accounts/plan', {
                    'connection': payload['connection'], 'operation': 'lock', 'user': 'app', 'host': '%'})
            self.assertEqual(status, 200)
            self.assertRegex(plan['plan_id'], r'^[0-9a-f]{32}$')
            self.assertEqual(conn.stdin, [])
            payload.update(plan_id=plan['plan_id'], expect=plan['expect'])
        if path == '/api/live/kill':
            payload['review_token'] = ui._review_tokens(self.server).issue('kill',
                ui._review_identity(payload['connection'], self.server), ui._kill_review_details(payload))
        elif path == '/api/live/replication/skip':
            payload['review_token'] = ui._review_tokens(self.server).issue('replication_skip',
                ui._review_identity(payload['connection'], self.server),
                {k: payload.get(k) for k in ('channel', 'expect', 'statements')})
        elif path == '/api/live/variable/apply':
            identity = ui._review_identity(payload['connection'], self.server)
            payload['expect']['connection_identity'] = identity
            details = {'name': payload['name'], 'mode': payload['mode'],
                       'requested': None if payload['mode'] == 'reset_persist' else payload['value'],
                       'expect': dict(payload['expect'])}
            payload['expect']['review_token'] = ui._review_tokens(self.server).issue('variable', identity, details)
        elif path == '/api/lifecycle/start':
            payload['plan']['review_token'] = ui._review_tokens(self.server).issue('lifecycle',
                ui._review_identity(payload['connection'], self.server), ui._lifecycle_review_details(payload['plan']))
        return payload

    def post(self, path, payload=None, headers=None, raw=None):
        """Bypass socket setup, retaining do_POST, dispatch and HTTP serialization."""
        body = raw if raw is not None else json.dumps(payload).encode('utf-8')
        values = {'Host': '127.0.0.1:8765', 'Origin': self.server.origin,
                  'Cookie': 'myflames_test=test-cookie-secret',
                  'X-Myflames-Token': self.server.token, 'Content-Type': 'application/json',
                  'Content-Length': str(len(body))}
        values.update(headers or {})
        handler = object.__new__(ui.WorkspaceHandler)
        handler.server = self.server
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
        lines = head.decode('ascii').split('\r\n')
        status = int(lines[0].split()[1])
        response_headers = dict(line.split(': ', 1) for line in lines[1:])
        self.assertEqual(int(response_headers['Content-Length']), len(content))
        self.assertEqual(response_headers['Cache-Control'], 'no-store')
        self.assertEqual(response_headers['X-Content-Type-Options'], 'nosniff')
        return status, json.loads(content)

    def no_connections(self):
        """Guard all six routes, including factories imported under local aliases."""
        # ExitStack also lets callers assert mocks were untouched: do_POST catches
        # arbitrary exceptions and would otherwise turn a guard failure into 500.
        context = contextlib.ExitStack()
        guards = [context.enter_context(mock.patch('myflames.connector.MySQLConnection',
                          side_effect=AssertionError('connection opened before policy')))]
        for obj, name in ((accounts_api, 'MySQLConnection'), (lifecycle, '_connect'),
                          (lifecycle, 'dump_job'), (editor_session, '_open_session'),
                          (ui, '_with_saved_password')):
            guards.append(context.enter_context(mock.patch.object(
                obj, name, side_effect=AssertionError('I/O before policy: ' + name))))
        return context, guards

    def test_write_routes_are_registered_outside_read_only_server_views(self):
        for path in WRITES:
            with self.subTest(path=path):
                self.assertIn(path, ui._WRITE_PATHS)
                self.assertNotIn(path, ui._SERVER_VIEW_PATHS)

    def test_every_write_rejects_invalid_token_host_and_origin_before_dispatch(self):
        bad_headers = ({'Cookie': None}, {'Cookie': 'myflames_test=wrong'}, {'Origin': None}, {'X-Myflames-Token': None}, {'X-Myflames-Token': 'wrong'},
                       {'Host': 'attacker.example:8765'}, {'Host': None},
                       {'Origin': 'https://attacker.example'}, {'Origin': 'null'})
        with mock.patch.object(ui, 'api_response') as dispatch:
            for path in WRITES:
                for headers in bad_headers:
                    with self.subTest(path=path, headers=headers):
                        status, result = self.post(path, self.payload(path), headers)
                        self.assertEqual(status, 403)
                        self.assertIn('error', result)
            dispatch.assert_not_called()
        self.assertEqual(self.server.store.audit_records(), [])

    def test_every_write_rejects_bad_framing_and_json_before_dispatch(self):
        cases = (({'Content-Length': str(ui.MAX_BODY + 1)}, b'{}', 413),
                 ({'Content-Length': '0'}, b'', 413),
                 ({'Transfer-Encoding': 'chunked'}, b'{}', 413),
                 ({'Content-Length': 'not-an-integer'}, b'{}', 400),
                 ({}, b'{broken json', 400), ({}, b'\xff', 400),
                 ({'Content-Type': 'text/plain'}, b'{}', 415))
        with mock.patch.object(ui, 'api_response') as dispatch:
            for path in WRITES:
                for headers, body, expected in cases:
                    with self.subTest(path=path, headers=headers, body=body):
                        status, result = self.post(path, headers=headers, raw=body)
                        self.assertEqual(status, expected)
                        self.assertIn('error', result)
            dispatch.assert_not_called()

    def test_missing_or_nonboolean_confirmation_sends_nothing(self):
        for path in WRITES:
            for confirmed in (None, False, 'true', 1):
                with self.subTest(path=path, confirmed=confirmed):
                    payload = self.reviewed_payload(path)
                    if confirmed is not None:
                        payload['confirmed'] = confirmed
                    context, guards = self.no_connections()
                    with context:
                        status, result = self.post(path, payload)
                        self.assertEqual(status, 200)
                        envelope = result['result'] if path == '/api/lifecycle/start' else result
                        self.assertEqual(envelope['status'], 'needs_confirmation')
                        for guard in guards:
                            guard.assert_not_called()

    def test_kill_requires_reviewed_identity_before_confirmation(self):
        """A malformed target is rejected before checking literal confirmation."""
        context, guards = self.no_connections()
        with context:
            for expect in (None, {}, {'user': 'app'}, {'host': 'client:5000'}):
                with self.subTest(expect=expect):
                    payload = self.payload('/api/live/kill')
                    if expect is None:
                        payload.pop('expect')
                    else:
                        payload['expect'] = expect
                    status, result = self.post('/api/live/kill', payload)
                    self.assertEqual(status, 400)
                    self.assertIn('session you confirmed', result['error'])
            for guard in guards:
                guard.assert_not_called()

    def test_read_only_saved_profile_cannot_be_overridden_by_request(self):
        profile = self.server.store.save('profile', dict(self.connection, name='locked', read_only=True))
        for path in WRITES:
            with self.subTest(path=path):
                # The reviewed identity includes the saved profile id.
                payload = self.reviewed_payload(path, dict(
                    self.connection, profile_id=profile['id'], read_only=False, type='development'))
                payload['confirmed'] = True
                before = {r['id'] for r in self.server.store.audit_records()}
                context, guards = self.no_connections()
                with context:
                    status, result = self.post(path, payload)
                    self.assertEqual(status, 200)
                    envelope = result['result'] if path == '/api/lifecycle/start' else result
                    self.assertEqual(envelope['status'], 'refused')
                    records = [r for r in self.server.store.audit_records() if r['id'] not in before]
                    self.assertEqual(len(records), 1)
                    record = records[0]
                    # Lifecycle stores gate's refusal outcome verbatim; the
                    # other handlers label the read-only reason separately.
                    outcome = 'refused' if path == '/api/lifecycle/start' else 'read_only'
                    self.assertEqual((record['status'], record['outcome'], record['surface']),
                                     ('refused', outcome, 'ui'))
                    self.assertTrue(record['connection']['read_only'])
                    ids = result.get('audit_ids', [envelope.get('audit_id')])
                    self.assertEqual(ids, [record['id']])
                    self.assertNotIn(self.connection['password'], json.dumps(records))
                    for guard in guards:
                        guard.assert_not_called()

    def test_unencodable_result_on_a_sql_outcome_path_is_unknown_not_refused(self):
        # SA1 H-b: the statement already ran; a NaN in the answer is a 500.
        with mock.patch.object(ui, 'api_response', return_value={'status': 'ok', 'value': float('nan')}), \
                mock.patch.object(ui, '_log_unexpected_error'):
            status, result = self.post('/api/live/kill', self.payload('/api/live/kill'))
        self.assertEqual(status, 500)
        self.assertNotIn('NaN', json.dumps(result))

    def test_content_length_takes_decimal_digits_only(self):
        # SA1 H-e: int() accepts "1_0" and "+2"; the server does not.
        body = json.dumps(self.payload('/api/editor/run')).encode('utf-8')
        for value in ('1_0', '+2', '0x10'):
            with self.subTest(value=value), mock.patch.object(ui, 'api_response') as dispatch:
                status, _ = self.post('/api/editor/run', raw=body, headers={'Content-Length': value})
                self.assertEqual(status, 400)
                dispatch.assert_not_called()

    def test_error_status_mapping(self):
        cases = ((editor_session.EditorError('tab busy', 'busy'), 409, 'busy'),
                 (editor_session.EditorError('no tab', 'no_session'), 400, 'no_session'),
                 (SessionTooLarge('workspace too large'), 413, 'session_too_large'),
                 (RuntimeError('private implementation detail'), 500, None))
        for error, expected, code in cases:
            with self.subTest(error=type(error).__name__, code=code):
                with mock.patch.object(ui, 'api_response', side_effect=error):
                    status, result = self.post('/api/editor/run', self.payload('/api/editor/run'))
                self.assertEqual(status, expected)
                if code:
                    self.assertEqual(result['code'], code)
                if expected == 500:
                    self.assertNotIn('private implementation detail', json.dumps(result))

    def test_failed_reads_lead_with_plain_words_on_every_server_view(self):
        """Every Server view's read answers through the same 400 path: a
        connection that fails leads with what to check, then the client's
        line, and never under "Could not complete the request: "."""
        line = "ERROR 2003 (HY000): Can't connect to MySQL server on '127.0.0.1:3306' (61)"
        expected = ("Could not connect to the server. Check that it is running and that the host and port "
                    "are right. " + line)
        refused = ConnectorError("mysql client exited 1: " + line)
        connection = {'host': '127.0.0.1', 'port': 3306, 'user': 'root'}
        for path in ('/api/live/health', '/api/live/innodb', '/api/live/locks', '/api/live/sessions',
                     '/api/live/waits', '/api/live/config', '/api/live/error-log', '/api/live/top'):
            with self.subTest(path=path):
                with mock.patch('myflames.connector.MySQLConnection', side_effect=refused):
                    status, result = self.post(path, {'connection': dict(connection)})
                self.assertEqual((status, result), (400, {'error': expected}))

    def test_a_reader_context_and_the_generic_prefix_never_stack(self):
        line = "ERROR 2003 (HY000): Can't connect to MySQL server on '127.0.0.1:3306' (61)"
        denied = "ERROR 1045 (28000): Access denied for user 'root'@'172.17.0.1' (using password: YES)"
        cases = (
            # Health's own context before a connection error: the lead replaces it.
            (ValueError("Could not read the server status: " + line),
             "Could not connect to the server. Check that it is running and that the host and port are right. " + line),
            (ConnectorError("mysql client exited 1: " + denied),
             "The server refused the user name or password. Check both, and that the account may connect from "
             "your address. " + denied),
            # A lost connection keeps what was being done.
            (ValueError("Could not end connection 41: ERROR 2013 (HY000): Lost connection to MySQL server during query"),
             "Lost the connection to the server. Check that it is still running: it may have restarted, or a "
             "network or time limit ended the connection. Could not end connection 41: ERROR 2013 (HY000): Lost "
             "connection to MySQL server during query"),
            # A message that says what failed is sent as it is.
            (ValueError("Could not read the configuration: ERROR 1227 (42000): Access denied; you need the PROCESS privilege"),
             "Could not read the configuration: ERROR 1227 (42000): Access denied; you need the PROCESS privilege"),
            # Only a message that does not say what failed gets the prefix.
            (ValueError("Port must be between 1 and 65535."), "Could not complete the request: Port must be between 1 and 65535."),
            # A client error passes through as it is.
            (ConnectorError("mysql client exited 1: ERROR 1142 (42000): SELECT command denied"),
             "mysql client exited 1: ERROR 1142 (42000): SELECT command denied"),
        )
        for error, expected in cases:
            with self.subTest(error=str(error)):
                with mock.patch.object(ui, 'api_response', side_effect=error):
                    status, result = self.post('/api/live/health', {'connection': {'host': '127.0.0.1'}})
                self.assertEqual((status, result), (400, {'error': expected}))
                self.assertNotIn('Could not complete the request: Could not', result['error'])

    def test_unknown_post_path_is_404_without_dispatch(self):
        with mock.patch.object(ui, 'api_response') as dispatch:
            status, result = self.post('/api/live/not-a-write', {})
        self.assertEqual((status, result), (404, {'error': 'Not found.'}))
        dispatch.assert_not_called()

    def test_connector_errors_are_400_and_redacted_by_each_real_write_route(self):
        secret = self.connection['password']
        for path in WRITES:
            with self.subTest(path=path):
                payload = self.reviewed_payload(path)
                payload['confirmed'] = True
                if path == '/api/editor/run':
                    status, asked = self.post(path, self.payload(path))
                    self.assertEqual((status, asked['status']), (200, 'needs_confirmation'))
                    payload['confirm_token'] = asked['confirmation']['token']
                error = ConnectorError('ERROR 1045: Access denied using password ' + secret)
                with mock.patch('myflames.connector.MySQLConnection', side_effect=error) as connect, \
                        mock.patch.object(accounts_api, 'MySQLConnection', side_effect=error) as account, \
                        mock.patch.object(lifecycle, 'dump_job', side_effect=error) as dump, \
                        mock.patch.object(editor_session, '_open_session', side_effect=error) as editor:
                    status, result = self.post(path, payload)
                self.assertEqual(status, 400)
                self.assertIn('ERROR 1045', result['error'])
                self.assertIn('[redacted]', result['error'])
                self.assertNotIn(secret, json.dumps(result))
                self.assertEqual(sum(g.call_count for g in (connect, account, dump, editor)), 1)
                self.assertNotIn(secret, json.dumps(self.server.store.audit_records()))


class _FakeShellJob:
    """Just enough of managed_shell.InstallJob for cancel and snapshots."""
    def __init__(self):
        import threading
        self.id = 'a' * 32
        self.state = 'downloading'
        self.cancel_event = threading.Event()
        self.watchdog = None

    def snapshot(self):
        return {'id': self.id, 'state': self.state, 'version': '9.7.0',
                'received': 0, 'total': 158574987, 'elapsed_s': 0.0, 'error': None, 'cleaning': False}


class TestManagedShellHTTP(unittest.TestCase):
    """The three /api/client/shell/* endpoints over the real POST handler."""
    PATHS = ('/api/client/shell/status', '/api/client/shell/install', '/api/client/shell/cancel')

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = mock.patch.dict(os.environ, {'HOME': temp.name, 'USERPROFILE': temp.name,
                                          'MYFLAMES_SECRET_BACKEND': 'vault'})
        env.start()
        self.addCleanup(env.stop)
        self.server = SimpleNamespace(origin='http://127.0.0.1:8765', token='test-session-token',
                                      cookie_name='myflames_test', session_secret='test-cookie-secret',
                                      store=WorkspaceStore())
        self.status_payload = {'schema_version': 'managed-shell-status-1.0', 'supported': True,
                               'unsupported_reason': None, 'platform': 'darwin-arm64',
                               'pinned': {'version': '9.7.0', 'size': 157547585,
                                          'license': 'GPL-2.0-only WITH Universal-FOSS-exception-1.0',
                                          'license_url': 'https://www.mysql.com/about/legal/licensing/oem/',
                                          'downloads_url': 'https://dev.mysql.com/downloads/shell/9.7.html'},
                               'installed': None, 'job': None}
        # Even a regression past validation cannot open a socket.
        for name in ('socket.socket', 'socket.create_connection'):
            guard = mock.patch(name, side_effect=AssertionError('HTTP tests must not open sockets'))
            guard.start()
            self.addCleanup(guard.stop)

    def post(self, path, payload=None, headers=None, raw=None):
        """Bypass socket setup, retaining do_POST, dispatch and HTTP serialization."""
        body = raw if raw is not None else json.dumps(payload).encode('utf-8')
        values = {'Host': '127.0.0.1:8765', 'Origin': self.server.origin,
                  'Cookie': 'myflames_test=test-cookie-secret',
                  'X-Myflames-Token': self.server.token, 'Content-Type': 'application/json',
                  'Content-Length': str(len(body))}
        values.update(headers or {})
        handler = object.__new__(ui.WorkspaceHandler)
        handler.server = self.server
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
        return int(head.decode('ascii').split('\r\n', 1)[0].split()[1]), json.loads(content)

    def test_status_answers_managed_shell_status(self):
        with mock.patch.object(managed_shell, 'status', return_value=self.status_payload) as status_call:
            status, result = self.post('/api/client/shell/status', {})
        self.assertEqual(status, 200)
        self.assertEqual(result, self.status_payload)
        status_call.assert_called_once_with(os.fspath(self.server.store.path.parent))

    def test_status_refuses_any_payload_key(self):
        with mock.patch.object(managed_shell, 'status', side_effect=AssertionError('called')) as status_call:
            for payload in ({'unexpected': True}, {'id': 'a' * 32}, {'connection': {}}, {'password': 'secret'}):
                with self.subTest(payload=payload):
                    status, result = self.post('/api/client/shell/status', payload)
                    self.assertEqual(status, 400)
                    self.assertIn('error', result)
            status_call.assert_not_called()

    def test_install_starts_the_flight_and_reports_refusals_plainly(self):
        job = _FakeShellJob()
        with mock.patch.object(managed_shell, 'start_install', return_value=job.snapshot()) as start, \
                mock.patch.object(managed_shell, 'status', return_value=self.status_payload):
            status, result = self.post('/api/client/shell/install', {})
        self.assertEqual(status, 200)
        start.assert_called_once_with(os.fspath(self.server.store.path.parent))
        with mock.patch.object(managed_shell, 'start_install',
                               side_effect=managed_shell.Refused('A MySQL Shell installation is already running.')):
            status, result = self.post('/api/client/shell/install', {})
        self.assertEqual(status, 400)
        self.assertEqual(result['error'], 'A MySQL Shell installation is already running.')

    def test_install_refuses_any_payload_key(self):
        with mock.patch.object(managed_shell, 'start_install', side_effect=AssertionError('called')) as start:
            for payload in ({'id': 'a' * 32}, {'connection': {}}, ['not', 'an', 'object']):
                with self.subTest(payload=payload):
                    status, result = self.post('/api/client/shell/install', payload)
                    self.assertEqual(status, 400)
                    self.assertIn('error', result)
            start.assert_not_called()

    def test_cancel_requires_one_well_formed_id(self):
        with mock.patch.object(managed_shell, 'cancel', side_effect=AssertionError('Invalid id reached cancel')) as cancel:
            for payload, sentence in (
                    ({}, 'Name the running MySQL Shell download to stop.'),
                    ({'id': None}, 'Name the running MySQL Shell download to stop.'),
                    ({'id': 42}, 'Name the running MySQL Shell download to stop.'),
                    ({'id': ''}, 'Name the running MySQL Shell download to stop.'),
                    ({'id': 'a' * 65}, 'Name the running MySQL Shell download to stop.'),
                    ({'id': 'a' * 32, 'extra': True}, 'Unexpected MySQL Shell field.')):
                with self.subTest(payload=payload):
                    status, result = self.post('/api/client/shell/cancel', payload)
                    self.assertEqual(status, 400)
                    self.assertEqual(result['error'], 'Could not complete the request: ' + sentence)
            cancel.assert_not_called()

    def test_cancel_without_a_job_is_a_plain_400(self):
        with mock.patch.object(managed_shell, '_JOB', None):
            status, result = self.post('/api/client/shell/cancel', {'id': 'a' * 32})
        self.assertEqual(status, 400)
        self.assertEqual(result['error'], 'No MySQL Shell download is running.')

    def test_stale_cancel_id_never_stops_the_running_job(self):
        job = _FakeShellJob()
        with mock.patch.object(managed_shell, '_JOB', job), \
                mock.patch.object(managed_shell, 'status', return_value=self.status_payload):
            status, result = self.post('/api/client/shell/cancel', {'id': 'b' * 32})
            self.assertEqual(status, 400)
            self.assertEqual(result['error'], 'That MySQL Shell download is no longer active.')
            self.assertFalse(job.cancel_event.is_set(), 'a stale id must not cancel the running job')
            self.assertEqual(job.state, 'downloading')
            status, result = self.post('/api/client/shell/cancel', {'id': job.id})
            self.assertEqual(status, 200)
            self.assertTrue(job.cancel_event.is_set())

    def test_authentication_and_origin_run_before_dispatch(self):
        bad_headers = ({'Cookie': None}, {'X-Myflames-Token': 'wrong'},
                       {'Host': 'attacker.example:8765'}, {'Origin': 'https://attacker.example'})
        with mock.patch.object(managed_shell, 'status', side_effect=AssertionError('called')) as status_call:
            for path in self.PATHS:
                for headers in bad_headers:
                    with self.subTest(path=path, headers=headers):
                        payload = {'id': 'a' * 32} if path.endswith('/cancel') else {}
                        status, result = self.post(path, payload, headers)
                        self.assertEqual(status, 403)
                        self.assertIn('error', result)
            status_call.assert_not_called()


if __name__ == '__main__':
    unittest.main()
