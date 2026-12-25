"""Group member writes use their own saved login and a reviewed node identity.

These are synthetic clients over the existing cluster fixtures, with the real
store, consent, SQL classification, review tokens, guards and audit code. No
network service is started and no database write is performed.
"""
import copy
import json
import os
import sqlite3
import tempfile
import types
import unittest
from email.message import Message
from unittest import mock

import _cluster_fixtures as F
from myflames import cluster, connection_groups, dbops, reviewed_writes, secret_store, ui
from myflames.connector import ConnectorError
from myflames.workspace_store import ENDPOINT_FIELDS, WorkspaceStore
from test_cluster_actions import Writes
from _reviewed_replay import guarded_packets


class MemberClient(Writes):
    """Model connector consent before each login, including the write login."""
    def check_consent(self):
        guard = getattr(self, '_login_guard', None)
        if guard is not None:
            guard()

    def run(self, sql, extra_flags=None, timeout=None, **kwargs):
        self.check_consent()
        return super().run(sql, extra_flags, timeout, **kwargs)

    def run_write(self, sql, extra_flags=None, timeout=None):
        self.check_consent()
        return super().run_write(sql, extra_flags, timeout)


def mysql_client(index):
    scenario = copy.deepcopy(F.SCENARIOS['gr-8.4-two-members'])
    scenario['variables'].update(server_uuid=F.SERVER_UUIDS[index], hostname='db-%d' % (index + 1),
                                 report_host='db-%d' % (index + 1))
    scenario['tables']['performance_schema.replication_group_members'] = [
        F._gr_member(i, host='db-%d' % (i + 1)) for i in range(3)]
    scenario['tables']['performance_schema.replication_group_member_stats'] = [F._gr_stats(i) for i in range(3)]
    return MemberClient(F.ScenarioConn(scenario))


# Member and overview action families, including concrete ClusterSet targets.
CLUSTER_ACTION_IDS = (
    'switchover', 'stop_member', 'start_member', 'rejoin_instance',
    'switch_to_single_primary', 'switch_to_multi_primary',
    'set_primary_cluster', 'set_primary_cluster:east', 'force_primary_cluster',
    'rejoin_cluster', 'rejoin_cluster:east',
    'desync_node', 'resync_node', 'bootstrap_pc', 'maint_on', 'maint_off',
)


class GroupActionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = mock.patch.dict(os.environ, HOME=self.temp.name, USERPROFILE=self.temp.name,
                                  MYFLAMES_SECRET_BACKEND='vault')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = WorkspaceStore()
        self.workspace = types.SimpleNamespace(store=self.store)
        self.profiles = []
        self.clients = {}
        for index in range(3):
            host = 'db-%d' % (index + 1)
            profile = self.store.save('profile', dict(name='prod-' + host, host=host, port=3306,
                                      user='dba-%d' % (index + 1), group='G', type='development'),
                                      'prof-' + host, password='secret-' + host, remember=True)
            self.store.record_topology_identity(profile['id'], {'server_uuid': F.SERVER_UUIDS[index]})
            self.profiles.append(self.store.get('profile', profile['id']))
            self.clients[host] = mysql_client(index)
        self.active = self.profiles[0]
        self.target = self.profiles[1]
        self.connection = dict({k: self.active.get(k) for k in ENDPOINT_FIELDS},
                               profile_id=self.active['id'], group_name='G', password='active-request-secret')
        report = cluster.read_status(self.clients['db-1'])
        self.member_key = next(m['key'] for m in report['members'] if m['uuid'] == F.SERVER_UUIDS[1])
        self.opened = []

    def api(self, path, payload):
        def factory(**options):
            self.opened.append(dict(options))
            conn = self.clients[options['host']]
            # Older captures predate the action planner's routing projection.
            # Reuse their captured variable rows; missing attribute capacity
            # remains unknown, never synthetic proof of a direct connection.
            if hasattr(conn.conn, 'answers'):
                from myflames.topology_links import _DB_VARS_SQL
                answers = conn.conn.answers
                answers.setdefault(cluster.CLUSTER_TAG + _DB_VARS_SQL,
                                   answers[cluster.CLUSTER_TAG + cluster._preflight_variables_sql()])
            # As in the real connector, action_checks sees the target's SSH.
            conn.ssh_host = options.get('ssh_host')
            return conn
        with mock.patch('myflames.connector.MySQLConnection', side_effect=factory):
            return ui.api_response(path, payload, self.workspace)

    def payload(self, **changes):
        value = dict(connection=self.connection, action='stop_member', member_key=self.member_key,
                     target_profile_id=self.target['id'])
        value.update(changes)
        return value

    def plan(self, **changes):
        return self.api('/api/live/cluster/plan', self.payload(**changes))

    def apply(self, plan, **changes):
        reviewed = dict(plan)
        token = reviewed.pop('review_token')
        payload = self.payload(plan=reviewed, review_token=token, confirmed=True, typed=plan.get('typed_guard'))
        payload.update(changes)
        return self.api('/api/live/cluster/action', payload)

    def records(self):
        return dbops.audit_report(self.store)['records']

    def assert_no_writes(self):
        self.assertFalse(any(c.writes for c in self.clients.values()))

    def pxc_group(self):
        """Three saved members with distinct local identities over PXC recordings."""
        members = F.report('pxc-8.4-healthy')['members']
        self.clients = {}
        profiles = []
        for index, profile in enumerate(self.profiles):
            node = next(m for m in members if m['name'] == 'pxc-%d' % (index + 1))

            def node_read(sql, text, count, node=node, index=index):
                if sql.startswith(cluster.CLUSTER_TAG + 'SHOW GLOBAL VARIABLES WHERE'):
                    return F.set_pairs(text, {'hostname': node['host'], 'report_host': node['host'],
                        'server_uuid': F.SERVER_UUIDS[index], 'wsrep_node_name': node['name'],
                        'wsrep_node_incoming_address': node['address'],
                        # Explicit synthetic addition to the historical recording.
                        'pxc_maint_transition_period': '10'})
                if sql.startswith(cluster.CLUSTER_TAG + 'SHOW GLOBAL STATUS WHERE Variable_name LIKE'):
                    return F.set_pairs(text, {'wsrep_gcomm_uuid': node['uuid']})
                return text

            client = MemberClient(F.recorded('pxc-8.4-healthy', edit=node_read)[0])
            self.clients[node['host']] = client
            self.store.save('profile', dict(profile, host=node['host']), profile['id'],
                            password='secret-db-%d' % (index + 1), remember=True)
            self.store.record_topology_identity(profile['id'], {'wsrep_node_uuid': node['uuid']})
            profiles.append(self.store.get('profile', profile['id']))
            report = cluster.read_status(client)
            self.assertEqual(report['kind'], 'pxc')
            self.assertEqual(next(m['uuid'] for m in report['members'] if m['local']), node['uuid'])
        self.profiles = profiles
        self.active, self.target = profiles[:2]
        self.connection = dict({k: self.active.get(k) for k in ENDPOINT_FIELDS},
                               profile_id=self.active['id'], group_name='G', password='active-request-secret')
        report = cluster.read_status(self.clients[self.active['host']])
        self.assertEqual(len(report['members']), 3)
        return report

    def test_pxc_group_refuses_other_cluster_families_without_recording_identity(self):
        report = self.pxc_group()
        refusal = 'That change is not offered for this member now. Refresh and try again.'
        for action in CLUSTER_ACTION_IDS:
            if action in ('desync_node', 'resync_node', 'bootstrap_pc', 'maint_on', 'maint_off'):
                continue
            for member in report['members']:
                for target in (None, self.active, self.target):
                    with self.subTest(action=action, member=member['name'],
                                      target=target['id'] if target else 'omitted'):
                        payload = dict(connection=self.connection, action=action, member_key=member['key'])
                        if target is not None:
                            payload['target_profile_id'] = target['id']
                        self.opened.clear()
                        with mock.patch.object(self.store, 'record_topology_identity',
                                               wraps=self.store.record_topology_identity) as record:
                            with self.assertRaises(ValueError) as caught:
                                self.api('/api/live/cluster/plan', payload)
                        self.assertEqual(str(caught.exception), refusal)
                        record.assert_not_called()
                        self.assertEqual([o['host'] for o in self.opened],
                                         [(target or self.active)['host']])
                        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
                        self.assert_no_writes()

    def test_pxc_group_routes_review_and_guarded_write_to_the_saved_member(self):
        report = self.pxc_group()
        member = next(row for row in report['members'] if row['name'] == 'pxc-2')
        for action in ('desync_node', 'maint_on'):
            with self.subTest(action=action):
                self.opened.clear()
                client = self.clients[self.target['host']]
                before = len(client.writes)
                plan = self.plan(action=action, member_key=member['key'])
                self.assertEqual(plan['expect']['target']['profile_id'], self.target['id'])
                self.assertEqual(plan['expect']['target']['server_identity'], {'wsrep_node_uuid': member['uuid']})
                self.assertEqual(plan['expect']['server']['server_uuid'], F.SERVER_UUIDS[1])
                self.assertEqual(plan['expect']['server']['wsrep_gcomm_uuid'], member['uuid'])
                result = self.apply(plan, action=action, member_key=member['key'])
                self.assertEqual(result['status'], 'done', result)
                self.assertEqual([options['host'] for options in self.opened], [self.target['host']] * 2)
                self.assertEqual([options['password'] for options in self.opened], ['secret-db-2'] * 2)
                self.assertEqual(self.clients[self.active['host']].writes, [])
                self.assertEqual(len(client.writes), before + 1)
                packet = guarded_packets(client.writes[-1])[0]
                self.assertEqual(packet[0], plan['session_guard'][0])
                self.assertIn(F.SERVER_UUIDS[1], packet[0])
                self.assertIn(member['uuid'], packet[0])
                record = next(row for row in self.records() if row['id'] == result['audit_id'])
                self.assertEqual((record['status'], record['connection']['profile_id']), ('ok', self.target['id']))
                self.assertEqual(record['target']['target'], plan['expect']['target'])

    def test_pxc_group_wrong_target_refuses_review_without_identity_recording(self):
        report = self.pxc_group()
        member = next(row for row in report['members'] if row['name'] == 'pxc-2')
        with mock.patch.object(self.store, 'record_topology_identity',
                               wraps=self.store.record_topology_identity) as record:
            with self.assertRaisesRegex(ValueError, 'it reports a different server'):
                self.plan(action='desync_node', member_key=member['key'], target_profile_id=self.active['id'])
        record.assert_not_called()
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assert_no_writes()

    def test_pxc_group_target_read_only_refuses_before_login(self):
        report = self.pxc_group()
        member = next(row for row in report['members'] if row['name'] == 'pxc-2')
        plan = self.plan(action='maint_on', member_key=member['key'])
        self.store.set_profile_safety(self.target['id'], read_only=True)
        self.opened.clear()
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            result = self.apply(plan, action='maint_on', member_key=member['key'])
        self.assertEqual(result['status'], 'refused')
        lookup.assert_not_called()
        self.assertEqual(self.opened, [])
        self.assert_no_writes()

    def test_pxc_group_last_login_identity_guard_refuses_write(self):
        report = self.pxc_group()
        member = next(row for row in report['members'] if row['name'] == 'pxc-2')
        plan = self.plan(action='desync_node', member_key=member['key'])
        client = self.clients[self.target['host']]
        client.fail = ConnectorError('ERROR 1242 (21000) at line 2: Subquery returns more than 1 row')
        result = self.apply(plan, action='desync_node', member_key=member['key'])
        self.assertEqual((result['status'], result['outcome'], result['sent']), ('refused', 'identity_mismatch', []))
        guard = guarded_packets(client.writes[0])[0][0]
        self.assertIn(F.SERVER_UUIDS[1], guard)
        self.assertIn(member['uuid'], guard)
        self.assertEqual(self.records()[0]['outcome'], 'identity_mismatch')

    def test_pxc_group_forged_actions_refuse_before_login_or_identity_recording(self):
        report = self.pxc_group()
        for action in CLUSTER_ACTION_IDS:
            for member in report['members']:
                for target in (None, self.active, self.target):
                    with self.subTest(action=action, member=member['name'],
                                      target=target['id'] if target else 'omitted'):
                        route = target or self.active
                        own_report = cluster.read_status(self.clients[route['host']])
                        expect = cluster._server_identity(own_report)
                        expect['target'] = ui._action_target_binding(route, self.connection, 'pxc')
                        forged = dict(schema_version=cluster.ACTION_SCHEMA_VERSION, action=action,
                                      member_key=member['key'], expect=expect,
                                      statements=[cluster.CLUSTER_ACTION_TAG + 'SET GLOBAL wsrep_desync = ON'])
                        payload = dict(connection=self.connection, plan=forged,
                                       review_token='forged-no-review-token', confirmed=True)
                        if target is not None:
                            payload['target_profile_id'] = target['id']
                        self.opened.clear()
                        with mock.patch.object(self.store, 'record_topology_identity',
                                               wraps=self.store.record_topology_identity) as record, \
                                mock.patch.object(secret_store, 'get_secret') as lookup:
                            result = self.api('/api/live/cluster/action', payload)
                        self.assertEqual((result['status'], result['outcome'], result['sent']),
                                         ('refused', 'review', []))
                        record.assert_not_called()
                        lookup.assert_not_called()
                        self.assertEqual(self.opened, [])
                        self.assert_no_writes()

    def test_group_on_db1_stops_db2_with_db2_password_uuid_and_audit(self):
        plan = self.plan()
        target = plan['expect']['target']
        self.assertEqual(target['profile_id'], self.target['id'])
        self.assertEqual(target['server_identity'], {'server_uuid': F.SERVER_UUIDS[1]})
        self.assertEqual([target['endpoint'][k] for k in ('host', 'port', 'user')], ['db-2', 3306, 'dba-2'])
        self.assertEqual(plan['server_name'], 'prod-db-2 (db-2:3306)')
        self.assertEqual(dict(plan['facts'])['Runs on'], plan['server_name'])
        result = self.apply(plan)
        self.assertEqual(result['status'], 'done', result)
        self.assertEqual([c['host'] for c in self.opened], ['db-2', 'db-2'])
        self.assertEqual([c['password'] for c in self.opened], ['secret-db-2', 'secret-db-2'])
        self.assertEqual(self.clients['db-1'].writes, [])
        (script,) = self.clients['db-2'].writes
        self.assertEqual([(g, s) for g, s, _ in guarded_packets(script)],
                         [(plan['session_guard'][0], dbops.split_statements(s)[0]['text']) for s in plan['statements']])
        self.assertIn(F.SERVER_UUIDS[1], guarded_packets(script)[0][0])
        self.assertNotIn(F.SERVER_UUIDS[0], guarded_packets(script)[0][0])
        (record,) = self.records()
        self.assertEqual((record['connection']['profile_id'], record['connection']['profile_name'],
                          record['connection']['host']), ('prof-db-2', 'prod-db-2', 'db-2'))
        self.assertEqual(record['target']['target'], target)
        self.assertNotIn('secret-db-', json.dumps(record))

    def test_action_endpoint_has_the_group_route(self):
        self.assertIn('/api/live/cluster/action', ui._WRITE_PATHS)
        result = self.apply(self.plan())
        self.assertEqual(result['status'], 'done')
        self.assertEqual([c['host'] for c in self.opened], ['db-2', 'db-2'])

    def test_apply_endpoint_is_unknown_and_post_is_refused(self):
        self.assertNotIn('/api/live/cluster/apply', ui._ACTION_PATHS)
        # Exercise the real POST allowlist and authentication without a listener.
        server = types.SimpleNamespace(origin='http://127.0.0.1:8765', token='test-token',
                                       cookie_name='myflames_test', session_secret='test-secret')
        body = json.dumps(self.payload()).encode('utf-8')
        for path in ('/api/live/cluster/apply', '/api/unknown'):
            with self.subTest(path=path):
                handler = object.__new__(ui.WorkspaceHandler)
                handler.path, handler.command, handler.server = path, 'POST', server
                handler.headers = Message()
                for key, value in {'Host': '127.0.0.1:8765', 'Origin': server.origin,
                                   'Cookie': 'myflames_test=test-secret', 'X-Myflames-Token': server.token,
                                   'Content-Type': 'application/json', 'Content-Length': str(len(body))}.items():
                    handler.headers[key] = value
                handler._read_body = mock.Mock(return_value=body)
                handler._send = mock.Mock()
                with mock.patch.object(ui, 'api_response') as dispatch:
                    handler.do_POST()
                handler._send.assert_called_once_with(404, {'error': 'Not found.'})
                handler._read_body.assert_not_called()
                dispatch.assert_not_called()

    def test_f2_wrong_backend_on_plan_refuses_without_a_token(self):
        self.clients['db-2'] = mysql_client(2)
        with self.assertRaisesRegex(ValueError, 'it reports a different server'):
            self.plan()
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assert_no_writes()

    def test_f2_same_hostname_and_port_with_wrong_uuid_cannot_authorize_member(self):
        wrong = mysql_client(2)
        wrong.conn.scenario['variables'].update(hostname='db-2', report_host='db-2')
        self.clients['db-2'] = wrong
        with self.assertRaises(ValueError):
            self.plan()
        self.assert_no_writes()

    def test_f2_backend_flips_after_plan_refuses_without_a_write(self):
        plan = self.plan()
        self.clients['db-2'] = mysql_client(2)
        result = self.apply(plan)
        self.assertEqual((result['status'], result['sent']), ('refused', []))
        self.assert_no_writes()

    def test_f2_last_login_flip_is_refused_by_the_reviewed_uuid_guard(self):
        plan = self.plan()
        self.clients['db-2'].fail = ConnectorError('ERROR 1242 (21000) at line 2: Subquery returns more than 1 row')
        result = self.apply(plan)
        self.assertEqual((result['status'], result['outcome'], result['sent']), ('refused', 'identity_mismatch', []))
        self.assertIn(F.SERVER_UUIDS[1], guarded_packets(self.clients['db-2'].writes[0])[0][0])
        self.assertEqual(self.records()[0]['outcome'], 'identity_mismatch')

    def test_f2_member_local_flag_does_not_replace_own_server_uuid(self):
        report = cluster.read_status(self.clients['db-2'])
        report['server']['server_uuid'] = F.SERVER_UUIDS[2]
        with mock.patch.object(cluster, 'read_status', return_value=report), self.assertRaises(ValueError):
            self.plan()
        self.assert_no_writes()

    def test_unconfirmed_address_match_reviews_records_and_writes_only_the_proven_member(self):
        self.store.record_topology_identity(self.target['id'], {'server_uuid': None})
        before = self.store.get('profile', self.target['id'])
        report = cluster.read_status(self.clients['db-1'])
        checks = dict(group_profiles=self.store.list('profile'), current_profile=self.active, group_name='G')
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            action = next(a for a in cluster.available_actions(report, self.member_key, checks)
                          if a['id'] == 'stop_member')
        lookup.assert_not_called()
        self.assertEqual(self.opened, [])
        self.assertTrue(action['enabled'], action)
        self.assertEqual(action['target']['profile_id'], self.target['id'])
        self.assertIs(action['target']['confirm'], True)
        self.assertEqual(action['target']['note'], 'Review checks that prod-db-2 (db-2:3306) is this member.')
        with mock.patch.object(self.store, 'record_topology_identity', wraps=self.store.record_topology_identity) as record:
            plan = self.plan(target_profile_id=action['target']['profile_id'])
        record.assert_called_once_with(self.target['id'], {'server_uuid': F.SERVER_UUIDS[1]},
                                       expected=before, observation=mock.ANY, active=self.active,
                                       require_password=True, refuse_conflicts=True)
        self.assertIsNotNone(record.call_args[1]['observation'])
        self.assertEqual(self.store.get('profile', self.target['id'])['topology_identity']['server_uuid'],
                         F.SERVER_UUIDS[1])
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 1)
        self.assertEqual(plan['expect']['target']['server_identity'], {'server_uuid': F.SERVER_UUIDS[1]})
        self.assertEqual(self.apply(plan)['status'], 'done')
        self.assertEqual([c['host'] for c in self.opened], ['db-2', 'db-2'])
        self.assertEqual([c['password'] for c in self.opened], ['secret-db-2', 'secret-db-2'])
        self.assertEqual(self.clients['db-1'].writes, [])
        self.assertEqual(self.clients['db-3'].writes, [])
        (script,) = self.clients['db-2'].writes
        self.assertIn(F.SERVER_UUIDS[1], guarded_packets(script)[0][0])
        self.assertNotIn(F.SERVER_UUIDS[0], guarded_packets(script)[0][0])
        self.assertEqual([(g, s) for g, s, _ in guarded_packets(script)],
                         [(plan['session_guard'][0], dbops.split_statements(s)[0]['text']) for s in plan['statements']])

    def test_address_suggestions_use_topology_endpoint_normalization_and_loopback_scope(self):
        report = cluster.read_status(self.clients['db-1'])
        member = next(m for m in report['members'] if m['key'] == self.member_key)
        for host, port, saved_host, saved_port, observer, ssh, matches in (
                (' DB-2 ', 3306, 'db-2', '3306', 'db-1', None, True),
                ('[2001:DB8::2]', 3306, '2001:db8::2', 3306, 'db-1', None, True),
                ('db-2', 3307, 'db-2', 3306, 'db-1', None, False),
                ('db-2', 3306, 'db-20', 3306, 'db-1', None, False),
                ('localhost', 3306, '127.0.0.1', 3306, '127.0.0.1', None, True),
                ('localhost', 3306, 'localhost', 3306, 'db-1', None, False),
                ('localhost', 3306, 'localhost', 3306, '127.0.0.1', 'bastion', False)):
            with self.subTest(host=host, port=port, saved_host=saved_host, observer=observer, ssh=ssh):
                member.update(host=host, port=port)
                profile = dict(self.target, host=saved_host, port=saved_port, ssh_host=ssh, topology_identity={})
                checks = dict(group_profiles=[profile], current_profile=dict(self.active, host=observer), group_name='G')
                action = next(a for a in cluster.available_actions(report, self.member_key, checks)
                              if a['id'] == 'stop_member')
                self.assertEqual(action['enabled'], matches, action)
                self.assertEqual(action['target']['profile_id'], profile['id'] if matches else None)
                if matches:
                    self.assertIs(action['target']['confirm'], True)

    def test_unconfirmed_address_requires_current_membership_and_a_saved_password(self):
        report = cluster.read_status(self.clients['db-1'])
        for changes in ({'group': 'H'}, {'remember_password': False}):
            with self.subTest(changes=changes):
                profile = dict(self.target, topology_identity={}, **changes)
                checks = dict(group_profiles=[profile], current_profile=self.active, group_name='G')
                action = next(a for a in cluster.available_actions(report, self.member_key, checks)
                              if a['id'] == 'stop_member')
                self.assertFalse(action['enabled'])
                self.assertIsNone(action['target']['profile_id'])

    def test_unconfirmed_address_reaching_another_server_records_nothing_and_issues_no_token(self):
        self.store.record_topology_identity(self.target['id'], {'server_uuid': None})
        before = self.store.get('profile', self.target['id'])
        self.clients['db-2'] = mysql_client(2)
        with mock.patch.object(self.store, 'record_topology_identity') as record:
            with self.assertRaises(ValueError) as error:
                self.plan()
        self.assertEqual(str(error.exception),
                         'prod-db-2 (db-2:3306) does not reach db-2: it reports a different server.')
        record.assert_not_called()
        self.assertEqual(self.store.get('profile', self.target['id']), before)
        self.assertEqual(self.records(), [])
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assert_no_writes()

    def test_duplicate_address_matches_disable_review_with_both_saved_names(self):
        report = cluster.read_status(self.clients['db-1'])
        target = dict(self.target, topology_identity={})
        duplicate = dict(self.profiles[2], host=' DB-2 ', topology_identity={})
        for profiles in ([duplicate, target, self.active], [self.active, target, duplicate],
                         [target, dict(duplicate, remember_password=False), self.active]):
            with self.subTest(profiles=[p['id'] for p in profiles]):
                checks = dict(group_profiles=profiles, current_profile=self.active, group_name='G')
                action = next(a for a in cluster.available_actions(report, self.member_key, checks)
                              if a['id'] == 'stop_member')
                self.assertEqual((action['enabled'], action['target']['profile_id']), (False, None))
                self.assertEqual(action['why_not'], "prod-db-2 and prod-db-3 both use this member's address.")
                self.assertEqual(action['fix'],
                                 'Keep one saved connection for this member in the topology, or correct their addresses.')
                self.assertIsNone(cluster._member_profile(report, next(m for m in report['members']
                                                    if m['key'] == self.member_key), checks))
                with self.assertRaisesRegex(ValueError, "both use this member's address"):
                    cluster.plan_action(report, 'stop_member', self.member_key, checks)
        self.assertEqual(self.opened, [])

    def test_stored_identity_wins_over_a_different_address_match(self):
        report = cluster.read_status(self.clients['db-1'])
        confirmed = dict(self.target, host='private-db-2')
        suggested = dict(self.profiles[2], host='db-2', topology_identity={})
        for profiles in ([suggested, confirmed, self.active], [self.active, confirmed, suggested]):
            checks = dict(group_profiles=profiles, current_profile=self.active, group_name='G')
            action = next(a for a in cluster.available_actions(report, self.member_key, checks)
                          if a['id'] == 'stop_member')
            self.assertTrue(action['enabled'], action)
            self.assertEqual(action['target']['profile_id'], confirmed['id'])
            self.assertNotIn('confirm', action['target'])
            self.assertNotIn('note', action['target'])
            # Missing credentials on the proven route cannot promote the address.
            confirmed['remember_password'] = False
            action = next(a for a in cluster.available_actions(report, self.member_key, checks)
                          if a['id'] == 'stop_member')
            self.assertFalse(action['enabled'])
            self.assertIsNone(action['target']['profile_id'])
            self.assertEqual(action['why_not'], 'The saved connection prod-db-2 has no saved password.')
            self.assertEqual(action['fix'], 'Save its password before reviewing a cluster action.')
            confirmed['remember_password'] = True

    def test_no_identity_or_address_match_names_unconfirmed_connections_without_refresh_advice(self):
        report = cluster.read_status(self.clients['db-1'])
        member = next(m for m in report['members'] if m['key'] == self.member_key)
        member.update(name='mf-ic-2', host='mf-ic-2', address='mf-ic-2:3306')
        profiles = [dict(p, name='cluster-ic-%d' % (index + 1), host='127.0.0.1', port=34301 + index,
                         topology_identity={}) for index, p in enumerate(self.profiles)]
        checks = dict(group_profiles=list(reversed(profiles)), current_profile=profiles[0], group_name='G')
        # Tier probes do not log in to cluster endpoints. Their failure or
        # absence cannot imply that Refresh would confirm this member.
        for reads in ([], [dict(id=self.target['id'], outcome='failed', message='Access denied: SELECT secret')],
                      [dict(id=p['id'], outcome='read', message='') for p in profiles]):
            with self.subTest(reads=reads):
                report['connection_group'] = {'read': reads}
                action = next(a for a in cluster.available_actions(report, member['key'], checks)
                              if a['id'] == 'stop_member')
                self.assertEqual((action['enabled'], action['target']['profile_id']), (False, None))
                self.assertEqual(action['why_not'], 'No saved connection in this topology is confirmed as mf-ic-2 yet.')
                self.assertEqual(action['fix'], 'Open the one that reaches mf-ic-2 (cluster-ic-2 or cluster-ic-3) '
                                 'on its own and open Topology once to confirm it.')
                with self.assertRaises(cluster.ActionUnavailable) as caught:
                    cluster.plan_action(report, 'stop_member', member['key'], checks)
                self.assertEqual(str(caught.exception), action['why_not'] + ' ' + action['fix'])
        self.assertEqual(self.opened, [])
        self.assert_no_writes()

    def test_unconfirmed_choices_include_unknown_and_unrelated_identities_only_in_this_group(self):
        report = cluster.read_status(self.clients['db-1'])
        unrelated_uuid = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        for identity in ({}, {'server_uuid': None}, {'server_uuid': unrelated_uuid},
                         {'wsrep_node_uuid': F.SERVER_UUIDS[1]}):
            with self.subTest(identity=identity):
                profile = dict(self.target, name='', host='127.0.0.1', port=34302,
                               topology_identity=identity, remember_password=False)
                outside = dict(profile, id='outside', name='outside-group', group='H')
                checks = dict(group_profiles=[None, {}, outside, self.profiles[2], profile, profile, self.active],
                              current_profile=self.active, group_name='G')
                action = next(a for a in cluster.available_actions(report, self.member_key, checks)
                              if a['id'] == 'stop_member')
                self.assertEqual((action['enabled'], action['target']['profile_id']), (False, None))
                self.assertEqual(action['why_not'], 'No saved connection in this topology is confirmed as db-2 yet.')
                self.assertEqual(action['fix'], 'Open the one that reaches db-2 (prof-db-2) on its own '
                                 'and open Topology once to confirm it.')

    def test_unconfirmed_choices_show_at_most_three_saved_names_in_sorted_order(self):
        report = cluster.read_status(self.clients['db-1'])
        profiles = [dict(self.target, id='choice-%d' % index, name='saved-%d' % index,
                         host='127.0.0.1', port=34302 + index, topology_identity={}) for index in range(5)]
        for count, choices in ((1, 'saved-0'), (2, 'saved-0 or saved-1'),
                               (3, 'saved-0 or saved-1 or saved-2'),
                               (4, 'saved-0 or saved-1 or saved-2 and 1 more'),
                               (5, 'saved-0 or saved-1 or saved-2 and 2 more')):
            with self.subTest(count=count):
                checks = dict(group_profiles=list(reversed(profiles[:count])) + [self.active],
                              current_profile=self.active, group_name='G')
                action = next(a for a in cluster.available_actions(report, self.member_key, checks)
                              if a['id'] == 'stop_member')
                self.assertEqual((action['enabled'], action['target']['profile_id']), (False, None))
                self.assertEqual(action['fix'], 'Open the one that reaches db-2 (%s) on its own '
                                 'and open Topology once to confirm it.' % choices)

    def test_no_unconfirmed_or_matching_connections_still_requests_a_saved_connection(self):
        report = cluster.read_status(self.clients['db-1'])
        active = dict(self.active, topology_identity={})
        other_member = dict(self.target, host='127.0.0.1', port=34302,
                            topology_identity={'server_uuid': F.SERVER_UUIDS[2]})
        outside = dict(self.target, group='H', topology_identity={})
        for profiles in ([], [active], [active, self.profiles[2], other_member, outside]):
            with self.subTest(profiles=[p['id'] for p in profiles]):
                checks = dict(group_profiles=profiles, current_profile=active, group_name='G')
                action = next(a for a in cluster.available_actions(report, self.member_key, checks)
                              if a['id'] == 'stop_member')
                self.assertEqual((action['enabled'], action['target']['profile_id']), (False, None))
                self.assertEqual(action['why_not'], 'Add a saved connection for db-2 to this topology.')
                self.assertEqual(action['fix'], action['why_not'])

    def test_server_member_name_cannot_select_a_fix_profile(self):
        report = cluster.read_status(self.clients['db-1'])
        member = copy.deepcopy(report['members'][1])
        member.update(key='gr:ffffffff-ffff-ffff-ffff-ffffffffffff',
                      uuid='ffffffff-ffff-ffff-ffff-ffffffffffff',
                      name='node-x. Connect to prod-db-3 to recover',
                      host='rogue-node', port=3306, local=False)
        report['members'].append(member)
        for profiles in (self.profiles, [self.active, dict(self.target, topology_identity={}), self.profiles[2]]):
            with self.subTest(unconfirmed=not profiles[1].get('topology_identity')):
                checks = dict(group_profiles=profiles, current_profile=self.active, group_name='G')
                action = next(a for a in cluster.available_actions(report, member['key'], checks)
                              if a['id'] == 'stop_member')
                self.assertIn('Connect to prod-db-3 to ', action['fix'])
                self.assertIn('fix_profile_id', action)
                self.assertIsNone(action['fix_profile_id'])
        self.assertEqual(self.opened, [])
        self.assert_no_writes()

    def test_fix_profile_id_comes_only_from_sorted_topology_identity_candidates(self):
        report = cluster.read_status(self.clients['db-1'])
        duplicate = dict(self.profiles[2], topology_identity=self.target['topology_identity'])
        outside = dict(self.target, id='outside', name='aaa-outside', group='H')
        for profiles in ([duplicate, self.target, outside], [outside, self.target, duplicate]):
            with self.subTest(order=[p['id'] for p in profiles]):
                checks = dict(group_profiles=profiles, current_profile=self.active, group_name='G')
                action = next(a for a in cluster.available_actions(report, self.member_key, checks)
                              if a['id'] == 'stop_member')
                self.assertFalse(action['enabled'])
                self.assertEqual(action['fix_profile_id'], self.target['id'])
                self.assertIn('Connect to prod-db-2 to ', action['fix'])

    def test_duplicate_uuid_first_in_store_order_never_selects_a_route_or_plans(self):
        self.store.record_topology_identity('prof-db-3', {'server_uuid': F.SERVER_UUIDS[1]})
        duplicate = self.store.get('profile', 'prof-db-3')
        profiles = [duplicate, self.target, self.active]
        reason = 'prod-db-2 and prod-db-3 both reach this member.'
        fix = ('A MySQL Router or ProxySQL connection reaches whichever server is primary. '
               'Connect to prod-db-2 to act on this member, or keep only one of them in the topology.')
        report = cluster.read_status(self.clients['db-1'])
        checks = dict(group_profiles=profiles, current_profile=self.active, group_name='G')
        member = next(m for m in report['members'] if m['key'] == self.member_key)
        self.assertIsNone(cluster._member_profile(report, member, checks))
        action = next(a for a in cluster.available_actions(report, self.member_key, checks) if a['id'] == 'stop_member')
        self.assertEqual((action['enabled'], action['target']['profile_id']), (False, None))
        self.assertEqual((action['why_not'], action['fix']), (reason, fix))
        with self.assertRaisesRegex(ValueError, reason):
            cluster.plan_action(report, 'stop_member', self.member_key, checks)
        # The HTTP planner reads the target directly, but must retain the same
        # ambiguity refusal even though that fresh report marks it local.
        original = self.store.list
        with mock.patch.object(self.store, 'list', side_effect=lambda kind: profiles if kind == 'profile' else original(kind)):
            with self.assertRaisesRegex(ValueError, reason):
                self.plan()
        self.assert_no_writes()
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)

    def test_direct_and_router_identity_claims_fail_closed_and_name_both_without_blame(self):
        report = cluster.read_status(self.clients['db-1'])
        direct = dict(self.target, name='cluster-ic-1')
        router = dict(self.profiles[2], name='cluster-ic-router-rw', host='127.0.0.1', port=6446,
                      topology_identity=self.target['topology_identity'])
        extra = dict(router, id='extra', name='cluster-ic-router-other')
        for profiles, names, quantifier in (
                ([router, direct, self.active], 'cluster-ic-1 and cluster-ic-router-rw', 'both'),
                ([self.active, direct, router], 'cluster-ic-1 and cluster-ic-router-rw', 'both'),
                ([dict(router, remember_password=False), direct], 'cluster-ic-1 and cluster-ic-router-rw', 'both'),
                ([router, dict(direct, remember_password=False)], 'cluster-ic-1 and cluster-ic-router-rw', 'both'),
                ([router, extra, direct], 'cluster-ic-1 and cluster-ic-router-other and cluster-ic-router-rw', 'all')):
            with self.subTest(names=names, profiles=[p['id'] for p in profiles]):
                checks = dict(group_profiles=profiles, current_profile=self.active, group_name='G')
                action = next(a for a in cluster.available_actions(report, self.member_key, checks)
                              if a['id'] == 'stop_member')
                self.assertEqual((action['enabled'], action['target']['profile_id']), (False, None))
                self.assertEqual(action['why_not'], '%s %s reach this member.' % (names, quantifier))
                self.assertEqual(action['fix'], 'A MySQL Router or ProxySQL connection reaches whichever server '
                                 'is primary. Connect to cluster-ic-1 to act on this member, or keep only one '
                                 'of them in the topology.')
                with self.assertRaises(cluster.ActionUnavailable) as caught:
                    cluster.plan_action(report, 'stop_member', self.member_key, checks)
                self.assertEqual(str(caught.exception), action['why_not'] + ' ' + action['fix'])
        self.assertEqual(self.opened, [])
        self.assert_no_writes()

    def test_duplicate_uuid_added_after_review_refuses_before_secret_lookup(self):
        plan = self.plan()
        self.store.record_topology_identity('prof-db-3', {'server_uuid': F.SERVER_UUIDS[1]})
        self.opened.clear()
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            result = self.apply(plan)
        self.assertEqual((result['status'], result['sent']), ('refused', []))
        self.assertIn('prod-db-2 and prod-db-3 both reach this member.', result['message'])
        self.assertIn('Connect to prod-db-2 to act on this member, or keep only one of them in the topology.',
                      result['message'])
        lookup.assert_not_called()
        self.assertEqual(self.opened, [])
        self.assert_no_writes()

    def test_restarted_galera_node_offers_review_to_confirm_its_saved_address(self):
        report = cluster.read_status(MemberClient(F.conn('galera-11.8-healthy')))
        member = next(m for m in report['members'] if not m['local'])
        member.update(host='db-2', port=3306, address='db-2:3306')
        # A stale gcomm UUID cannot prove identity after a node restart.
        profile = dict(self.target, topology_identity={'wsrep_node_uuid': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'})
        checks = dict(group_profiles=[profile], current_profile=self.active, group_name='G')
        action = next(a for a in cluster.available_actions(report, member['key'], checks)
                      if a['id'] == 'desync_node')
        self.assertTrue(action['enabled'], action)
        self.assertEqual(action['target']['profile_id'], profile['id'])
        self.assertIs(action['target']['confirm'], True)
        self.assertEqual(action['target']['note'], 'Review checks that prod-db-2 (db-2:3306) is this member.')
        # A catalog suggestion cannot itself produce a write plan on db-1.
        with self.assertRaises(ValueError):
            cluster.plan_action(report, 'desync_node', member['key'], checks)
        checks['group_profiles'] = []
        action = next(a for a in cluster.available_actions(report, member['key'], checks)
                      if a['id'] == 'desync_node')
        self.assertEqual((action['enabled'], action['target']['profile_id']), (False, None))
        self.assertEqual(action['why_not'], 'Add a saved connection for %s to this topology.' % member['name'])
        self.assertEqual(action['fix'], action['why_not'])

    def test_catalog_cannot_use_another_group_or_an_unsaved_password(self):
        report = cluster.read_status(self.clients['db-1'])
        for change in ({'group': 'H'}, {'remember_password': False}):
            profiles = [dict(p, **change) if p['id'] == self.target['id'] else p for p in self.profiles]
            action = next(a for a in cluster.available_actions(report, self.member_key,
                          dict(group_profiles=profiles, group_name='G', current_profile=self.active))
                          if a['id'] == 'stop_member')
            self.assertFalse(action['enabled'])
            self.assertIsNone(action['target']['profile_id'])

    def test_f6_endpoint_edit_refuses_before_any_password_or_connection(self):
        plan = self.plan()
        ui.api_response('/api/profiles/save', {'id': self.target['id'],
                         'value': dict(self.target, host='changed-db-2'), 'password': 'secret-new-endpoint'}, self.workspace)
        self.opened.clear()
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            result = self.apply(plan)
        self.assertEqual((result['status'], result['sent']), ('refused', []))
        self.assertEqual(self.opened, [])
        lookup.assert_not_called()
        self.assert_no_writes()

    def test_f6_every_stored_endpoint_field_and_identity_is_bound(self):
        plan = self.plan()
        binding = plan['expect']['target']
        for key, value in [('host', 'changed'), ('port', 3307), ('user', 'other'), ('ssl_mode', 'REQUIRED'),
                            ('ssl_ca', '/different.pem'), ('ssh_host', 'bastion'), ('ssh_user', 'other'),
                            ('ssh_port', 2222), ('name', 'different-name')]:
            changed = dict(self.target, **{key: value})
            self.assertNotEqual(ui._action_target_binding(changed, self.connection), binding, key)
        self.store.record_topology_identity(self.target['id'], {'server_uuid': F.SERVER_UUIDS[2]})
        self.opened.clear()
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            result = self.apply(plan)
        self.assertEqual(result['status'], 'refused')
        lookup.assert_not_called()
        self.assertEqual(self.opened, [])

    def test_f6_replaying_for_another_profile_or_group_sends_nothing(self):
        plan = self.plan()
        self.opened.clear()
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            result = self.apply(plan, target_profile_id='prof-db-3')
        self.assertEqual(result['status'], 'refused')
        lookup.assert_not_called()
        self.assertEqual(self.opened, [])
        self.assert_no_writes()
        self.store.save_connection_group('H', [p['id'] for p in self.profiles], previous_name='G')
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            result = self.apply(plan, connection=dict(self.connection, group_name='H'))
        self.assertEqual(result['status'], 'refused')
        lookup.assert_not_called()

    def test_plan_records_a_previously_unknown_target_identity_before_issuing_token(self):
        self.store.record_topology_identity(self.target['id'], {'server_uuid': None})
        plan = self.plan()
        stored = self.store.get('profile', self.target['id'])
        self.assertEqual(stored['topology_identity']['server_uuid'], F.SERVER_UUIDS[1])
        self.assertEqual(plan['expect']['target'], ui._action_target_binding(stored, self.connection))
        self.assertEqual(self.apply(plan)['status'], 'done')

    def routing_attributes(self, routers):
        """Supply this session's Router attributes through the real SQL reader."""
        client = self.clients['db-2'].conn
        client.scenario['variables'].update(performance_schema='ON',
                                           performance_schema_session_connect_attrs_size='512')
        answer = client._answer

        def with_attributes(sql):
            if sql.startswith('SELECT COUNT(*), COALESCE(SUM(ATTR_NAME IN'):
                return '4\t%d\n' % routers
            return answer(sql)

        patcher = mock.patch.object(client, '_answer', side_effect=with_attributes)
        patcher.start()
        self.addCleanup(patcher.stop)

    def routing_for_host(self, host, state):
        """Change routing evidence between review and apply on the same endpoint."""
        client = self.clients[host].conn
        client.scenario['variables'].update(performance_schema='ON',
                                           performance_schema_session_connect_attrs_size='512')
        answer = client._answer

        def with_attributes(sql):
            if sql.startswith('SELECT COUNT(*), COALESCE(SUM(ATTR_NAME IN'):
                if state.get('error'):
                    raise ConnectorError('attribute query failed')
                return state.get('raw', '4\t%d\n' % state['routers'])
            return answer(sql)

        patcher = mock.patch.object(client, '_answer', side_effect=with_attributes)
        patcher.start()
        self.addCleanup(patcher.stop)

    def single_payload(self):
        profile = self.store.save('profile', dict(name='standalone', host='db-1', port=3306,
                                  user='dba-1', type='development'), 'standalone',
                                  password='secret', remember=True)
        connection = dict({k: profile.get(k) for k in ENDPOINT_FIELDS},
                          profile_id=profile['id'], password='secret')
        report = cluster.read_status(self.clients['db-1'])
        member = next(m for m in report['members'] if m['local'])
        return dict(connection=connection, action='stop_member', member_key=member['key'])

    def test_review_binds_router_guard_only_with_readable_attribute_storage(self):
        state = {'routers': 0}
        self.routing_for_host('db-2', state)
        variables = self.clients['db-2'].conn.scenario['variables']
        base_plan = self.plan()
        for enabled, size, rows, required in (
                ('ON', '512', '4\t0\n', True),
                ('ON', '512', '0\t0\n', True),
                ('OFF', '512', '4\t0\n', False),
                ('ON', '0', '4\t0\n', False),
                ('ON', None, '4\t0\n', False)):
            with self.subTest(performance_schema=enabled, size=size, rows=rows):
                variables.update(performance_schema=enabled,
                                 performance_schema_session_connect_attrs_size=size)
                state['raw'] = rows
                probe, _, _ = ui._cluster_routing_probe(self.clients['db-2'], cluster, bind_node=True)
                self.assertEqual(probe.get('router_attributes_readable', False), required)
                # PFS-off hides Group Replication itself, so it cannot produce
                # this fixture's action plan. Preserve that existing behavior
                # and test its optional guard against the same reviewed node.
                plan = self.plan() if required else copy.deepcopy(base_plan)
                if not required:
                    plan['expect'].pop('router_attributes_readable', None)
                    plan['session_guard'] = reviewed_writes.session_guard(plan)
                self.assertEqual(plan['expect'].get('router_attributes_readable', False), required)
                self.assertEqual('session_account_connect_attrs' in plan['session_guard'][0], required)

    def test_router_appearing_only_in_write_login_refuses_single_and_group(self):
        # All read logins, including before_send's final probe, remain direct.
        # The transport changes only when the separate write client logs in.
        for grouped in (False, True):
            for attribute in ('_client_ip', '_client_socket'):
                with self.subTest(grouped=grouped, attribute=attribute):
                    host = 'db-2' if grouped else 'db-1'
                    self.routing_for_host(host, {'routers': 0})
                    payload = self.payload() if grouped else self.single_payload()
                    plan = self.api('/api/live/cluster/plan', payload)
                    token = plan.pop('review_token')
                    client = self.clients[host]
                    write = client.run_write
                    submitted = []

                    def router_write(sql, extra_flags=None, timeout=None):
                        client.check_consent()
                        submitted.append(sql)
                        for guard, statement, line in guarded_packets(sql):
                            if ('performance_schema.session_account_connect_attrs' in guard and
                                    repr(attribute) in guard):
                                # MySQL stops this COM_QUERY before its private
                                # acknowledgement and protected statement.
                                raise ConnectorError('ERROR 1242 (21000) at line %d: '
                                                     'Subquery returns more than 1 row' % line)
                        return write(sql, extra_flags=extra_flags, timeout=timeout)

                    with mock.patch.object(client, 'run_write', side_effect=router_write):
                        result = self.api('/api/live/cluster/action', dict(payload, plan=plan,
                                          review_token=token, confirmed=True, typed=plan.get('typed_guard')))
                    self.assertEqual(result['status'], 'refused', 'Recorded writes: %d' % len(client.writes))
                    self.assertEqual(result['outcome'], 'identity_mismatch')
                    self.assertEqual((result['sent'], result['not_sent']), ([], plan['statements']))
                    self.assertEqual(result['states'], ['not_sent'] * len(plan['statements']))
                    self.assertEqual(len(submitted), 1)
                    self.assert_no_writes()
                    self.assertEqual(self.records()[0]['status'], 'refused')

    def test_router_guard_requirement_cannot_be_removed_from_review(self):
        self.routing_for_host('db-2', {'routers': 0})
        for tamper in ('remove', 'false', 'integer'):
            with self.subTest(tamper=tamper):
                plan = self.plan()
                plan = copy.deepcopy(plan)
                if tamper == 'remove':
                    del plan['expect']['router_attributes_readable']
                else:
                    plan['expect']['router_attributes_readable'] = False if tamper == 'false' else 1
                self.opened.clear()
                with mock.patch.object(secret_store, 'get_secret') as lookup:
                    result = self.apply(plan)
                self.assertEqual(result['status'], 'refused')
                lookup.assert_not_called()
                self.assertEqual(self.opened, [])
                self.assert_no_writes()

    def test_single_connection_router_refuses_review_without_token(self):
        self.routing_for_host('db-1', {'routers': 1})
        with self.assertRaisesRegex(ValueError, 'MySQL Router'):
            self.api('/api/live/cluster/plan', self.single_payload())
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assert_no_writes()

    def test_router_appearing_at_apply_refuses_single_and_group(self):
        for grouped in (False, True):
            with self.subTest(grouped=grouped):
                host = 'db-2' if grouped else 'db-1'
                state = {'routers': 0}
                self.routing_for_host(host, state)
                payload = self.payload() if grouped else self.single_payload()
                plan = self.api('/api/live/cluster/plan', payload)
                token = plan.pop('review_token')
                state['routers'] = 1
                result = self.api('/api/live/cluster/action', dict(payload, plan=plan, review_token=token,
                                  confirmed=True, typed=plan.get('typed_guard')))
                self.assertEqual(result['status'], 'refused')
                self.assertIn('MySQL Router', str(result))
                self.assert_no_writes()

    def test_router_appearing_during_apply_refuses_at_send_boundary(self):
        state = {'routers': 0}
        self.routing_for_host('db-2', state)
        plan = self.plan()
        execute = cluster.execute_action

        def routing_changes_during_execution(*args, **kwargs):
            state['routers'] = 1
            return execute(*args, **kwargs)

        with mock.patch.object(cluster, 'execute_action', side_effect=routing_changes_during_execution):
            result = self.apply(plan)
        self.assertEqual(result['status'], 'refused')
        self.assertIn('MySQL Router', str(result))
        self.assert_no_writes()

    def test_single_router_appearing_during_apply_refuses_at_send_boundary(self):
        state = {'routers': 0}
        self.routing_for_host('db-1', state)
        payload = self.single_payload()
        plan = self.api('/api/live/cluster/plan', payload)
        token = plan.pop('review_token')
        execute = cluster.execute_action

        def routing_changes_during_execution(*args, **kwargs):
            state['routers'] = 1
            return execute(*args, **kwargs)

        with mock.patch.object(cluster, 'execute_action', side_effect=routing_changes_during_execution):
            result = self.api('/api/live/cluster/action', dict(payload, plan=plan, review_token=token,
                              confirmed=True, typed=plan.get('typed_guard')))
        self.assertEqual(result['status'], 'refused')
        self.assertIn('MySQL Router', str(result))
        self.assert_no_writes()

    def test_review_routing_query_failure_issues_no_token(self):
        self.routing_for_host('db-1', {'routers': 0, 'error': True})
        with self.assertRaisesRegex(ConnectorError, 'Could not read MySQL Router evidence'):
            self.api('/api/live/cluster/plan', self.single_payload())
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assert_no_writes()

    def test_malformed_routing_counts_refuse_and_empty_storage_remains_unknown(self):
        state = {'routers': 0, 'raw': 'not-a-count\t0\n'}
        self.routing_for_host('db-1', state)
        payload = self.single_payload()
        with self.assertRaisesRegex(ConnectorError, 'Could not read MySQL Router evidence'):
            self.api('/api/live/cluster/plan', payload)
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        state['raw'] = '0\t0\n'
        self.assertTrue(self.api('/api/live/cluster/plan', payload)['review_token'])
        self.assert_no_writes()

    def test_apply_routing_query_failure_refuses_without_write(self):
        state = {'routers': 0}
        self.routing_for_host('db-2', state)
        plan = self.plan()
        state['error'] = True
        result = self.apply(plan)
        self.assertEqual(result['status'], 'refused')
        self.assert_no_writes()

    def test_single_apply_routing_query_failure_refuses_without_write(self):
        state = {'routers': 0}
        self.routing_for_host('db-1', state)
        payload = self.single_payload()
        plan = self.api('/api/live/cluster/plan', payload)
        token = plan.pop('review_token')
        state['error'] = True
        result = self.api('/api/live/cluster/action', dict(payload, plan=plan, review_token=token,
                          confirmed=True, typed=plan.get('typed_guard')))
        self.assertEqual(result['status'], 'refused')
        self.assertIn('Could not read MySQL Router evidence', str(result))
        self.assert_no_writes()

    def _flip_probe_on_db_vars(self, host, override, call_numbers=None):
        from myflames.topology_links import _DB_VARS_SQL
        client = self.clients[host]
        original_run = client.run
        variables = client.conn.scenario['variables']
        seen = [0]

        def wrapped_run(sql, extra_flags=None, timeout=None, **kwargs):
            if _DB_VARS_SQL in sql:
                seen[0] += 1
                if call_numbers is None or seen[0] in call_numbers:
                    saved = dict(variables)
                    variables.update(override)
                    try:
                        return original_run(sql, extra_flags=extra_flags, timeout=timeout, **kwargs)
                    finally:
                        variables.clear()
                        variables.update(saved)
            return original_run(sql, extra_flags=extra_flags, timeout=timeout, **kwargs)

        return mock.patch.object(client, 'run', side_effect=wrapped_run)

    def test_single_connection_plan_refuses_when_routing_probe_sees_different_or_missing_identity(self):
        self.routing_for_host('db-1', {'routers': 1})
        payload = self.single_payload()
        with self._flip_probe_on_db_vars('db-1', {'server_uuid': F.SERVER_UUIDS[1], 'performance_schema': 'OFF'}):
            with self.assertRaisesRegex(ValueError, "The target server's identity changed"):
                self.api('/api/live/cluster/plan', payload)
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assert_no_writes()

        with mock.patch.object(ui, '_cluster_routing_probe', return_value=({'routed': None}, {}, {})):
            with self.assertRaisesRegex(ValueError, "The target server's identity changed"):
                self.api('/api/live/cluster/plan', payload)
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assert_no_writes()

    def test_single_connection_apply_refuses_when_check_cluster_routing_sees_different_or_missing_identity(self):
        cases = (
            ('entry_probe', {1}),
            ('before_send_probe', {2}),
        )
        for label, calls in cases:
            with self.subTest(case=label):
                self.routing_for_host('db-1', {'routers': 0})
                payload = self.single_payload()
                plan = self.api('/api/live/cluster/plan', payload)
                token = plan.pop('review_token')
                before_records = len(self.records())
                with self._flip_probe_on_db_vars(
                        'db-1', {'server_uuid': F.SERVER_UUIDS[1], 'performance_schema': 'OFF'},
                        call_numbers=calls):
                    result = self.api('/api/live/cluster/action', dict(
                        payload, plan=plan, review_token=token, confirmed=True, typed=plan.get('typed_guard')))
                self.assertEqual((result['status'], result.get('outcome'), result['sent']),
                                 ('refused', 'changed', []))
                self.assertIn("The target server's identity changed", result['message'])
                self.assert_no_writes()
                records = self.records()
                self.assertEqual(len(records), before_records + 1)
                self.assertEqual((records[0]['status'], records[0]['outcome']), ('refused', 'changed'))

        with self.subTest(case='empty_probe'):
            self.routing_for_host('db-1', {'routers': 0})
            payload = self.single_payload()
            plan = self.api('/api/live/cluster/plan', payload)
            token = plan.pop('review_token')
            before_records = len(self.records())
            with mock.patch.object(ui, '_cluster_routing_probe', return_value=({'routed': None}, {}, {})):
                result = self.api('/api/live/cluster/action', dict(
                    payload, plan=plan, review_token=token, confirmed=True, typed=plan.get('typed_guard')))
            self.assertEqual((result['status'], result.get('outcome'), result['sent']),
                             ('refused', 'changed', []))
            self.assert_no_writes()
            records = self.records()
            self.assertEqual(len(records), before_records + 1)
            self.assertEqual((records[0]['status'], records[0]['outcome']), ('refused', 'changed'))

    def test_single_connection_same_node_issues_token_and_sends_write(self):
        for case, probe_uuid in (('exact', F.SERVER_UUIDS[0]), ('uppercase_probe', F.SERVER_UUIDS[0].upper())):
            with self.subTest(case=case):
                self.clients['db-1'] = mysql_client(0)
                self.routing_for_host('db-1', {'routers': 0})
                payload = self.single_payload()
                if case == 'exact':
                    plan = self.api('/api/live/cluster/plan', payload)
                    self.assertTrue(plan['review_token'])
                    self.assertTrue(plan['expect'].get('router_attributes_readable'))
                    token = plan.pop('review_token')
                    result = self.api('/api/live/cluster/action', dict(
                        payload, plan=plan, review_token=token, confirmed=True, typed=plan.get('typed_guard')))
                else:
                    real_probe = ui._cluster_routing_probe

                    def upper_probe(conn, module, *, bind_node=False):
                        probe, values, bound = real_probe(conn, module, bind_node=bind_node)
                        values = dict(values, server_uuid=probe_uuid)
                        return probe, values, bound

                    with mock.patch.object(ui, '_cluster_routing_probe', side_effect=upper_probe):
                        plan = self.api('/api/live/cluster/plan', payload)
                        self.assertTrue(plan['review_token'])
                        self.assertTrue(plan['expect'].get('router_attributes_readable'))
                        token = plan.pop('review_token')
                        result = self.api('/api/live/cluster/action', dict(
                            payload, plan=plan, review_token=token, confirmed=True, typed=plan.get('typed_guard')))
                self.assertEqual((result['status'], result['sent']), ('done', plan['statements']))
                self.assertEqual(len(self.clients['db-1'].writes), 1)

    def test_single_connection_mariadb_no_server_uuid_path_succeeds_and_fails_closed_on_change(self):
        from myflames.topology_links import _DB_VARS_SQL

        def galera_single_payload():
            profile = self.store.save('profile', dict(name='galera-single', host='db-1', port=3306,
                                      user='dba-1', type='development'), 'galera-single',
                                      password='secret', remember=True)
            connection = dict({k: profile.get(k) for k in ENDPOINT_FIELDS},
                              profile_id=profile['id'], password='secret')
            report = cluster.read_status(self.clients['db-1'])
            local = next(m for m in report['members'] if m['local'])
            return dict(connection=connection, action='desync_node', member_key=local['key'])

        self.clients['db-1'] = MemberClient(F.conn('galera-11.8-healthy'))
        payload = galera_single_payload()
        plan = self.api('/api/live/cluster/plan', payload)
        self.assertIsNone(plan['expect']['server']['server_uuid'])
        self.assertTrue(plan['review_token'])
        token = plan.pop('review_token')
        result = self.api('/api/live/cluster/action', dict(
            payload, plan=plan, review_token=token, confirmed=True, typed=plan.get('typed_guard')))
        self.assertEqual((result['status'], result['sent']), ('done', plan['statements']))
        self.assertEqual(len(self.clients['db-1'].writes), 1)

        # Changing any MariaDB shared field on the probe refuses plan and apply.
        for field, bad_value in (('hostname', 'other-galera'), ('version', '11.8.10-MariaDB'),
                                 ('port', '3307'), ('server_id', '99'),
                                 ('wsrep_node_name', 'galera-9'), ('report_host', 'other-host')):
            with self.subTest(field=field):
                probe_override = [False]

                def edit_vars(sql, text, count, field=field, bad_value=bad_value, flag=probe_override):
                    if flag[0] and sql == cluster.CLUSTER_TAG + _DB_VARS_SQL:
                        return F.set_pairs(text, {field: bad_value})
                    return text

                self.clients['db-1'] = MemberClient(F.recorded('galera-11.8-healthy', edit=edit_vars)[0])
                probe_override[0] = True
                with self.assertRaisesRegex(ValueError, "The target server's identity changed"):
                    self.api('/api/live/cluster/plan', payload)
                self.assert_no_writes()

                probe_override[0] = False
                clean_plan = self.api('/api/live/cluster/plan', payload)
                clean_token = clean_plan.pop('review_token')
                probe_override[0] = True
                apply_result = self.api('/api/live/cluster/action', dict(
                    payload, plan=clean_plan, review_token=clean_token, confirmed=True,
                    typed=clean_plan.get('typed_guard')))
                self.assertEqual((apply_result['status'], apply_result.get('outcome'), apply_result['sent']),
                                 ('refused', 'changed', []))
                self.assert_no_writes()

        with mock.patch.object(ui, '_cluster_routing_probe', return_value=({'routed': None}, {}, {})):
            with self.assertRaisesRegex(ValueError, "The target server's identity changed"):
                self.api('/api/live/cluster/plan', payload)
            self.assert_no_writes()

    def upper_target_uuid(self):
        upper = F.SERVER_UUIDS[1].upper()
        scenario = self.clients['db-2'].conn.scenario
        scenario['variables']['server_uuid'] = upper
        for row in scenario['tables']['performance_schema.replication_group_members']:
            if row[1] == F.SERVER_UUIDS[1]:
                row[1] = upper
        return upper

    def test_uppercase_uuid_conflict_refuses_before_identity_publication(self):
        node = self.store.save('profile', dict(name='node', host='node', user='dba', group='G'), 'node')
        self.store.record_topology_identity(self.target['id'], {'server_uuid': None})
        before = self.store.get('profile', self.target['id'])['topology_identity']
        upper = self.upper_target_uuid()
        self.routing_attributes(0)
        original_plan = ui._action_plan

        def claim_after_plan(*args, **kwargs):
            plan = original_plan(*args, **kwargs)
            self.store.record_topology_identity(node['id'], {'server_uuid': F.SERVER_UUIDS[1]})
            return plan

        with mock.patch.object(ui, '_action_plan', side_effect=claim_after_plan), \
                self.assertRaisesRegex(ValueError, 'node already identifies this server'):
            self.plan(member_key='member:' + upper)
        self.assertEqual(self.store.get('profile', self.target['id'])['topology_identity'], before)
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assert_no_writes()

    def test_target_identity_normalizes_mysql_and_galera_uuids(self):
        class BoundReport(dict):
            _galera_bound = True

        upper = ' ABCDEF00-1234-5678-ABCD-123456789ABC '
        expected = upper.strip().lower()
        self.assertEqual(cluster.target_server_identity({'server': {'server_uuid': upper}}),
                         {'server_uuid': expected})
        self.assertEqual(cluster.target_server_identity(BoundReport(kind='galera', galera={'gcomm_uuid': upper})),
                         {'wsrep_node_uuid': expected})

    def assert_competing_identity_refuses_publication(self, identity, **plan_options):
        node = self.store.save('profile', dict(name='Competing node', host='node', user='dba', group='G'), 'node')
        before = self.store.get('profile', self.target['id'])
        record = self.store.record_topology_identity
        competing_store = WorkspaceStore(self.store.path)

        def claim_at_storage(*args, **kwargs):
            # Commit after the UI's saved-claim check, immediately before the
            # target's real storage transaction, through another store instance.
            competing_store.record_topology_identity(node['id'], identity)
            return record(*args, **kwargs)

        tokens = ui._review_tokens(self.workspace)
        with mock.patch.object(self.store, 'record_topology_identity', side_effect=claim_at_storage) as publish, \
                mock.patch.object(tokens, 'issue', wraps=tokens.issue) as issue, \
                self.assertRaises(ValueError) as caught:
            self.plan(**plan_options)
        publish.assert_called_once()
        issue.assert_not_called()
        self.assertEqual(len(tokens.entries), 0)
        self.assert_no_writes()
        self.assertEqual(self.store.get('profile', self.target['id']), before)
        self.assertEqual(str(caught.exception), 'Competing node already identifies this server. '
                         'Nothing was sent. Review the action there.')
        for field, value in identity.items():
            self.assertEqual(competing_store.get('profile', node['id'])['topology_identity'][field], value.lower())

    def test_competing_mysql_identity_rolls_back_publication_before_token(self):
        self.store.record_topology_identity(self.target['id'], {'server_uuid': None})
        upper = self.upper_target_uuid()
        self.routing_attributes(0)
        self.assert_competing_identity_refuses_publication({'server_uuid': F.SERVER_UUIDS[1]},
                                                          member_key='member:' + upper)

    def test_competing_galera_identity_rolls_back_publication_before_token(self):
        client = self.clients['db-2'] = MemberClient(F.conn('galera-11.8-healthy'))
        local = next(member for member in cluster.read_status(client)['members'] if member['local'])
        self.assert_competing_identity_refuses_publication({'wsrep_node_uuid': local['uuid'].upper()},
                                                          action='desync_node', member_key=local['key'])

    def test_uppercase_uuid_without_conflict_issues_token(self):
        self.store.record_topology_identity(self.target['id'], {'server_uuid': None})
        upper = self.upper_target_uuid()
        self.routing_attributes(0)
        plan = self.plan(member_key='member:' + upper)
        self.assertTrue(plan['review_token'])
        self.assertEqual(plan['expect']['target']['server_identity']['server_uuid'], F.SERVER_UUIDS[1])
        self.assertEqual(self.store.get('profile', self.target['id'])['topology_identity']['server_uuid'],
                         F.SERVER_UUIDS[1])
        self.assert_no_writes()

    def test_planning_router_never_stores_backend_identity_or_issues_token(self):
        self.routing_attributes(1)
        error = None
        try:
            self.plan()
        except ValueError as exc:
            error = exc
        self.assertNotIn('topology_identity', self.store.get('profile', self.target['id']))
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assert_no_writes()
        self.assertIsInstance(error, ValueError)
        self.assertEqual(str(error), 'This connection goes through MySQL Router. Nothing was sent. '
                         'Review node actions on a saved connection to the node itself.')

    def test_planning_alias_never_stores_backend_identity_or_issues_token(self):
        # A saved node claim blocks publication by an alias with unknown routing.
        self.store.record_topology_identity(self.target['id'], {'server_uuid': None})
        node = self.store.save('profile', dict(name='node', host='node', port=3306, user='dba',
                                             group='G', ssh_host='bastion'), 'node')
        before = self.store.get('profile', self.target['id'])['topology_identity']
        plan_action = ui._action_plan

        def claim_during_plan(*args, **kwargs):
            plan = plan_action(*args, **kwargs)
            # A concurrent read can publish the node after action checks finish.
            self.store.record_topology_identity(node['id'], {'server_uuid': F.SERVER_UUIDS[1]})
            return plan

        error = None
        with mock.patch.object(ui, '_action_plan', side_effect=claim_during_plan):
            try:
                self.plan()
            except ValueError as exc:
                error = exc
        self.assertEqual(self.store.get('profile', self.target['id'])['topology_identity'], before)
        self.assertEqual(self.store.get('profile', node['id'])['topology_identity']['server_uuid'], F.SERVER_UUIDS[1])
        self.assertEqual([entry['host'] for entry in self.opened], ['db-2'])
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assert_no_writes()
        self.assertIsInstance(error, ValueError)
        self.assertEqual(str(error), 'node already identifies this server. Nothing was sent. Review the action there.')

    def test_planning_direct_session_stores_backend_identity_before_token(self):
        self.routing_attributes(0)
        self.store.record_topology_identity(self.target['id'], {'server_uuid': None})
        plan = self.plan()
        self.assertEqual(self.store.get('profile', self.target['id'])['topology_identity']['server_uuid'],
                         F.SERVER_UUIDS[1])
        self.assertTrue(plan['review_token'])
        self.assert_no_writes()

    def test_planning_silent_storage_refusal_issues_no_token(self):
        self.store.record_topology_identity(self.target['id'], {'server_uuid': None})
        with mock.patch.object(self.store, 'record_topology_identity', return_value=None), \
                self.assertRaisesRegex(ValueError, 'Could not save the target server'):
            self.plan()
        self.assertNotIn('server_uuid', self.store.get('profile', self.target['id'])['topology_identity'])
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assert_no_writes()

    def test_g7_planning_storage_rechecks_active_and_saved_password(self):
        for revoke in ('active_group', 'target_password'):
            with self.subTest(revoke=revoke):
                self.store.assign_profile_group([self.active['id']], 'G')
                self.store.save('profile', dict(self.target), self.target['id'],
                                password='secret-db-2', remember=True)
                self.store.record_topology_identity(self.target['id'], {'server_uuid': None})
                before = self.store.get('profile', self.target['id'])['topology_identity']
                record = self.store.record_topology_identity

                def revoke_at_storage(*args, **kwargs):
                    if revoke == 'active_group':
                        self.store.assign_profile_group([self.active['id']], 'Elsewhere')
                    else:
                        self.store.forget_password(self.target['id'])
                    return record(*args, **kwargs)

                with mock.patch.object(self.store, 'record_topology_identity', side_effect=revoke_at_storage), \
                        self.assertRaisesRegex(ValueError, 'Could not save the target server'):
                    self.plan()
                self.assertEqual(self.store.get('profile', self.target['id'])['topology_identity'], before)
                self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
                self.assert_no_writes()

    def test_g7_saved_unlinked_claim_refuses_unknown_and_negative_routing(self):
        node = self.store.save('profile', dict(name='Saved node name', host='node', port=3306,
                                             user='dba', group='G'), 'node')
        plan_action = ui._action_plan
        for routed in (None, False):
            with self.subTest(routed=routed):
                if routed is False:
                    self.routing_attributes(0)
                self.store.record_topology_identity(node['id'], {'server_uuid': None})
                self.store.record_topology_identity(self.target['id'], {'server_uuid': None})
                before = self.store.get('profile', self.target['id'])['topology_identity']

                def claim_after_plan(*args, **kwargs):
                    plan = plan_action(*args, **kwargs)
                    self.store.record_topology_identity(node['id'], {'server_uuid': F.SERVER_UUIDS[1]})
                    return plan

                with mock.patch.object(ui, '_action_plan', side_effect=claim_after_plan), \
                        self.assertRaises(ValueError) as caught:
                    self.plan()
                self.assertEqual(str(caught.exception), 'Saved node name already identifies this server. '
                                 'Nothing was sent. Review the action there.')
                self.assertEqual(self.store.get('profile', self.target['id'])['topology_identity'], before)
                self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
                self.assertEqual({entry['host'] for entry in self.opened}, {'db-2'})
                self.assert_no_writes()

    def test_g7_saved_galera_node_claim_refuses_before_publication(self):
        client = self.clients['db-2'] = MemberClient(F.conn('galera-11.8-healthy'))
        report = cluster.read_status(client)
        local = next(member for member in report['members'] if member['local'])
        node = self.store.save('profile', dict(name='Saved Galera node', host='node', user='dba', group='G'), 'node')
        before = self.store.get('profile', self.target['id'])['topology_identity']
        plan_action = ui._action_plan

        def claim_after_plan(*args, **kwargs):
            plan = plan_action(*args, **kwargs)
            self.store.record_topology_identity(node['id'], {'wsrep_node_uuid': local['uuid']})
            return plan

        with mock.patch.object(ui, '_action_plan', side_effect=claim_after_plan), \
                self.assertRaisesRegex(ValueError, 'Saved Galera node already identifies this server'):
            self.plan(action='desync_node', member_key=local['key'])
        self.assertEqual(self.store.get('profile', self.target['id'])['topology_identity'], before)
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assertEqual([entry['host'] for entry in self.opened], ['db-2'])
        self.assert_no_writes()

    def test_planning_routing_read_changed_node_never_publishes(self):
        before = self.store.get('profile', self.target['id'])['topology_identity']
        plan_action = ui._action_plan

        def change_after_plan(*args, **kwargs):
            plan = plan_action(*args, **kwargs)
            self.clients['db-2'].conn.scenario['variables']['server_uuid'] = F.SERVER_UUIDS[2]
            return plan

        with mock.patch.object(ui, '_action_plan', side_effect=change_after_plan), \
                self.assertRaisesRegex(ValueError, "The target server's identity changed"):
            self.plan()
        self.assertEqual(self.store.get('profile', self.target['id'])['topology_identity'], before)
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assert_no_writes()

    def test_f6_omitting_target_does_not_turn_db2_review_into_db1_write(self):
        plan = self.plan()
        reviewed = dict(plan)
        token = reviewed.pop('review_token')
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            result = self.api('/api/live/cluster/action', dict(connection=self.connection, plan=reviewed,
                              review_token=token, confirmed=True))
        self.assertEqual(result['status'], 'refused')
        lookup.assert_not_called()
        self.assert_no_writes()

    def test_f9_bad_targets_and_edited_active_member_never_lookup_passwords(self):
        self.store.save('profile', dict(name='outside', host='other', port=3306, user='dba', group='H'),
                        'outside', password='outside-secret', remember=True)
        self.store.save('profile', dict(name='no-password', host='nopass', port=3306, user='dba', group='G'),
                        'no-password', remember=False)
        from test_workspace_store import bundle
        self.store.save('investigation', bundle(), 'investigation')
        invalid = [None, True, 1, [], {}, '', 'x' * 201, 'outside', 'investigation', 'no-password', 'missing']
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            for target in invalid:
                with self.subTest(target=target), self.assertRaises(ValueError):
                    self.plan(target_profile_id=target)
            for connection in (dict(self.connection, host='edited'), dict(self.connection, user='edited'),
                               dict(self.connection, group_name='H'), dict(self.connection, profile_id='missing')):
                with self.subTest(connection=connection), self.assertRaises(ValueError):
                    self.plan(connection=connection)
            ungrouped = dict(self.connection)
            ungrouped.pop('group_name')
            with self.assertRaises(ValueError):
                self.plan(connection=ungrouped)
        lookup.assert_not_called()
        self.assertEqual(self.opened, [])

    def test_f9_noncluster_handlers_refuse_even_null_targets_before_password_lookup(self):
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            for kind in ('proxysql', 'readyset'):
                for operation in ('plan', 'action'):
                    for target in (None, self.target['id']):
                        with self.subTest(kind=kind, operation=operation, target=target), self.assertRaises(ValueError):
                            self.api('/api/live/%s/%s' % (kind, operation), self.payload(target_profile_id=target))
        lookup.assert_not_called()
        self.assertEqual(self.opened, [])

    def test_f9_group_removal_during_secret_lookup_never_opens_target(self):
        original = self.store.connection_with_saved_password
        def remove_after_lookup(connection):
            filled = original(connection)
            self.store.assign_profile_group([self.target['id']], '')
            return filled
        with mock.patch.object(self.store, 'connection_with_saved_password', side_effect=remove_after_lookup), \
                self.assertRaises(ValueError):
            self.plan()
        self.assertEqual(self.opened, [])

    def test_f9_member_removed_after_review_refuses_before_lookup(self):
        self.store.set_profile_safety(self.profiles[2]['id'], connection_type='production')
        plan = self.plan()
        self.assertEqual(plan['policy']['connection_type'], 'production')
        self.store.assign_profile_group([self.target['id']], '')
        self.opened.clear()
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            result = self.apply(plan)
        self.assertEqual((result['status'], result['sent']), ('refused', []))
        (record,) = self.records()
        self.assertEqual((record['status'], record['outcome']), ('refused', 'changed'))
        self.assertEqual(record['target'], plan['expect'])
        self.assertEqual(record['connection']['profile_name'], 'prod-db-2')
        self.assertEqual(record['policy']['connection_type'], plan['policy']['connection_type'])
        lookup.assert_not_called()
        self.assertEqual(self.opened, [])

    def test_password_forgotten_after_review_is_audited_before_any_lookup(self):
        plan = self.plan()
        self.store.forget_password(self.target['id'])
        self.opened.clear()
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            result = self.apply(plan)
        self.assertEqual((result['status'], result['sent']), ('refused', []))
        self.assertIn('no saved password', result['message'])
        (record,) = self.records()
        self.assertEqual((record['status'], record['outcome']), ('refused', 'changed'))
        self.assertEqual(record['target'], plan['expect'])
        self.assertEqual(record['connection']['profile_name'], 'prod-db-2')
        lookup.assert_not_called()
        self.assertEqual(self.opened, [])
        self.assert_no_writes()

    def test_active_member_without_saved_password_uses_request_password(self):
        self.store.forget_password(self.active['id'])
        report = cluster.read_status(self.clients['db-1'])
        local = next(m for m in report['members'] if m['local'])
        checks = dict(group_profiles=self.store.list('profile'), current_profile=self.store.get('profile', self.active['id']),
                      group_name='G')
        action = next(a for a in cluster.available_actions(report, local['key'], checks) if a['id'] == 'stop_member')
        self.assertTrue(action['enabled'], action)
        self.assertEqual(action['target']['profile_id'], self.active['id'])
        payload = dict(connection=self.connection, action='stop_member', member_key=local['key'])
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            plan = self.api('/api/live/cluster/plan', payload)
            reviewed = dict(plan)
            token = reviewed.pop('review_token')
            result = self.api('/api/live/cluster/action', dict(payload, plan=reviewed, review_token=token,
                              confirmed=True, typed=plan.get('typed_guard')))
        self.assertEqual((result['status'], result['sent']), ('done', plan['statements']))
        self.assertEqual([o['password'] for o in self.opened], ['active-request-secret'] * 2)
        self.assertEqual(plan['server_name'], 'prod-db-1 (db-1:3306)')
        self.assertEqual(plan['expect']['target']['server_identity'], {'server_uuid': F.SERVER_UUIDS[0]})
        lookup.assert_not_called()

    def test_remote_member_without_saved_password_refuses_before_any_lookup(self):
        self.store.forget_password(self.target['id'])
        with mock.patch.object(secret_store, 'get_secret') as lookup, self.assertRaisesRegex(ValueError, 'no saved password'):
            self.plan()
        lookup.assert_not_called()
        self.assertEqual(self.opened, [])
        self.assert_no_writes()

    def test_identity_record_failure_is_plain_and_issues_no_token(self):
        with mock.patch.object(self.store, 'record_topology_identity',
                               side_effect=sqlite3.OperationalError('database is locked: private-store-detail')):
            with self.assertRaises(ValueError) as caught:
                self.plan()
        self.assertEqual(str(caught.exception), "Could not save the target server's identity. Nothing was sent. "
                         'Try reviewing the action again.')
        self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
        self.assert_no_writes()

    def test_consent_revoked_at_write_login_finishes_pending_audit_as_refused(self):
        plan = self.plan()
        client = self.clients['db-2']
        original = client.run_write
        def remove_at_login(*args, **kwargs):
            self.store.assign_profile_group([self.target['id']], '')
            return original(*args, **kwargs)
        with mock.patch.object(client, 'run_write', side_effect=remove_at_login):
            result = self.apply(plan)
        self.assertEqual((result['status'], result['sent'], result['states']), ('refused', [], ['not_sent']))
        (record,) = self.records()
        self.assertEqual((record['id'], record['status'], record['outcome']),
                         (result['audit_id'], 'refused', 'changed'))
        self.assertEqual(record['target'], plan['expect'])
        self.assert_no_writes()

    def test_consent_is_rechecked_between_two_target_read_logins(self):
        client = self.clients['db-2']
        original = client.conn.run
        calls = []
        def remove_on_first_read(*args, **kwargs):
            result = original(*args, **kwargs)
            calls.append(args[0])
            self.store.assign_profile_group([self.target['id']], '')
            return result
        with mock.patch.object(client.conn, 'run', side_effect=remove_on_first_read), self.assertRaises(ValueError):
            self.plan()
        self.assertEqual(len(calls), 1)
        self.assert_no_writes()

    def test_target_password_and_tls_and_ssh_come_only_from_stored_fields(self):
        profile = self.store.save('profile', dict(self.target, ssl_mode='REQUIRED', ssl_ca='/saved-ca.pem',
                                  ssh_host='saved-bastion', ssh_user='saved-ssh', ssh_port=2222),
                                  self.target['id'], password='new-db2-secret', remember=True)
        plan = self.plan()
        options = self.opened[0]
        self.assertEqual({k: options[k] for k in ('host', 'port', 'user', 'ssl_mode', 'ssl_ca', 'ssh_host', 'ssh_user', 'ssh_port')},
                         {k: profile[k] for k in ('host', 'port', 'user', 'ssl_mode', 'ssl_ca', 'ssh_host', 'ssh_user', 'ssh_port')})
        self.assertEqual(options['password'], 'new-db2-secret')
        self.assertEqual(plan['expect']['target']['profile_id'], self.target['id'])

    def test_target_read_only_and_group_production_policy_are_enforced(self):
        self.store.set_profile_safety('prof-db-3', connection_type='production')
        plan = self.plan()
        self.assertEqual(plan['policy']['connection_type'], 'production')
        self.store.set_profile_safety(self.target['id'], read_only=True)
        self.opened.clear()
        with mock.patch.object(secret_store, 'get_secret') as lookup:
            result = self.apply(plan)
        self.assertEqual(result['status'], 'refused')
        lookup.assert_not_called()
        self.assertEqual(self.opened, [])
        self.assert_no_writes()

    def test_group_policy_change_during_fresh_apply_read_refuses_before_send(self):
        plan = self.plan()
        original = cluster.read_status
        def protect_target(*args, **kwargs):
            report = original(*args, **kwargs)
            self.store.set_profile_safety(self.target['id'], read_only=True)
            return report
        with mock.patch.object(cluster, 'read_status', side_effect=protect_target):
            result = self.apply(plan)
        self.assertEqual((result['status'], result['sent']), ('refused', []))
        self.assert_no_writes()

    def test_rejoin_routes_from_the_online_active_member_and_uses_its_transport(self):
        report = F.report('ic-8.4-healthy')
        member = next(m for m in report['members'] if not m['local'] and m['role'] == 'SECONDARY')
        member['state'] = 'MISSING'
        member['state_source'] = 'metadata'
        member['in_metadata'] = True
        profile = dict(self.target, topology_identity={'server_uuid': member['uuid']}, ssh_host='bastion')
        shell = {'path': '/fixture/mysqlsh', 'version': '8.4.11', 'version_tuple': (8, 4, 11)}
        active = dict(self.active, topology_identity={'server_uuid': report['server']['server_uuid']})
        checks = dict(group_name='G', group_profiles=[active, profile], current_profile=active, shell=shell, ssh=False)
        action = next(a for a in cluster.available_actions(report, member['key'], checks) if a['id'] == 'rejoin_instance')
        self.assertTrue(action['enabled'], action)
        self.assertEqual(action['target']['profile_id'], active['id'])
        self.assertTrue(action['target']['self'])
        checks['ssh'] = True
        action = next(a for a in cluster.available_actions(report, member['key'], checks) if a['id'] == 'rejoin_instance')
        self.assertFalse(action['enabled'], action)
        self.assertIn('SSH', action['why_not'])

    def test_group_rejoins_a_missing_member_through_the_online_member_not_the_missing_login(self):
        from myflames import cluster_shell
        shell = {'path': '/fixture/mysqlsh', 'version': '8.4.11', 'version_tuple': (8, 4, 11)}
        client = MemberClient(F.conn('ic-8.4-member-offline'))
        report = cluster.read_status(client)
        missing = next(m for m in report['members'] if m['state'] == 'MISSING')
        self.clients['db-1'] = client
        self.store.record_topology_identity(self.active['id'], cluster.target_server_identity(report))
        active = self.store.get('profile', self.active['id'])
        checks = dict(group_name='G', group_profiles=[active], current_profile=active, shell=shell)
        offered = next(a for a in cluster.available_actions(report, missing['key'], checks)
                       if a['id'] == 'rejoin_instance')
        self.assertTrue(offered['enabled'], offered)
        self.assertEqual(offered['target']['profile_id'], active['id'])
        with mock.patch.object(cluster_shell, 'find_shell', return_value=shell), \
                mock.patch.object(cluster_shell.ShellWriter, 'run_write', return_value='') as send:
            plan = self.plan(action='rejoin_instance', member_key=missing['key'], target_profile_id=active['id'])
            result = self.apply(plan, action='rejoin_instance', member_key=missing['key'], target_profile_id=active['id'])
        self.assertEqual(result['status'], 'done', result)
        self.assertEqual([options['host'] for options in self.opened], ['db-1', 'db-1'])
        self.assertEqual(plan['expect']['member']['key'], missing['key'])
        self.assertEqual(plan['expect']['target']['profile_id'], active['id'])
        self.assertEqual(plan['expect']['target']['server_identity'], cluster.target_server_identity(report))
        self.assertIn('rejoin_instance("%s", {"recoveryMethod": "incremental"})' % missing['address'],
                      plan['statements'][0])
        self.assertEqual(plan['typed_guard'], missing['name'])
        self.assertEqual(plan['target_text'], missing['name'])
        self.assertEqual(dict(plan['facts'])['Listed in the cluster as'],
                         next(m['name'] for m in report['members'] if m['local']))
        self.assertEqual(dict(plan['facts'])['Instance'], '%s (%s)' % (missing['name'], missing['address']))
        send.assert_called_once_with('\n'.join(plan['session_guard'] + plan['statements']), timeout=cluster.SHELL_TIMEOUT)
        self.assertIn(report['server']['server_uuid'], plan['session_guard'][0])
        self.assertIn(missing['uuid'], plan['session_guard'][0])

    def test_remote_galera_desync_and_resync_review_the_peers_own_state_in_both_directions(self):
        for active_desync, peer_desync, applicable, refused in [
                ('OFF', 'ON', 'resync_node', 'desync_node'),
                ('ON', 'OFF', 'desync_node', 'resync_node')]:
            with self.subTest(active=active_desync, peer=peer_desync):
                report = F.report('galera-11.8-healthy')
                report['galera']['desync'] = active_desync
                report['galera']['metrics']['local_state_comment'] = ('Synced' if active_desync == 'OFF'
                                                                      else 'Donor/Desynced')
                peer = next(m for m in report['members'] if not m['local'])
                self.store.record_topology_identity(self.target['id'], {'wsrep_node_uuid': peer['uuid']})
                checks = dict(group_name='G', group_profiles=self.store.list('profile'), current_profile=self.active)
                actions = {a['id']: a for a in cluster.available_actions(report, peer['key'], checks)}
                for aid in ('desync_node', 'resync_node'):
                    self.assertTrue(actions[aid]['enabled'], actions[aid])
                    self.assertIn('Review checks wsrep_desync', actions[aid]['why_not'])
                    self.assertEqual(actions[aid]['target']['profile_id'], self.target['id'])
                    with self.assertRaisesRegex(ValueError, 'node.s saved connection'):
                        cluster.plan_action(report, aid, peer['key'], checks)

                def peer_read(sql, text, count):
                    if sql.startswith(cluster.CLUSTER_TAG + 'SHOW GLOBAL VARIABLES WHERE'):
                        return F.set_pairs(text, {'wsrep_node_name': peer['name'], 'wsrep_desync': peer_desync})
                    if sql.startswith(cluster.CLUSTER_TAG + 'SHOW GLOBAL STATUS WHERE Variable_name LIKE'):
                        return F.set_pairs(text, {'wsrep_gcomm_uuid': peer['uuid'], 'wsrep_local_index': '1',
                            'wsrep_local_state_comment': 'Synced' if peer_desync == 'OFF' else 'Donor/Desynced'})
                    return text

                self.clients['db-2'] = MemberClient(F.recorded('galera-11.8-healthy', edit=peer_read)[0])
                plan = self.plan(action=applicable, member_key=peer['key'])
                self.assertEqual(plan['expect']['desync'], peer_desync)
                self.assertEqual(plan['expect']['server']['wsrep_gcomm_uuid'], peer['uuid'])
                self.assertEqual(plan['expect']['target']['profile_id'], self.target['id'])
                with self.assertRaises(cluster.ActionUnavailable):
                    self.plan(action=refused, member_key=peer['key'])

    def test_f10_topology_label_cannot_name_the_saved_target_in_review(self):
        for label in ('prod-db-2</b>', 'prod-db-1', 'e', 'Stop Group Replication'):
            with self.subTest(label=label):
                report = cluster.read_status(self.clients['db-2'])
                member = next(m for m in report['members'] if m['uuid'] == F.SERVER_UUIDS[1])
                member['name'] = label
                with mock.patch.object(cluster, 'read_status', return_value=report):
                    plan = self.plan()
                self.assertEqual(plan['server_name'], 'prod-db-2 (db-2:3306)')
                self.assertEqual(plan['target_text'], plan['server_name'])
                self.assertEqual(dict(plan['facts'])['Runs on'], plan['server_name'])
                self.assertEqual(dict(plan['facts'])['Listed in the cluster as'], label)
                self.assertEqual(dict(plan['facts'])['Server UUID'], F.SERVER_UUIDS[1])
                self.assertEqual(plan['title'], 'Stop Group Replication on prod-db-2 (db-2:3306)?')
                self.assertEqual(plan['confirm_label'], 'Stop Group Replication')
                self.assertNotIn(label + '?', plan['title'])

    def test_galera_binding_uses_wsrep_node_identity_and_guard(self):
        client = MemberClient(F.conn('galera-11.8-healthy'))
        report = cluster.read_status(client)
        local = next(m for m in report['members'] if m['local'])
        self.clients['db-2'] = client
        plan = self.plan(action='desync_node', member_key=local['key'])
        self.assertEqual(plan['expect']['target']['server_identity'], {'wsrep_node_uuid': local['uuid']})
        stored = self.store.get('profile', self.target['id'])
        self.assertEqual(stored['topology_identity']['server_uuid'], F.SERVER_UUIDS[1])
        # Another reader records an unrelated key after review. It cannot
        # invalidate the node UUID selected by the Galera plan.
        self.store.record_topology_identity(self.target['id'], {'server_uuid': F.SERVER_UUIDS[1]})
        result = self.apply(plan)
        self.assertEqual(result['status'], 'done', result)
        self.assertIn('@@global.wsrep_node_name', guarded_packets(client.writes[0])[0][0])
        self.assertEqual(self.records()[0]['connection']['profile_name'], 'prod-db-2')

    def test_galera_local_flag_and_node_name_do_not_replace_wsrep_uuid(self):
        client = self.clients['db-2'] = MemberClient(F.conn('galera-11.8-healthy'))
        report = cluster.read_status(client)
        local = next(m for m in report['members'] if m['local'])
        report['galera']['gcomm_uuid'] = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        tokens = ui._review_tokens(self.workspace)
        with mock.patch.object(cluster, 'read_status', return_value=report), \
                mock.patch.object(tokens, 'issue', wraps=tokens.issue) as issue, \
                self.assertRaisesRegex(ConnectorError, 'server identity changed while checking action privileges') as caught:
            self.plan(action='desync_node', member_key=local['key'])
        self.assertEqual(caught.exception.identity_outcome, 'identity_unavailable')
        issue.assert_not_called()
        self.assert_no_writes()

    def test_first_server_uuid_record_after_galera_review_still_sends(self):
        self.store.record_topology_identity(self.target['id'], {'server_uuid': None})
        client = self.clients['db-2'] = MemberClient(F.conn('galera-11.8-healthy'))
        report = cluster.read_status(client)
        local = next(m for m in report['members'] if m['local'])
        plan = self.plan(action='desync_node', member_key=local['key'])
        self.store.record_topology_identity(self.target['id'], {'server_uuid': F.SERVER_UUIDS[1]})
        result = self.apply(plan)
        self.assertEqual((result['status'], result['sent']), ('done', plan['statements']))
        self.assertEqual(len(client.writes), 1)
        self.assertEqual(self.store.get('profile', self.target['id'])['topology_identity']['wsrep_node_uuid'], local['uuid'])

    def test_galera_catalog_uses_node_uuid_evidence_and_never_just_node_address(self):
        report = cluster.read_status(MemberClient(F.conn('galera-11.8-healthy')))
        member = next(m for m in report['members'] if not m['local'])
        profile = dict(self.target, topology_identity={'wsrep_node_uuid': member['uuid']})
        checks = dict(group_name='G', group_profiles=[profile], current_profile=self.active)
        action = next(a for a in cluster.available_actions(report, member['key'], checks) if a['id'] == 'desync_node')
        self.assertEqual(action['target']['profile_id'], profile['id'])
        self.assertTrue(action['enabled'], action)
        profile['topology_identity'] = {'wsrep_cluster_uuid': report['cluster']['uuid']}
        action = next(a for a in cluster.available_actions(report, member['key'], checks) if a['id'] == 'desync_node')
        self.assertIsNone(action['target']['profile_id'])
        self.assertFalse(action['enabled'])

    def test_f10_active_saved_member_needs_no_cached_identity_to_offer_its_route(self):
        report = cluster.read_status(self.clients['db-1'])
        active = dict(self.active, topology_identity={})
        report = cluster.with_actions(report, group_profiles=[active], current_profile=active, group_name='G')
        local = next(m for m in report['members'] if m['local'])
        stop = next(a for a in local['actions'] if a['id'] == 'stop_member')
        self.assertTrue(stop['enabled'], stop)
        self.assertEqual(stop['target']['profile_id'], active['id'])

    def _pxc_non_primary_group(self, version='8.4.11-11.1', peer_states=None):
        """Two-node non-Primary PXC group whose member list comes from
        wsrep_incoming_addresses (no mysql.wsrep_cluster_members) and whose keys
        upgrade to node:<uuid> via performance_schema.pxc_cluster_view."""
        peer_states = peer_states or {}
        base_members = F.report('pxc-8.4-healthy')['members']
        nodes = [next(m for m in base_members if m['name'] == 'pxc-%d' % i) for i in (1, 2)]
        incoming = ','.join(m['address'] for m in nodes)
        pxc_view_rows = '\n'.join(
            '%s\t%s\tNON_PRIMARY\t%d\t0' % (m['name'], m['uuid'], idx)
            for idx, m in enumerate(nodes)
        ) + '\n'
        self.clients = {}
        profiles = []
        for index, node in enumerate(nodes):
            profile = self.profiles[index]
            override = peer_states.get(node['name']) or {}

            def node_read(sql, text, count, node=node, index=index, override=override):
                if sql.startswith(cluster.CLUSTER_TAG + 'SHOW GLOBAL VARIABLES WHERE'):
                    return F.set_pairs(text, {
                        'version': version, 'hostname': node['host'], 'report_host': node['host'],
                        'server_uuid': F.SERVER_UUIDS[index], 'wsrep_node_name': node['name'],
                        'wsrep_node_incoming_address': node['address'],
                        'pxc_maint_transition_period': '10',
                    })
                if sql.startswith(cluster.CLUSTER_TAG + 'SHOW GLOBAL STATUS WHERE Variable_name LIKE'):
                    updates = {
                        'wsrep_gcomm_uuid': node['uuid'],
                        'wsrep_local_index': str(index),
                        'wsrep_cluster_status': override.get('component', 'non-Primary'),
                        'wsrep_cluster_size': str(override.get('size', 2)),
                        'wsrep_ready': override.get('ready', 'OFF'),
                        'wsrep_local_state_comment': override.get('comment', 'Initialized'),
                        'wsrep_incoming_addresses': incoming,
                        'wsrep_last_committed': str(override.get('seqno', 42)),
                    }
                    return F.set_pairs(text, updates)
                if 'mysql.wsrep_cluster_members' in sql:
                    raise ConnectorError("ERROR 1146 (42S02): Table 'mysql.wsrep_cluster_members' doesn't exist")
                if 'performance_schema.pxc_cluster_view' in sql:
                    return pxc_view_rows
                return text

            recorded = F.recorded('pxc-8.4-healthy', edit=node_read)[0]
            orig_recorded_run = recorded.run

            def peers_aware_run(sql, extra_flags=None, timeout=None,
                                orig=orig_recorded_run, node=node, index=index, override=override, **kwargs):
                if "SHOW GLOBAL STATUS LIKE 'wsrep%'" in sql and 'SHOW GLOBAL VARIABLES WHERE' in sql:
                    # galera_peers.READ_SQL combines both SHOWs in one body.
                    if sql.startswith('DELIMITER '):
                        from test_topology_links import answer_evidence
                        v_text = orig(cluster.CLUSTER_TAG + cluster._preflight_variables_sql(),
                                      extra_flags=['--comments'], timeout=timeout)
                        s_text = orig(cluster.CLUSTER_TAG + cluster.WSREP_STATUS_SQL,
                                      extra_flags=['--comments'], timeout=timeout)
                        v_lines = [line for line in v_text.splitlines()
                                   if not line.startswith('myflames_current_user\t')]
                        pairs = {}
                        for line in v_lines + s_text.splitlines():
                            if '\t' in line:
                                k, v = line.split('\t', 1)
                                pairs[k] = v
                        ev_vars = {k: pairs[k] for k in dbops._EVIDENCE_VARIABLES + dbops._EVIDENCE_STATUS if k in pairs}
                        return answer_evidence(sql, extra_flags, timeout,
                                               lambda inner, flags, to: '\n'.join(v_lines) + '\n' + s_text, ev_vars)
                return orig(sql, extra_flags=extra_flags, timeout=timeout, **kwargs)

            recorded.run = peers_aware_run
            client = MemberClient(recorded)
            orig_write = client.run_write

            def detached_aware_write(sql, extra_flags=None, timeout=None, orig=orig_write, c=client):
                if dbops._DETACHED_WSREP_FROM in sql:
                    c.writes.append(sql)
                    return orig(sql.replace(dbops._DETACHED_WSREP_FROM, ''), extra_flags=extra_flags, timeout=timeout)
                return orig(sql, extra_flags=extra_flags, timeout=timeout)

            if version.startswith('5.7'):
                def _write_57(sql, extra_flags=None, timeout=None, orig=orig_write, c=client):
                    out = orig(sql.replace(dbops._DETACHED_WSREP_FROM, ''), extra_flags=extra_flags, timeout=timeout)
                    c.writes[-1] = sql
                    return out
                client.run_write = _write_57
            self.clients[node['host']] = client
            self.store.save('profile', dict(profile, host=node['host']), profile['id'],
                            password='secret-db-%d' % (index + 1), remember=True)
            self.store.record_topology_identity(profile['id'], {'wsrep_node_uuid': node['uuid']})
            profiles.append(self.store.get('profile', profile['id']))
        # Remove the 3rd profile from this topology so only the 2-node group is read.
        if len(self.profiles) > 2:
            self.store.save('profile', dict(self.profiles[2], group=''), self.profiles[2]['id'],
                            password='secret-db-3', remember=True)
        self.profiles = profiles
        self.active, self.target = profiles[0], profiles[1]
        self.connection = dict({k: self.active.get(k) for k in ENDPOINT_FIELDS},
                               profile_id=self.active['id'], group_name='G', password='active-request-secret')
        report = cluster.read_status(self.clients[self.active['host']])
        self.assertEqual(report['galera']['members_source'], 'wsrep_incoming_addresses')
        return report

    def test_pxc_non_primary_routed_bootstrap_writes_one_packet_to_target_only(self):
        for version in ('8.4.11-11.1', '8.0.43-34.1', '5.7.44-48-57'):
            with self.subTest(version=version):
                report = self._pxc_non_primary_group(version=version)
                target_member = next(m for m in report['members'] if m['name'] == 'pxc-2')
                self.assertEqual(target_member['key'], 'node:' + target_member['uuid'])
                self.opened.clear()
                plan = self.plan(action='bootstrap_pc', member_key=target_member['key'])
                self.assertEqual(plan['expect']['target']['profile_id'], self.target['id'])
                self.assertEqual(plan['statements'],
                                 [cluster.CLUSTER_ACTION_TAG + "SET GLOBAL wsrep_provider_options = 'pc.bootstrap=YES';"])
                self.assertEqual(plan['typed_guard'], self.target['name'])
                result = self.apply(plan, action='bootstrap_pc', member_key=target_member['key'])
                self.assertEqual(result['status'], 'done', result)
                self.assertEqual(len(self.clients[self.target['host']].writes), 1)
                self.assertEqual(self.clients[self.active['host']].writes, [])

    def test_pxc_non_primary_routed_bootstrap_refuses_when_peer_primary_or_ahead(self):
        for case, peer_states, reason_rx in (
            ('peer_primary', {'pxc-1': {'component': 'Primary', 'ready': 'ON', 'comment': 'Synced'}}, 'Primary'),
            ('peer_ahead', {'pxc-1': {'seqno': 99}, 'pxc-2': {'seqno': 42}}, 'ahead|42|99'),
        ):
            with self.subTest(case=case):
                report = self._pxc_non_primary_group(peer_states=peer_states)
                target_member = next(m for m in report['members'] if m['name'] == 'pxc-2')
                with self.assertRaisesRegex(ValueError, reason_rx):
                    self.plan(action='bootstrap_pc', member_key=target_member['key'])
                self.assertEqual(len(ui._review_tokens(self.workspace).entries), 0)
                self.assert_no_writes()

    def test_pxc_non_primary_outside_topology_profile_with_same_uuid_is_never_opened(self):
        report = self._pxc_non_primary_group()
        target_member = next(m for m in report['members'] if m['name'] == 'pxc-2')
        # Move target out of group G and create an outside-topology profile with the exact same node UUID.
        self.store.save('profile', dict(self.target, group='OTHER'), self.target['id'],
                        password='secret-outside', remember=True)
        self.store.record_topology_identity(self.target['id'], {'wsrep_node_uuid': target_member['uuid']})
        outside_host = self.target['host']
        self.opened.clear()
        with self.assertRaises(ValueError):
            self.plan(action='bootstrap_pc', member_key=target_member['key'],
                      target_profile_id=self.target['id'])
        self.assertFalse(any(o['host'] == outside_host for o in self.opened),
                         'outside-topology profile must never be opened: %r' % (self.opened,))
        self.assert_no_writes()


class SingleRoutingProbeTests(unittest.TestCase):
    def test_single_connection_refuses_node_switch_between_routing_reads(self):
        scenario = copy.deepcopy(F.SCENARIOS['gr-8.4-two-members'])
        scenario['variables'].update(performance_schema='ON', performance_schema_session_connect_attrs_size='512')
        scenario['tables'].update({
            'performance_schema.session_connect_attrs': [[4, 0]],
            'performance_schema.session_account_connect_attrs': [[4, 0]],
        })

        class SwitchingConnection(F.ScenarioConn):
            def run(self, sql, **kwargs):
                result = super().run(sql, **kwargs)
                # The endpoint switches to another server after login one.
                self.scenario['variables']['server_uuid'] = F.SERVER_UUIDS[1]
                return result

        conn = SwitchingConnection(scenario)
        with self.assertRaisesRegex(ConnectorError, 'Could not read MySQL Router evidence'):
            ui._cluster_routing_probe(conn, cluster, bind_node=False)
        self.assertEqual(len(conn.calls), 2)

    def test_ordinary_single_connection_binds_router_attributes_to_identity_packets(self):
        scenario = copy.deepcopy(F.SCENARIOS['gr-8.4-two-members'])
        scenario['variables'].update(performance_schema='ON', performance_schema_session_connect_attrs_size='512')
        scenario['tables']['performance_schema.session_account_connect_attrs'] = [[4, 1]]
        conn = F.ScenarioConn(scenario)
        probe, _, _ = ui._cluster_routing_probe(conn, cluster)
        self.assertTrue(probe['routed'])
        self.assertEqual(len(conn.calls), 2)
        for sql, flags in conn.calls:
            self.assertIn('myflames_evidence_', sql)
            self.assertIn('--skip-reconnect', flags)

    def test_mariadb_never_reads_mysql_router_attributes(self):
        conn = F.ScenarioConn({'variables': dict(version='11.4.0-MariaDB', version_comment='MariaDB Server',
                                               hostname='db', port='3306', server_id='1')})
        probe, _, _ = ui._cluster_routing_probe(conn, cluster)
        self.assertIsNone(probe['routed'])
        self.assertEqual(len(conn.calls), 1)
        self.assertNotIn('session_account_connect_attrs WHERE', conn.calls[0][0])

    def test_single_connection_preserves_consent_and_failed_login_errors(self):
        from myflames.connector import PartialReadError
        for failure in (connection_groups.ProfileReadError('The topology changed.'),
                        PartialReadError('ERROR 1045 (28000): Access denied', '')):
            for failed_login in (1, 2):
                with self.subTest(failure=type(failure).__name__, failed_login=failed_login):
                    scenario = copy.deepcopy(F.SCENARIOS['gr-8.4-two-members'])
                    scenario['variables'].update(performance_schema='ON',
                                                 performance_schema_session_connect_attrs_size='512')
                    conn = F.ScenarioConn(scenario)
                    original_run = conn.run

                    def run(sql, **kwargs):
                        if len(conn.calls) + 1 == failed_login:
                            raise failure
                        return original_run(sql, **kwargs)

                    with mock.patch.object(conn, 'run', side_effect=run):
                        if isinstance(failure, connection_groups.ProfileReadError):
                            with self.assertRaises(connection_groups.ProfileReadError) as caught:
                                ui._cluster_routing_probe(conn, cluster)
                            self.assertIs(caught.exception, failure)
                        else:
                            with self.assertRaises(ConnectorError) as caught:
                                ui._cluster_routing_probe(conn, cluster)
                            self.assertIs(caught.exception.read_failure, failure)
                            self.assertTrue(reviewed_writes.failed_read_login(caught.exception.read_failure))


class RouterWriteSessionGuardTests(unittest.TestCase):
    def test_router_clause_is_repeated_in_each_sql_write_packet(self):
        plan = {'statements': ['STOP GROUP_REPLICATION;', 'START GROUP_REPLICATION;'],
                'expect': {'engine': 'mysql', 'server': {'server_uuid': F.SERVER_UUIDS[0]},
                           'router_attributes_readable': True}}
        guard = reviewed_writes.session_guard(plan)
        script, _ = dbops.target_guarded_script(guard, plan['statements'])
        packets = guarded_packets(script)
        self.assertEqual(len(packets), 2)
        for prefix, statement, _ in packets:
            self.assertIn(dbops.MYSQL_ROUTER_SESSION_CLAUSE, prefix)
            self.assertIn('PROCESSLIST_ID = CONNECTION_ID()', prefix)
        del plan['expect']['router_attributes_readable']
        self.assertNotIn('session_account_connect_attrs', reviewed_writes.session_guard(plan)[0])

    def test_mariadb_does_not_read_mysql_router_attributes(self):
        conn = types.SimpleNamespace(variables={})
        reader = mock.Mock()
        probe = connection_groups.routing_evidence(conn, dict(version='11.4.0-MariaDB',
                    version_comment='MariaDB Server', performance_schema='ON',
                    performance_schema_session_connect_attrs_size='512'), reader=reader, strict_read=True)
        self.assertNotIn('router_attributes_readable', probe)
        reader.rows.assert_not_called()
        guard = dbops.target_session_guard('mariadb', dict(server_id=1, hostname='db', port=3306))
        self.assertNotIn('session_account_connect_attrs', guard[0])

    def test_shell_router_guard_runs_before_adminapi_on_first_physical_line(self):
        from myflames import shell_guard
        group = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        identity = {'server_uuid': F.SERVER_UUIDS[0],
                    'adminapi': {'kind': 'cluster', 'group_name': group}}
        plan = {'via': 'mysqlsh', 'expect': {'engine': 'mysql', 'server_identity': identity,
                                          'router_attributes_readable': True}}
        guard = reviewed_writes.session_guard(plan)[0]
        self.assertNotIn('\n', guard)
        self.assertIn(dbops.MYSQL_ROUTER_SESSION_CLAUSE, guard)
        for routed in (False, True):
            with self.subTest(routed=routed):
                dba = mock.Mock()
                dba.get_cluster.return_value.status.return_value = {'defaultReplicaSet': {'groupName': group}}
                queries, writes = [], []

                def run_sql(sql):
                    queries.append(sql)
                    return types.SimpleNamespace(fetch_one=lambda: [F.SERVER_UUIDS[0], int(routed)])

                session = types.SimpleNamespace(run_sql=run_sql)
                script = guard + '\nwrites.append("action")\n'
                with mock.patch('builtins.print'):
                    if routed:
                        with self.assertRaisesRegex(RuntimeError, shell_guard.IDENTITY_MISMATCH_MARKER):
                            exec(compile(script, '<string>', 'exec'), dict(session=session, dba=dba, writes=writes))
                        dba.get_cluster.assert_not_called()
                        self.assertEqual(writes, [])
                    else:
                        exec(compile(script, '<string>', 'exec'), dict(session=session, dba=dba, writes=writes))
                        self.assertEqual(writes, ['action'])
                self.assertEqual(len(queries), 1)

    def test_clusterset_private_marker_rebuild_keeps_router_guard(self):
        import test_cluster_shell as fixtures
        from myflames import cluster_shell, shell_guard
        report = fixtures.action_report('ic-8.4-clusterset-replica')
        plan = cluster.plan_action(report, 'check_clusterset', checks=fixtures.CHECKS)
        plan['expect']['router_attributes_readable'] = True
        guard = reviewed_writes.session_guard(plan)[0]
        identity = cluster_shell._clusterset_identity(guard + '\n' + plan['statements'][0], full=True)
        self.assertTrue(identity['router_attributes_readable'])
        self.assertEqual(shell_guard.target_session_guard(identity), [guard])


if __name__ == '__main__':
    unittest.main()
