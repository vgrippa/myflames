"""Cluster window HTTP reads use one active route and real identity binding.

MariaDB 11.8 and PXC 8.4 captures supply the first status samples. Explicit
synthetic counter deltas supply the second samples. Only client transport and
sampling time are replaced; consent, SQL classification, the evidence binder,
the sampler and the authenticated HTTP dispatcher remain real.
"""
import contextlib
import copy
from email.message import Message
import json
from pathlib import Path
import threading
import time
import types
from unittest import mock

from myflames import cluster, connection_groups, connector, dbops, galera_peers
from myflames import galera_window, read_cancel, report, ui, workspace_store
from _perf_replay import FakeTime, batch
from _reviewed_replay import evidence_body, read_statements
from test_chart_data import validate
from test_connection_groups import GroupCase
import test_galera_peers as peer_fixtures
import test_cluster_peers_api as peer_api


ROOT = Path(__file__).resolve().parent.parent
PATH = '/api/live/cluster/window'
REFUSAL = 'This saved connection is outside the current connection group.'
SUPERSEDES = ['flow_control', 'cert_failures']
REPORT_KEYS = {'schema', 'interval_s', 'rates', 'now', 'since_reset', 'ist',
               'latency', 'delayed', 'findings', 'notes', 'available', 'supersedes'}


def samples(engine, interval=5):
    """Recorded first sample plus explicitly derived second-sample counters."""
    first = peer_fixtures.recording('%s-healthy-%s-1' % (engine, engine))
    first['status'].update(Uptime='1000', Uptime_since_flush_status='1000')
    second = copy.deepcopy(first)
    for name, delta in {'Uptime': interval, 'Uptime_since_flush_status': interval,
                        'wsrep_replicated': 20, 'wsrep_last_committed': 20,
                        'wsrep_local_cert_failures': 2, 'wsrep_local_bf_aborts': 1,
                        'wsrep_flow_control_paused_ns': 1000000000}.items():
        second['status'][name] = str(int(first['status'].get(name, '0')) + delta)
    return [first, second]


class WindowClients(peer_fixtures.FakeClients):
    """Replay one identity prefix and one status body per active-node login."""

    def __init__(self, answers):
        super(WindowClients, self).__init__(answers)
        self.response = self.answer

    def answer(self, conn, sql, answers):
        body, marker = evidence_body(sql)
        if body.strip().rstrip(';') != galera_window.TAG + galera_window.STATUS_SQL:
            raise AssertionError('Unexpected window read body: %r' % body)
        if marker is None:
            raise AssertionError('The sample must carry its own packet identity.')
        index = sum(host == conn.host for host, _, _, _ in self.calls) - 1
        if index >= len(answers):
            raise AssertionError('More client logins than the two recorded samples.')
        answer = answers[index]
        prefix = answer.get('prefix', answer)
        rows = [(name, prefix['variables'][name]) for name in peer_fixtures.EVIDENCE_NAMES
                if name in prefix['variables']]
        rows.extend((name, prefix['status'][name]) for name in peer_fixtures.EVIDENCE_STATUS
                    if name in prefix['status'])
        rows.append((marker,))
        rows.extend(answer['status'].items())
        return batch(rows)


class ClusterWindowAPITests(GroupCase):
    def setUp(self):
        super(ClusterWindowAPITests, self).setUp()
        self.workspace = types.SimpleNamespace(store=self.store, token='test-token')
        self.configure('galera')

    def configure(self, engine, interval=5):
        for profile in self.store.list('profile'):
            self.store.assign_profile_group([profile['id']], '')
        self.active = self.save(engine + '-1', 'G', type='development')
        self.peer = self.save(engine + '-2', 'G', type='development')
        self.connection = dict(self.request(self.active), group_name='G')
        self.answers = {self.active['host']: samples(engine, interval)}
        self.clients = WindowClients(self.answers)
        self.clock = FakeTime(query_s=0)

    @contextlib.contextmanager
    def transport(self, fake_time=True):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(connector, 'MySQLConnection', side_effect=self.clients.connect))
            if fake_time:
                # Replace this module's clock only, so single-flight timeout
                # and cancellation behavior continue to use wall-clock time.
                stack.enter_context(mock.patch.object(galera_window, 'time', self.clock))
            yield self.clients
        self.assertEqual(self.clients.active, 0)
        self.assertTrue(all(conn.closed for conn in self.clients.instances))

    def post(self, payload=None, path=PATH, cancellable=None):
        """Run the authenticated POST dispatcher without starting a listener."""
        handler = object.__new__(ui.WorkspaceHandler)
        handler.path, handler.server = path, self.workspace
        handler.headers = Message()
        body = json.dumps(payload if payload is not None else {'connection': self.connection}).encode('utf-8')
        handler.headers['Content-Type'] = 'application/json'
        handler.headers['Content-Length'] = str(len(body))
        handler.headers['X-Myflames-Token'] = self.workspace.token
        handler._local_request = lambda: True
        handler._authenticated = lambda: True
        handler._read_body = lambda size: body
        handler._send = mock.Mock()
        if cancellable is not None:
            handler.connection = object()
            handler._cancellable_read = cancellable
        handler.do_POST()
        return handler._send.call_args[0][:2] if handler._send.called else (None, None)

    def read(self, **extra):
        return ui.api_response(PATH, dict(extra, connection=self.connection), self.workspace)

    def assert_schema(self, result):
        schema = json.loads((ROOT / 'docs/schemas/galera-window-1.0.json').read_text(encoding='utf-8'))
        validate(result, schema)
        json.dumps(result, allow_nan=False)
        return result

    def assert_unavailable(self, result):
        self.assert_schema(result)
        self.assertEqual(set(result), {'schema', 'available', 'message'})
        self.assertEqual(result['schema'], 'galera-window-1.0')
        self.assertIs(result['available'], False)
        self.assertIsInstance(result['message'], str)
        self.assertTrue(result['message'])
        self.assertIn(result['message'], (galera_window.NO_PROVIDER, galera_window.IDENTITY_UNAVAILABLE))
        self.assertNotIn('test-password', json.dumps(result))

    def test_galera_and_pxc_http_replay_samples_only_the_active_saved_route(self):
        for engine in ('galera', 'pxc'):
            with self.subTest(engine=engine):
                self.configure(engine)
                before = self.store.list('profile')
                with self.transport(), \
                        mock.patch.object(self.store, 'connection_with_saved_password',
                                          wraps=self.store.connection_with_saved_password) as passwords, \
                        mock.patch.object(galera_peers, 'read_peers', wraps=galera_peers.read_peers) as peers, \
                        mock.patch.object(cluster, 'read_status', wraps=cluster.read_status) as main:
                    status, result = self.post()
                self.assertEqual(status, 200, result)
                self.assert_schema(result)
                self.assertEqual(set(result), REPORT_KEYS)
                self.assertIs(result['available'], True)
                self.assertEqual(result['supersedes'], SUPERSEDES)
                self.assertEqual(result['interval_s'], 5)
                self.assertEqual(result['rates']['replicated'], {'delta': 20, 'rate': 4})
                self.assertEqual(result['rates']['local_cert_failures'], {'delta': 2, 'rate': 0.4})
                self.assertEqual(result['rates']['flow_control_paused'], 0.2)
                ids = {finding['id'] for finding in result['findings']}
                self.assertTrue({'flow_control_now', 'cert_failures_now', 'bf_aborts_now'} <= ids)
                self.assertFalse(ids & set(SUPERSEDES))
                self.assertEqual(self.clock.slept, [5])
                self.assertEqual(len(self.clients.calls), 2)
                self.assertEqual([conn.host for conn in self.clients.instances], [self.active['host']])
                self.assertEqual([call[0][0]['profile_id'] for call in passwords.call_args_list], [self.active['id']])
                self.assertEqual(self.store.list('profile'), before)
                peers.assert_not_called()
                main.assert_not_called()
                for host, sql, flags, _timeout in self.clients.calls:
                    self.assertEqual(host, self.active['host'])
                    self.assertTrue(sql.startswith('DELIMITER '))
                    self.assertIn('--skip-reconnect', flags)
                    for statement in read_statements(sql):
                        self.assertEqual(dbops.classify(statement)['kind'], 'read')
                    self.assertNotIn('information_schema.TABLES', sql)

    def test_saved_without_group_and_unsaved_direct_connections_are_supported(self):
        for mode in ('saved', 'unsaved'):
            with self.subTest(mode=mode):
                self.configure('galera')
                self.connection.pop('group_name')
                if mode == 'unsaved':
                    self.connection.pop('profile_id')
                    self.connection['password'] = 'test-password'
                with self.transport():
                    status, result = self.post()
                self.assertEqual(status, 200, result)
                self.assertTrue(self.assert_schema(result)['available'])
                self.assertEqual(len(self.clients.calls), 2)
                self.assertEqual({host for host, _, _, _ in self.clients.calls}, {self.active['host']})

    def test_intervals_clamp_integer_bounds_and_default_other_types(self):
        for requested, expected in ((1, 1), (60, 60), (0, 1), (-20, 1), (61, 60),
                                    (10 ** 30, 60), (None, 5), (True, 5), (False, 5),
                                    ('1', 5), (1.5, 5), ([], 5), ({}, 5)):
            with self.subTest(interval_s=requested):
                self.configure('galera', expected)
                with self.transport():
                    status, result = self.post({'connection': self.connection, 'interval_s': requested})
                self.assertEqual(status, 200, result)
                self.assertTrue(self.assert_schema(result)['available'])
                self.assertEqual(result['interval_s'], expected)
                self.assertEqual(self.clock.slept, [expected])
                self.assertEqual(len(self.clients.calls), 2)

    def test_non_galera_and_unbound_first_sample_never_wait_or_read_again(self):
        for failure in ('no_provider', 'no_identity', 'no_uuid', 'nil_uuid', 'body_uuid_mismatch'):
            with self.subTest(failure=failure):
                self.configure('galera')
                first = self.answers[self.active['host']][0]
                if failure == 'no_provider':
                    first['variables'].update(wsrep_provider='none', wsrep_on='OFF')
                    first['status'] = {'Uptime': '1000'}
                elif failure == 'no_identity':
                    first['variables'].pop('server_id', None)
                elif failure == 'no_uuid':
                    first['status'].pop('wsrep_gcomm_uuid', None)
                elif failure == 'nil_uuid':
                    first['status']['wsrep_gcomm_uuid'] = peer_fixtures.NIL_UUID
                else:
                    first['prefix'] = copy.deepcopy(first)
                    first['status']['wsrep_gcomm_uuid'] = peer_fixtures.OTHER_UUID
                with self.transport():
                    status, result = self.post()
                self.assertEqual(status, 200, result)
                self.assert_unavailable(result)
                self.assertEqual(len(self.clients.calls), 1)
                self.assertEqual(self.clock.slept, [])

    def test_changed_second_identity_discards_all_window_gauges_and_supersedes(self):
        for engine in ('galera', 'pxc'):
            with self.subTest(engine=engine):
                self.configure(engine)
                self.answers[self.active['host']][1]['status']['wsrep_gcomm_uuid'] = peer_fixtures.OTHER_UUID
                with self.transport():
                    status, result = self.post()
                self.assertEqual(status, 200, result)
                self.assert_unavailable(result)
                self.assertEqual(len(self.clients.calls), 2)

    def test_outside_group_and_stale_endpoint_refuse_before_secret_or_client(self):
        outside = self.save('outside', 'H')
        for connection in (dict(self.request(outside), group_name='G'),
                           dict(self.connection, profile_id='missing'),
                           dict(self.connection, group_name=''),
                           dict(self.connection, host='unsaved.example')):
            with self.subTest(connection=connection), \
                    mock.patch.object(self.store, 'connection_with_saved_password') as password, \
                    mock.patch.object(connector, 'MySQLConnection') as client:
                status, result = self.post({'connection': connection})
            self.assertEqual(status, 400, result)
            self.assertIn(REFUSAL, result['error'])
            password.assert_not_called()
            client.assert_not_called()

    def test_dispatch_race_cannot_reuse_endpoint_or_group_incarnation(self):
        original = ui._single_flight_read
        for change in ('endpoint', 'group_generation'):
            with self.subTest(change=change):
                self.configure('galera')
                current = self.store.get('profile', self.active['id'])
                def race(*args, **kwargs):
                    if change == 'endpoint':
                        self.store.save('profile', dict(current, host='changed.example'), current['id'],
                                        password='test-password', remember=True)
                    else:
                        self.store.delete_connection_group('G')
                        self.store.save_connection_group('G', [self.active['id'], self.peer['id']])
                    return original(*args, **kwargs)
                with mock.patch.object(ui, '_single_flight_read', side_effect=race), \
                        mock.patch.object(self.store, 'connection_with_saved_password') as password, \
                        mock.patch.object(connector, 'MySQLConnection') as client:
                    status, result = self.post()
                self.assertEqual(status, 400, result)
                password.assert_not_called()
                client.assert_not_called()

    def test_consent_revoked_in_window_stops_before_the_second_client_login(self):
        def revoke(seconds):
            self.clock.now += seconds
            self.store.assign_profile_group([self.active['id']], '')
        self.clock.sleep = revoke
        with self.transport():
            status, result = self.post()
        self.assertEqual(status, 400, result)
        self.assertNotIn('rates', result)
        self.assertEqual(len(self.clients.calls), 1)

    def test_group_revoked_after_second_sample_refuses_publication(self):
        def revoke(conn, sql):
            if len(self.clients.calls) == 2:
                self.store.assign_profile_group([self.active['id']], '')
        self.clients.after_query = revoke
        with self.transport():
            status, result = self.post()
        self.assertEqual(status, 400, result)
        self.assertNotIn('rates', result)
        self.assertEqual(len(self.clients.calls), 2)

    def test_cancel_mid_wait_joins_the_worker_without_a_second_login(self):
        entered = threading.Event()
        cancel = threading.Event()
        stopped = threading.Event()
        errors = []
        original_wait = read_cancel.wait
        def waiting(seconds, sleep=None):
            entered.set()
            return original_wait(seconds, sleep)
        def read():
            try:
                with read_cancel.scope(cancel):
                    self.read(interval_s=30)
            except read_cancel.CancelledRead:
                stopped.set()
            except BaseException as exc:
                errors.append(exc)
        worker = threading.Thread(target=read, name='test-cluster-window-caller')
        with self.transport(fake_time=False), mock.patch.object(read_cancel, 'wait', side_effect=waiting):
            worker.start()
            try:
                self.assertTrue(entered.wait(3), 'The sampling window was never entered.')
                self.assertEqual(len(self.clients.calls), 1)
                cancel.set()
            finally:
                cancel.set()
                worker.join(timeout=3)
            self.assertFalse(worker.is_alive(), 'The cancelled caller left a worker running.')
        self.assertEqual(errors, [])
        self.assertTrue(stopped.is_set())
        self.assertEqual(len(self.clients.calls), 1)

    def test_identical_inflight_requests_share_one_sampling_window(self):
        entered = threading.Event()
        release = threading.Event()
        results, errors = [], []
        def sleep(seconds):
            entered.set()
            if not release.wait(3):
                raise AssertionError('The test did not release the sampling window.')
            self.clock.now += seconds
        self.clock.sleep = sleep
        def read():
            try:
                results.append(self.read())
            except BaseException as exc:
                errors.append(exc)
        callers = [threading.Thread(target=read, name='test-cluster-window-%d' % index)
                   for index in range(2)]
        with self.transport():
            callers[0].start()
            try:
                self.assertTrue(entered.wait(3))
                callers[1].start()
                deadline = time.monotonic() + 3
                joined = False
                while time.monotonic() < deadline:
                    with report._FLIGHTS_LOCK:
                        joined = any(flight.callers == 2 for flight in report._FLIGHTS.values())
                    if joined:
                        break
                    threading.Event().wait(0.01)
                self.assertTrue(joined, 'Identical requests did not join a shared read.')
            finally:
                release.set()
                for caller in callers:
                    if caller.ident is not None:
                        caller.join(timeout=3)
            self.assertFalse(any(caller.is_alive() for caller in callers))
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertIsNot(results[0], results[1])
        self.assertEqual(len(self.clients.calls), 2)
        self.assertEqual(len(self.clients.instances), 1)

    def test_client_reports_members_uuids_and_addresses_are_ignored(self):
        forged = {'schema': 'galera-window-1.0', 'available': True, 'rates': {'forged': 999}}
        with self.transport():
            result = self.read(report=forged, first=forged, second=forged, uuid='forged',
                               address='outside.example:3306', members=[{'uuid': 'forged'}],
                               peers=[{'profile_id': 'outside'}], available=True, supersedes=['forged'])
        self.assertTrue(self.assert_schema(result)['available'])
        self.assertNotIn('forged', json.dumps(result))
        self.assertNotIn('outside.example', json.dumps(result))
        self.assertEqual({host for host, _, _, _ in self.clients.calls}, {self.active['host']})

    def test_read_is_cancellable_but_not_a_server_refresh_or_write(self):
        self.assertIn(PATH, ui._CANCELLABLE_READ_PATHS)
        self.assertNotIn(PATH, ui._SERVER_VIEW_PATHS)
        self.assertNotIn(PATH, ui._WRITE_PATHS)
        callback = mock.Mock(return_value={'cancel_scope': True})
        self.assertEqual(self.post(cancellable=callback), (200, {'cancel_scope': True}))
        callback.assert_called_once()

    def test_main_cluster_report_does_not_start_or_wait_for_the_window(self):
        answer = self.answers[self.active['host']][0]
        self.clients = peer_api.ClusterPeerClients({
            self.active['host']: answer,
            self.peer['host']: peer_fixtures.recording('galera-healthy-galera-2'),
        })
        with self.transport(), \
                mock.patch.object(galera_window, 'sample_window', wraps=galera_window.sample_window) as window, \
                mock.patch.object(galera_peers, 'read_peers', wraps=galera_peers.read_peers) as peers:
            status, result = self.post(path='/api/live/cluster')
        self.assertEqual(status, 200, result)
        self.assertTrue(result['available'])
        self.assertEqual(result['schema_version'], cluster.SCHEMA_VERSION)
        window.assert_not_called()
        peers.assert_not_called()
        self.assertEqual(self.clock.slept, [])

    def test_window_reads_never_persist_topology_or_reserve_an_observation(self):
        before = {profile['id']: self.store._profile(profile['id']) for profile in self.store.list('profile')}
        with self.transport(), \
                mock.patch.object(connection_groups, 'begin_read', wraps=connection_groups.begin_read) as begin, \
                mock.patch.object(connection_groups, 'finish_read', wraps=connection_groups.finish_read) as finish, \
                mock.patch.object(self.store, 'record_topology_identity',
                                  wraps=self.store.record_topology_identity) as record:
            self.assert_schema(self.read())
        self.assertEqual({profile['id']: self.store._profile(profile['id'])
                          for profile in self.store.list('profile')}, before)
        for call in (begin, finish, record):
            call.assert_not_called()

    def test_saved_secret_rotation_changes_single_flight_consent_snapshot(self):
        keys = []
        original = report.run_single_flight
        def capture(key, *args, **kwargs):
            keys.append(key)
            return original(key, *args, **kwargs)
        with self.transport(), mock.patch.object(report, 'run_single_flight', side_effect=capture):
            self.read()
            current = self.store.get('profile', self.active['id'])
            with mock.patch.object(workspace_store, '_now', return_value=current['updated_at']):
                self.store.save('profile', current, current['id'], password='rotated-password', remember=True)
            self.clients.calls[:] = []
            self.read()
        self.assertEqual(len(keys), 2)
        self.assertNotEqual(keys[0][3], keys[1][3])
        self.assertNotIn('test-password', repr(keys))
        self.assertNotIn('rotated-password', repr(keys))

    def test_transport_errors_are_redacted_and_never_become_available(self):
        for error in (connector.ConnectorError('ERROR 1045 (28000): Access denied password=test-password'),
                      connector.ConnectorError('ERROR 2013 (HY000): Lost connection test-password'),
                      connector.PartialReadError('ERROR 1227 (42000) at line 2: denied test-password', '')):
            with self.subTest(error=type(error).__name__):
                self.configure('galera')
                self.clients.failures[self.active['host']] = error
                with self.transport():
                    status, result = self.post()
                self.assertEqual(status, 400, result)
                self.assertIn('error', result)
                self.assertNotIn('available', result)
                self.assertNotIn('test-password', json.dumps(result))
                self.assertNotIn('identity_outcome', json.dumps(result))
                self.assertEqual(len(self.clients.calls), 1)

    def test_connector_setup_error_redacts_the_saved_password(self):
        error = connector.ConnectorError('Could not open the client: password=test-password')
        with mock.patch.object(connector, 'MySQLConnection', side_effect=error):
            status, result = self.post()
        self.assertEqual(status, 400, result)
        self.assertIn('error', result)
        self.assertNotIn('test-password', json.dumps(result))

    def test_schema_rejects_invalid_findings_and_superseding_unavailable_windows(self):
        with self.transport():
            result = self.assert_schema(self.read())
        invalid = copy.deepcopy(result)
        invalid['findings'][0]['status'] = 'info'
        with self.assertRaises(AssertionError):
            self.assert_schema(invalid)
        invalid = {'schema': 'galera-window-1.0', 'available': False,
                   'message': 'Unavailable.', 'supersedes': SUPERSEDES}
        with self.assertRaises(AssertionError):
            self.assert_schema(invalid)

    def test_no_cli_subcommand_or_mcp_tool_reaches_window_reader(self):
        # The command line and MCP server are gone; the desktop backend and
        # ui.py are the only entry points left, and ui.py routes the window
        # reader through the API. backend.py must not reach it directly.
        for name in ('cli.py', 'workspace_cli.py', 'mcp_server.py'):
            with self.subTest(path=name):
                self.assertFalse((ROOT / 'myflames' / name).exists())
        source = (ROOT / 'myflames/backend.py').read_text(encoding='utf-8')
        self.assertNotRegex(source, r'galera_window|cluster/window|\bsample_window\b')
