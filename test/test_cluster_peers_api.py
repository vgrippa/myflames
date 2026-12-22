"""Cluster peer HTTP reads use saved consent and server-built member identities.

The store, guards, SQL classification, report parser and peer binder stay real.
Only the connector transport is replaced with captured Galera/PXC answers;
these tests neither start a service nor use the user's credentials.
"""
import copy
import contextlib
from email.message import Message
import json
from pathlib import Path
import re
import threading
import types
from unittest import mock

from myflames import cluster, connection_groups, connector, galera_peers, read_cancel, report, ui, workspace_store
from _perf_replay import batch
from _reviewed_replay import evidence_body, evidence_call, evidence_options
from test_chart_data import validate
from test_connection_groups import GroupCase
import test_galera_peers as peer_fixtures


ROOT = Path(__file__).resolve().parent.parent
PATH = '/api/live/cluster/peers'
REFUSAL = 'This saved connection is outside the current topology.'


class ClusterPeerClients(peer_fixtures.FakeClients):
    """Replay the active report and one bound status packet per saved route."""

    def __init__(self, answers):
        super(ClusterPeerClients, self).__init__(answers)
        self.response = self.answer

    def connect(self, **options):
        conn = super(ClusterPeerClients, self).connect(**options)
        # The ordinary Cluster route inspects these public connector fields.
        for key, value in options.items():
            setattr(conn, key, value)
        return conn

    @staticmethod
    def answer(conn, sql, answer):
        if sql.startswith('DELIMITER '):
            if galera_peers.STATUS_SQL in sql:
                return peer_fixtures.packet_response(sql, answer)
            body, marker = evidence_body(sql)
            if answer.get('status_denied'):
                # The evidence prefix itself was denied: no completed marker.
                raise connector.PartialReadError(
                    'ERROR 1227 (42000) at line 2: Access denied: %s' % answer['status_denied'], '')
            values = dict(answer['variables'], **answer['status'])
            @evidence_options
            def packet():
                return evidence_call(lambda: ClusterPeerClients.answer(conn, body, answer), marker, values,
                                     preserve_login_errors=True)
            return packet(retain_partial_stdout=True)
        if sql == cluster.CLUSTER_TAG + cluster._preflight_variables_sql():
            names = re.findall(r"'([^']*)'", cluster._preflight_variables_sql())
            return batch([(name, answer['variables'][name]) for name in names
                          if name in answer['variables']] +
                         [(cluster._CURRENT_USER_MARKER, 'observer@localhost')])
        if sql == cluster.CLUSTER_TAG + cluster._LOST_SQL:
            return batch([('Uptime', '60')])
        if sql == cluster.CLUSTER_TAG + cluster.WSREP_STATUS_SQL:
            if answer.get('status_denied'):
                raise connector.PartialReadError(
                    'ERROR 1227 (42000) at line 1: Access denied: %s' % answer['status_denied'], '')
            return batch(list(answer['status'].items()))
        if sql == cluster.CLUSTER_TAG + cluster.WSREP_MEMBERS_SQL:
            return batch(answer['members'])
        if sql == cluster.CLUSTER_TAG + cluster.PXC_VIEW_SQL:
            return batch(answer['pxc'] or [])
        # Optional catalogs have a statement denial, never a login failure.
        raise connector.PartialReadError('ERROR 1142 (42000) at line 1: SELECT command denied', '')


class ClusterPeersAPITests(GroupCase):
    def setUp(self):
        super(ClusterPeersAPITests, self).setUp()
        self.workspace = types.SimpleNamespace(store=self.store, token='test-token')
        self.configure('galera')

    def configure(self, engine):
        self.names = ['%s-%d' % (engine, index) for index in (1, 2, 3)]
        self.answers = {name + '.example': peer_fixtures.recording('%s-healthy-%s' % (engine, name))
                        for name in self.names}
        self.profiles = [self.save(name, 'G', type='development') for name in self.names]
        self.active = self.profiles[0]
        self.connection = dict(self.request(self.active), group_name='G')
        self.clients = ClusterPeerClients(self.answers)

    @contextlib.contextmanager
    def transport(self):
        with mock.patch.object(connector, 'MySQLConnection', side_effect=self.clients.connect):
            yield self.clients
        self.assertEqual(self.clients.active, 0)
        self.assertTrue(all(conn.closed for conn in self.clients.instances))

    def post(self, payload=None, path=PATH, cancellable=None):
        """Exercise authenticated POST dispatch without an HTTP listener."""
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

    def group_order(self):
        groups = connection_groups.list_groups(self.store.list('profile'))
        return next(group['profile_ids'] for group in groups if group['name'] == 'G')

    def assert_schema(self, result):
        schema = json.loads((ROOT / 'docs/schemas/galera-peers-1.0.json').read_text(encoding='utf-8'))
        validate(result, schema)
        return result

    def test_missing_group_and_outside_group_refuse_before_password_or_client(self):
        other = self.save('outsider', 'H')
        cases = [None, {}, self.request(self.active), dict(self.connection, group_name=''),
                 dict(self.request(other), group_name='G'), dict(self.connection, profile_id='missing'),
                 dict(self.connection, host='unsaved.example')]
        with mock.patch.object(self.store, 'connection_with_saved_password') as password, \
                mock.patch.object(connector, 'MySQLConnection') as client, \
                mock.patch.object(connector, '_run_bounded') as spawn:
            for connection in cases:
                with self.subTest(connection=connection):
                    status, result = self.post({'connection': connection})
                    self.assertEqual(status, 400, result)
                    self.assertIn(REFUSAL, result['error'])
                    with self.assertRaisesRegex(ValueError, '^' + re.escape(REFUSAL) + '$'):
                        ui.api_response(PATH, {'connection': connection}, self.workspace)
        password.assert_not_called()
        client.assert_not_called()
        spawn.assert_not_called()

    def test_real_handler_reports_galera_and_pxc_with_matching_cluster_member_keys(self):
        for engine in ('galera', 'pxc'):
            with self.subTest(engine=engine):
                if engine != 'galera':
                    for profile in self.store.list('profile'):
                        self.store.assign_profile_group([profile['id']], '')
                    self.configure(engine)
                with self.transport(), mock.patch.object(galera_peers, 'read_peers', wraps=galera_peers.read_peers) as peers:
                    status, main = self.post(path='/api/live/cluster')
                    self.assertEqual(status, 200, main)
                    peers.assert_not_called()
                    expected_order = self.group_order()
                    status, result = self.post()
                    self.assertIsNotNone(peers.call_args, result)
                    self.assertIs(peers.call_args[0][5]._galera_bound, True)
                self.assertEqual(status, 200, result)
                self.assert_schema(result)
                self.assertTrue(result['available'])
                self.assertEqual(result['schema'], 'galera-peers-1.0')
                self.assertEqual(result['kind'], engine)
                self.assertEqual(result['active_profile_id'], self.active['id'])
                self.assertEqual([row['profile_id'] for row in result['peers']], expected_order)
                rows = {row['profile_id']: row for row in result['peers']}
                self.assertEqual(rows[self.names[0]]['outcome'], 'skipped_active')
                self.assertEqual([rows[name]['outcome'] for name in self.names[1:]], ['read', 'read'])
                main_keys = {member['uuid']: member['key'] for member in main['members']}
                for row in result['peers']:
                    self.assertEqual(row['member_key'], main_keys[row['node_uuid']])
                self.assertNotIn('test-password', json.dumps(result))

    def test_non_galera_and_unavailable_reports_never_log_in_to_peers(self):
        active = self.answers[self.active['host']]
        for unavailable in ('non_galera', 'denied'):
            with self.subTest(unavailable=unavailable):
                before = copy.deepcopy(active)
                if unavailable == 'non_galera':
                    active['variables'].update(wsrep_on='OFF', wsrep_provider='none')
                else:
                    active['status_denied'] = 'password=test-password'
                self.clients.calls[:] = []
                self.clients.instances[:] = []
                with self.transport(), mock.patch.object(galera_peers, 'read_peers', wraps=galera_peers.read_peers) as peers:
                    status, result = self.post()
                self.assertEqual(status, 200, result)
                self.assert_schema(result)
                self.assertEqual(result['available'], False)
                self.assertEqual(set(result), {'schema', 'available', 'message'})
                self.assertTrue(result['message'])
                self.assertEqual(result['message'],
                                 'This connection has no available Galera or Percona XtraDB Cluster report.')
                self.assertNotIn('test-password', json.dumps(result))
                peers.assert_not_called()
                self.assertEqual({host for host, _, _, _ in self.clients.calls}, {self.active['host']})
                self.assertEqual([conn.host for conn in self.clients.instances], [self.active['host']])
                active.clear()
                active.update(before)

    def test_rotating_active_report_blocks_peers_and_persisted_identity(self):
        original = self.clients.response
        other_uuid = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        def rotating(conn, sql, answer):
            body, marker = evidence_body(sql)
            if marker is not None and cluster.WSREP_MEMBERS_SQL in body:
                answer = copy.deepcopy(answer)
                answer['status']['wsrep_gcomm_uuid'] = other_uuid
            return original(conn, sql, answer)
        self.clients.response = rotating
        with self.transport(), mock.patch.object(galera_peers, 'read_peers', wraps=galera_peers.read_peers) as peers:
            status, result = self.post()
            self.assertEqual(status, 200, result)
            self.assert_schema(result)
            self.assertIs(result['available'], False)
            self.assertEqual(result['message'], cluster._GALERA_UNBOUND_NOTE)
            peers.assert_not_called()
            self.assertEqual({conn.host for conn in self.clients.instances}, {self.active['host']})
            status, main = self.post(path='/api/live/cluster')
        self.assertEqual(status, 200, main)
        self.assertIn(cluster._GALERA_UNBOUND_NOTE, main['notes'])
        self.assertTrue(main['available'])
        self.assertFalse(any(action['enabled'] for member in main['members'] for action in member['actions']))
        self.assertFalse(self.store.get('profile', self.active['id']).get('topology_identity'))

    def test_report_member_lists_uuids_addresses_and_kind_from_client_are_ignored(self):
        forged = {'available': True, 'kind': 'pxc', 'members': [{'key': 'forged', 'uuid': 'forged'}]}
        self.connection['group_generation'] = 'forged-generation'
        with self.transport():
            result = self.read(report=forged, members=forged['members'], uuid='forged',
                               address='outside.example:3306', kind='pxc', group_name='Elsewhere',
                               active_profile_id='outside', peers=[{'profile_id': 'outside'}])
        self.assert_schema(result)
        self.assertEqual(result['kind'], 'galera')
        self.assertEqual([row['profile_id'] for row in result['peers']], self.group_order())
        self.assertNotIn('forged', json.dumps(result))
        self.assertNotIn('outside.example', json.dumps(result))
        self.assertEqual({conn.host for conn in self.clients.instances}, set(self.answers))

    def test_dispatch_race_cannot_reuse_validated_endpoint_or_group_generation(self):
        original = ui._single_flight_read
        for change in ('endpoint', 'group_generation'):
            with self.subTest(change=change):
                current = self.store.get('profile', self.active['id'])
                self.connection = dict(self.request(current), group_name='G')
                def race(*args, **kwargs):
                    if change == 'endpoint':
                        self.store.save('profile', dict(current, host='changed.example'), current['id'],
                                        password='test-password', remember=True)
                    else:
                        self.store.delete_connection_group('G')
                        self.store.save_connection_group('G', self.names)
                    return original(*args, **kwargs)
                with mock.patch.object(ui, '_single_flight_read', side_effect=race), \
                        mock.patch.object(self.store, 'connection_with_saved_password') as password, \
                        mock.patch.object(connector, 'MySQLConnection') as client:
                    status, result = self.post()
                self.assertEqual(status, 400, result)
                password.assert_not_called()
                client.assert_not_called()

    def test_schema_rejects_unknown_outcomes_and_finding_statuses(self):
        self.answers[self.names[1] + '.example']['status']['wsrep_ready'] = 'OFF'
        with self.transport():
            result = self.assert_schema(self.read())
        self.assertTrue(result['findings'])
        invalid = copy.deepcopy(result)
        invalid['peers'][1]['outcome'] = 'connected'
        with self.assertRaises(AssertionError):
            self.assert_schema(invalid)
        invalid = copy.deepcopy(result)
        invalid['findings'][0]['status'] = 'info'
        with self.assertRaises(AssertionError):
            self.assert_schema(invalid)

    def test_sixteen_member_group_uses_at_most_fifteen_peer_logins(self):
        template = self.answers[self.names[1] + '.example']
        for index in range(4, 17):
            name = 'galera-%d' % index
            self.save(name, 'G', type='development')
            self.answers[name + '.example'] = copy.deepcopy(template)
        self.save('outside', 'Other')
        with self.transport(), mock.patch.object(self.store, 'connection_with_saved_password',
                                                wraps=self.store.connection_with_saved_password) as passwords:
            result = self.read()
        self.assert_schema(result)
        self.assertEqual(len(result['peers']), 16)
        peers = [conn for conn in self.clients.instances if conn.host != self.active['host']]
        self.assertEqual(len(peers), 15)
        self.assertEqual(len([host for host, _, _, _ in self.clients.calls if host != self.active['host']]), 15)
        self.assertEqual(len([call for call in passwords.call_args_list
                              if call[0][0]['profile_id'] != self.active['id']]), 15)
        self.assertNotIn('outside.example', [conn.host for conn in self.clients.instances])

    def test_active_consent_revoked_during_read_refuses_without_partial_response(self):
        first, last = [pid for pid in self.group_order() if pid != self.active['id']]
        def revoke(conn, sql):
            if conn.host == first + '.example':
                self.store.assign_profile_group([self.active['id']], '')
        self.clients.after_query = revoke
        with self.transport(), mock.patch.object(galera_peers, 'MAX_CONCURRENCY', 1):
            status, result = self.post()
        self.assertEqual(status, 400, result)
        self.assertNotIn('peers', result)
        self.assertNotIn(last + '.example', [conn.host for conn in self.clients.instances])
        for pid in self.names:
            self.assertNotIn('topology_identity', self.store._profile(pid))

    def test_finished_peer_losing_consent_cannot_publish_its_sample(self):
        first, last = [pid for pid in self.group_order() if pid != self.active['id']]
        self.answers[first + '.example']['status']['wsrep_ready'] = 'OFF'
        def revoke(conn, sql):
            if conn.host == last + '.example':
                self.store.assign_profile_group([first], '')
        self.clients.after_query = revoke
        with self.transport(), mock.patch.object(galera_peers, 'MAX_CONCURRENCY', 1):
            result = self.read()
        self.assert_schema(result)
        removed = next(row for row in result['peers'] if row['profile_id'] == first)
        self.assertEqual(removed['outcome'], 'failed')
        for key in ('member_key', 'node_uuid', 'state', 'read_at', 'last_committed'):
            self.assertIsNone(removed[key], key)
        self.assertTrue(all(value is None for value in removed['metrics'].values()))
        self.assertEqual(removed['findings'], [])
        self.assertNotIn('not_ready', [finding['id'] for finding in result['findings']])
        self.assertNotIn('topology_identity', self.store._profile(first))

    def test_group_revoked_after_pool_exit_refuses_publication(self):
        original = galera_peers.ThreadPoolExecutor
        store, active_id = self.store, self.active['id']
        class RevokingPool(original):
            def __exit__(self, *args):
                result = super(RevokingPool, self).__exit__(*args)
                store.assign_profile_group([active_id], '')
                return result
        with self.transport(), mock.patch.object(galera_peers, 'ThreadPoolExecutor', RevokingPool):
            status, result = self.post()
        self.assertEqual(status, 400, result)
        self.assertNotIn('peers', result)
        for pid in self.names:
            self.assertNotIn('topology_identity', self.store._profile(pid))

    def test_read_is_cancellable_and_not_a_server_refresh_or_write(self):
        self.assertIn(PATH, ui._CANCELLABLE_READ_PATHS)
        self.assertNotIn(PATH, ui._SERVER_VIEW_PATHS)
        self.assertNotIn(PATH, ui._WRITE_PATHS)
        callback = mock.Mock(return_value={'cancel_scope': True})
        self.assertEqual(self.post(cancellable=callback), (200, {'cancel_scope': True}))
        callback.assert_called_once()
        cancel = threading.Event()
        def stop(conn, sql):
            if conn.host != self.active['host']:
                # Single-flight owns a worker cancellation event shared by
                # its pool, separate from an individual HTTP caller's event.
                self.assertIsNotNone(read_cancel.current())
                read_cancel.current().set()
        self.clients.before_query = stop
        with self.transport(), read_cancel.scope(cancel):
            with self.assertRaises(read_cancel.CancelledRead):
                self.read()
        self.assertEqual({host for host, _, _, _ in self.clients.calls}, {self.active['host']})

    def test_read_updates_only_allowed_topology_identity_fields_for_consenting_peers(self):
        outsider = self.save('outsider', 'H', type='development')
        before = {row['id']: row for row in self.store.list('profile')}
        private = {pid: self.store._profile(pid, include_updated=True) for pid in before}
        allowed_keys = {
            'cluster_kind', 'cluster_name', 'wsrep_cluster_uuid', 'wsrep_node_uuid',
            'server_uuid', 'last_state', 'last_role', 'last_seen_at',
            'cluster_recorded_at', 'server_recorded_at', 'recorded_at',
        }
        with self.transport(), \
                mock.patch.object(self.store, 'record_topology_identity', wraps=self.store.record_topology_identity) as record, \
                mock.patch.object(connection_groups, 'finish_read', wraps=connection_groups.finish_read) as finish, \
                mock.patch.object(cluster, 'attach_topology_tiers', wraps=cluster.attach_topology_tiers) as tiers, \
                mock.patch.object(cluster, 'with_actions', wraps=cluster.with_actions) as actions:
            self.assert_schema(self.read())
        for call in (finish, tiers, actions):
            call.assert_not_called()
        self.assertEqual({call[0][0] for call in record.call_args_list}, set(self.names))
        self.assertEqual(record.call_count, len(self.names))
        after_public = {row['id']: row for row in self.store.list('profile')}
        self.assertEqual(set(after_public), set(before))
        self.assertEqual(after_public[outsider['id']], before[outsider['id']])
        self.assertEqual(self.store._profile(outsider['id'], include_updated=True), private[outsider['id']])
        self.assertNotIn('topology_identity', self.store._profile(outsider['id']))
        for pid in self.names:
            pub = dict(after_public[pid])
            priv = dict(self.store._profile(pid, include_updated=True))
            identity = pub.pop('topology_identity')
            self.assertEqual(priv.pop('topology_identity'), identity)
            self.assertEqual(pub, before[pid])
            self.assertEqual(priv, private[pid])
            self.assertLessEqual(set(identity), allowed_keys)
            answer = self.answers[pid + '.example']
            self.assertEqual(identity['cluster_kind'], 'galera')
            self.assertEqual(identity['cluster_name'], answer['variables']['wsrep_cluster_name'])
            self.assertEqual(identity['wsrep_cluster_uuid'], answer['status']['wsrep_cluster_state_uuid'].lower())
            self.assertEqual(identity['wsrep_node_uuid'], answer['status']['wsrep_gcomm_uuid'].lower())
            self.assertEqual(identity['last_state'], 'Synced')
            self.assertEqual(identity['last_role'], 'node')
            self.assertTrue(identity.get('last_seen_at'))
            self.assertNotIn('test-password', json.dumps(identity))

    def test_peer_read_reserves_observations_only_for_queried_members_and_writes_no_extra_rows(self):
        self.store.save('profile', dict(name='no-pw', host='no-pw.example', port=3306, user='dba',
                                        type='development'), 'no-pw', remember=False)
        self.store.assign_profile_group(['no-pw'], 'G')
        outsider = self.save('outsider', 'H', type='development')

        def inspect_store():
            conn = self.store._connect()
            try:
                clock = self.store._topology_clock(conn)
                obs = {row[0] for row in conn.execute('SELECT profile_id FROM topology_observations').fetchall()}
                records = set(conn.execute('SELECT kind, id FROM records').fetchall())
                return clock, obs, records
            finally:
                conn.close()

        # Unavailable / non-Galera active reports reserve no observation and write nothing.
        active_answer = self.answers[self.active['host']]
        saved_active = copy.deepcopy(active_answer)
        active_answer['variables'].update(wsrep_on='OFF', wsrep_provider='none')
        clock_before, obs_before, records_before = inspect_store()
        with self.transport(), \
                mock.patch.object(connection_groups, 'begin_read', wraps=connection_groups.begin_read) as begin, \
                mock.patch.object(self.store, 'begin_topology_observation',
                                  wraps=self.store.begin_topology_observation) as observation, \
                mock.patch.object(self.store, 'save', wraps=self.store.save) as save, \
                mock.patch.object(self.store, 'delete', wraps=self.store.delete) as delete:
            unavailable = self.assert_schema(self.read())
        self.assertIs(unavailable['available'], False)
        for call in (begin, observation, save, delete):
            call.assert_not_called()
        clock_after_unavail, obs_after_unavail, records_after_unavail = inspect_store()
        self.assertEqual(clock_after_unavail['sequence'], clock_before['sequence'])
        self.assertEqual(obs_after_unavail, obs_before)
        self.assertEqual(records_after_unavail, records_before)
        active_answer.clear()
        active_answer.update(saved_active)

        # Healthy peer read reserves one observation per actually queried member
        # only (never for no-pw or outsider) and creates or deletes no records rows.
        with self.transport(), \
                mock.patch.object(connection_groups, 'begin_read', wraps=connection_groups.begin_read) as begin, \
                mock.patch.object(self.store, 'begin_topology_observation',
                                  wraps=self.store.begin_topology_observation) as observation, \
                mock.patch.object(self.store, 'save', wraps=self.store.save) as save, \
                mock.patch.object(self.store, 'delete', wraps=self.store.delete) as delete:
            result = self.assert_schema(self.read())
        self.assertTrue(result['available'])
        self.assertEqual(begin.call_count, len(self.names))
        self.assertEqual({call[0][1]['id'] for call in begin.call_args_list}, set(self.names))
        self.assertEqual(observation.call_count, len(self.names))
        save.assert_not_called()
        delete.assert_not_called()
        clock_after, obs_after, records_after = inspect_store()
        self.assertEqual(clock_after['sequence'], clock_before['sequence'] + len(self.names))
        self.assertEqual(obs_after, set(self.names))
        self.assertEqual(records_after, records_before)
        self.assertNotIn('topology_identity', self.store._profile('no-pw'))
        self.assertNotIn('topology_identity', self.store._profile(outsider['id']))

    def test_saved_secret_reference_rotation_changes_single_flight_snapshot(self):
        keys = []
        original = report.run_single_flight
        def capture(key, settings, work, **kwargs):
            keys.append(key)
            return original(key, settings, work, **kwargs)
        with self.transport(), mock.patch.object(report, 'run_single_flight', side_effect=capture):
            self.read()
            peer = self.store.get('profile', self.names[1])
            # Keep all public profile metadata equal so the secret reference,
            # rather than the timestamp, must distinguish the two snapshots.
            with mock.patch.object(workspace_store, '_now', return_value=peer['updated_at']):
                self.store.save('profile', peer, peer['id'], password='rotated-password', remember=True)
            self.assertEqual(self.store.get('profile', peer['id']), peer)
            self.read()
        self.assertEqual(len(keys), 2)
        self.assertNotEqual(keys[0][3], keys[1][3])
        self.assertNotIn('rotated-password', repr(keys))
        self.assertNotIn('test-password', repr(keys))

    def test_no_cli_subcommand_or_mcp_tool_reaches_peer_or_window_reader(self):
        # The command line and MCP server are gone; the desktop backend and
        # ui.py are the only entry points left, and ui.py routes the peer and
        # window readers through the API. backend.py must not reach them directly.
        for name in ('cli.py', 'workspace_cli.py', 'mcp_server.py'):
            with self.subTest(path=name):
                self.assertFalse((ROOT / 'myflames' / name).exists())
        source = (ROOT / 'myflames/backend.py').read_text(encoding='utf-8')
        self.assertNotRegex(source, r'galera_peers|cluster/peers|\bread_peers\b|'
                                    r'galera_window|cluster/window|\bsample_window\b')
