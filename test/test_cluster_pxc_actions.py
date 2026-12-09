"""PXC reviewed actions and Group bootstrap comparisons.

The PXC 8.4 replies are recorded. The 8.0 version, maintenance setting,
transition period and non-Primary states are explicit derived inputs, not
claims of a live PXC 8.0 run. Only connection I/O and L1's pending pure
bootstrap_guard are faked; classification, grants, identity and reviewed
execution remain real.
"""
import copy
import os
import subprocess
import unittest
from unittest import mock

import _cluster_fixtures as F
from myflames import cluster as m, dbops, galera_recovery
from myflames.connector import ConnectorError, MySQLConnection
from test_cluster_actions import Home, Writes, local
from test_cluster_privileges import GrantsClient, statement


CODERSHIP_MIN_MSG = 'Galera Cluster for MySQL actions require MySQL 8.0 or 8.4.'
OUTSIDE_GROUP = ('Other nodes were not compared: this is not a topology. '
                 'Bootstrap only the most advanced node.')
GALERA_ACTIONS = {'desync_node', 'resync_node', 'bootstrap_pc'}
MAINT_ACTIONS = {'maint_on', 'maint_off'}


def connector_timeout():
    """Run the connector's real timeout conversion, replacing only process I/O."""
    conn = object.__new__(MySQLConnection)
    conn.query_timeout = 40
    conn.password = None
    with mock.patch.object(conn, '_run_write', side_effect=subprocess.TimeoutExpired('test-client', 40)):
        try:
            conn.run_write("SET GLOBAL pxc_maint_mode = 'MAINTENANCE';", timeout=40)
        except ConnectorError as exc:
            return exc
    raise AssertionError('The connector must raise its write timeout')


class PxcConnection(Writes):
    """Replay a node whose maintained state changes only at the recorded send."""

    def __init__(self, version='8.4.11-11.1', mode='DISABLED', period='10',
                 donor=False, non_primary=False, fail=None, after_mode=None,
                 local_state_comment=None, wsrep_ready=None):
        self.variables = {'version': version, 'pxc_maint_mode': mode,
                          'pxc_maint_transition_period': period}
        self.status = {}
        if non_primary:
            self.status.update(wsrep_cluster_status='non-Primary', wsrep_ready='OFF')
        if local_state_comment is not None:
            self.status['wsrep_local_state_comment'] = local_state_comment
        if wsrep_ready is not None:
            self.status['wsrep_ready'] = wsrep_ready
        self.after_mode = after_mode
        self.timeouts = []
        self.read_count_at_send = None
        conn, _ = F.recorded('pxc-8.4-donor' if donor else 'pxc-8.4-healthy', edit=self.edit)
        super(PxcConnection, self).__init__(conn, fail=fail)

    def edit(self, sql, text, count):
        if F.VARIABLES in sql:
            return F.set_pairs(text, self.variables)
        if F.WSREP in sql:
            return F.set_pairs(text, self.status)
        return text

    def run_write(self, sql, extra_flags=None, timeout=None):
        self.timeouts.append(timeout)
        self.read_count_at_send = len(self.conn.calls)
        if self.after_mode is not None:
            self.variables['pxc_maint_mode'] = self.after_mode
        return super(PxcConnection, self).run_write(sql, extra_flags=extra_flags, timeout=timeout)


def catalog(report, checks=None):
    return {entry['id']: entry for entry in
            m.available_actions(report, local(report)['key'], checks=checks)}


def prepare(conn, action, group_checks=None):
    report, checks = m.prepare_action(conn, action, group_checks=group_checks)
    return report, checks, m.plan_action(report, action, local(report)['key'], checks)


def comparison(positions=(), refuse=(), warn=()):
    return {'refuse': list(refuse), 'warn': list(warn), 'positions': copy.deepcopy(list(positions))}


class TestPxcActionCatalog(Home):
    def test_catalog_for_pxc_80_and_84(self):
        for version in ('8.0.43-34.1', '8.4.11-11.1'):
            with self.subTest(version=version):
                report = m.read_status(PxcConnection(version=version))
                actions = catalog(report)
                self.assertEqual(set(actions), GALERA_ACTIONS | MAINT_ACTIONS)
                self.assertEqual({aid for aid, entry in actions.items() if entry['enabled']},
                                 {'desync_node', 'maint_on'})
                self.assertEqual(actions['maint_on']['label'], 'Start maintenance…')
                self.assertEqual(actions['maint_off']['label'], 'End maintenance…')
                self.assertEqual(report['kind'], 'pxc')
                self.assertTrue(report._galera_bound)
                self.assertIsNone(report['galera']['wsrep_on'], 'PXC has no global wsrep_on')
                donor = m.read_status(PxcConnection(version=version, donor=True))
                self.assertTrue(catalog(donor)['resync_node']['enabled'])
                isolated = m.read_status(PxcConnection(version=version, non_primary=True))
                self.assertTrue(catalog(isolated)['bootstrap_pc']['enabled'])

    def test_maintenance_transitions_and_shutdown_refusals(self):
        for mode, enabled in (('DISABLED', 'maint_on'), ('MAINTENANCE', 'maint_off'),
                              ('SHUTDOWN', None), (None, None), ('unexpected', None)):
            with self.subTest(mode=mode):
                report = m.read_status(PxcConnection(mode=mode))
                actions = catalog(report)
                for aid in MAINT_ACTIONS:
                    self.assertEqual(actions[aid]['enabled'], aid == enabled)
                    if aid != enabled:
                        self.assertTrue(actions[aid]['why_not'])
                if mode == 'SHUTDOWN':
                    self.assertTrue(all('SHUTDOWN' in actions[aid]['why_not'] for aid in MAINT_ACTIONS))
                    for aid in MAINT_ACTIONS:
                        with self.assertRaisesRegex(ValueError, 'SHUTDOWN'):
                            m.plan_action(report, aid, local(report)['key'])

    def test_maintenance_period_missing_invalid_or_above_cap(self):
        for period in (None, '', '-1', '1.5', 'nan', '601', '3600'):
            with self.subTest(period=period):
                report = m.read_status(PxcConnection(period=period))
                action = catalog(report)['maint_on']
                self.assertFalse(action['enabled'])
                self.assertIn('pxc_maint_transition_period', action['why_not'])
                with self.assertRaises(ValueError) as refused:
                    m.plan_action(report, 'maint_on', local(report)['key'])
                if period in ('601', '3600'):
                    self.assertIn('pxc_maint_transition_period is %s s. Lower it to 600 or less, then Refresh.'
                                  % period, str(refused.exception))

    def test_end_maintenance_does_not_wait_for_transition_period(self):
        report, _, plan = prepare(PxcConnection(mode='MAINTENANCE', period='3600'), 'maint_off')
        self.assertTrue(catalog(report)['maint_off']['enabled'])
        self.assertEqual(plan['statements'], [m.CLUSTER_ACTION_TAG + "SET GLOBAL pxc_maint_mode = 'DISABLED';"])
        self.assertEqual(plan['expect']['pxc_maint_mode'], 'MAINTENANCE')

    def test_other_group_member_requires_its_own_read(self):
        report = m.read_status(PxcConnection())
        other = next(member for member in report['members'] if not member['local'])
        actions = m.available_actions(report, other['key'])
        self.assertFalse(any(entry['enabled'] for entry in actions))
        for aid in MAINT_ACTIONS:
            with self.assertRaises(ValueError):
                m.plan_action(report, aid, other['key'])

    def test_unbound_pxc_report_enables_no_action(self):
        with mock.patch.object(m, '_bind_galera_identity'):
            report = m.read_status(PxcConnection())
        self.assertFalse(report._galera_bound)
        self.assertFalse(any(entry['enabled'] for entry in catalog(report).values()))
        for aid in GALERA_ACTIONS | MAINT_ACTIONS:
            with self.assertRaises(ValueError):
                m.plan_action(report, aid, local(report)['key'])

    def test_missing_or_nonboolean_binding_enables_no_galera_action_or_route_identity(self):
        for fixture in ('pxc-8.4-healthy', 'pxc-8.4-donor', 'galera-11.8-healthy', 'galera-11.8-donor',
                        'galera-11.8-non-primary'):
            bound = F.report(fixture)
            for binding in ('missing', None, False, 0, 1, 'true'):
                with self.subTest(fixture=fixture, binding=binding):
                    report = dict(bound) if binding == 'missing' else copy.deepcopy(bound)
                    if binding != 'missing':
                        report._galera_bound = binding
                    actions = catalog(report)
                    self.assertTrue(actions)
                    self.assertFalse(any(entry['enabled'] for entry in actions.values()))
                    self.assertEqual(m.target_server_identity(report), {'wsrep_node_uuid': None})
                    self.assertIsNone(m._server_identity(report)['server']['wsrep_gcomm_uuid'])
                    for aid in actions:
                        with self.assertRaises(ValueError):
                            m.plan_action(report, aid, local(report)['key'])
                        # Refuse before any SQL, including privilege/evidence reads.
                        with self.assertRaisesRegex(ValueError, 'could not be bound'):
                            m.action_checks(None, report, aid)

    def test_codership_mysql_8_catalog_is_enabled_and_pre_8_disabled(self):
        report = F.report('galera-mysql-8.4-healthy')
        actions = catalog(report)
        self.assertEqual(set(actions), GALERA_ACTIONS)
        self.assertTrue(actions['desync_node']['enabled'], actions['desync_node'])
        self.assertFalse(actions['resync_node']['enabled'])
        self.assertFalse(actions['bootstrap_pc']['enabled'])
        self.assertIn('non-Primary', actions['bootstrap_pc']['why_not'])

        for version in ('5.7.44', '5.6.51', '8.5.0', '9.0.0', ''):
            with self.subTest(version=version):
                unsupported = copy.deepcopy(report)
                unsupported['server_version'] = version
                unsupported_actions = catalog(unsupported)
                self.assertEqual(set(unsupported_actions), GALERA_ACTIONS)
                self.assertFalse(any(entry['enabled'] for entry in unsupported_actions.values()))
                self.assertEqual({entry['why_not'] for entry in unsupported_actions.values()}, {CODERSHIP_MIN_MSG})
                self.assertTrue(all(entry['missing_privileges'] == [] for entry in unsupported_actions.values()))
                self.assertTrue(all(entry['grant_sql'] is None for entry in unsupported_actions.values()))
                self.assertTrue(all(entry['privileges_unreadable'] is False for entry in unsupported_actions.values()))
                for aid in GALERA_ACTIONS:
                    with self.assertRaisesRegex(ValueError, 'require MySQL 8.0 or 8.4'):
                        m.plan_action(unsupported, aid, local(unsupported)['key'])

    def test_resync_description_does_not_claim_to_wait_for_catchup(self):
        for conn in (Writes(F.conn('galera-11.8-donor')), PxcConnection(donor=True)):
            with self.subTest(engine=conn.server_version()):
                _, _, plan = prepare(conn, 'resync_node')
                text = plan['description']
                for phrase in ('returns', 'rejoin flow control', 'Joined', 'queue', 'Synced'):
                    self.assertIn(phrase, text)
                self.assertNotIn('waits until', text)
                self.assertEqual(plan['statements'], [m.CLUSTER_ACTION_TAG + 'SET GLOBAL wsrep_desync = OFF;'])


class TestPxcActionPrivileges(Home):
    def test_pxc_80_and_84_accept_super_or_system_variables_admin(self):
        for version in ('8.0.43-34.1', '8.4.11-11.1'):
            for privilege in ('SUPER', 'SYSTEM_VARIABLES_ADMIN', 'USAGE'):
                with self.subTest(version=version, privilege=privilege):
                    conn = GrantsClient('pxc-8.4-healthy', grants=[statement([privilege])], variables={
                        'version': version, 'pxc_maint_transition_period': '10'})
                    report = m.read_status(conn)
                    for aid in ('desync_node', 'maint_on'):
                        checks = m.action_checks(conn, report, aid)
                        action = catalog(report, checks)[aid]
                        self.assertEqual(action['missing_privileges'],
                                         [['SYSTEM_VARIABLES_ADMIN', 'SUPER']] if privilege == 'USAGE' else [])
                        self.assertEqual(action['enabled'], privilege != 'USAGE')
                        if privilege == 'USAGE':
                            self.assertIn('Needs SYSTEM_VARIABLES_ADMIN or SUPER.', action['why_not'])

    def test_each_galera_variable_uses_versioned_set_global_privileges(self):
        report = m.read_status(PxcConnection())
        for version, expected in (('5.7.44', ('SUPER',)),
                                  ('8.0.43', ('SYSTEM_VARIABLES_ADMIN', 'SUPER')),
                                  ('8.4.11', ('SYSTEM_VARIABLES_ADMIN', 'SUPER'))):
            report['server_version'] = version
            for aid in GALERA_ACTIONS | MAINT_ACTIONS:
                with self.subTest(version=version, action=aid):
                    needs, runtime = m._privilege_requirements(report, {'id': aid, 'via': 'sql'})
                    self.assertEqual(needs, [(expected, None, False)])
                    self.assertFalse(runtime)


class TestPxcActionExecution(Home):
    def test_desync_resync_and_bootstrap_use_review_guard_and_audit(self):
        from _reviewed_replay import guarded_packets
        from myflames.workspace_store import WorkspaceStore
        store = WorkspaceStore(os.path.join(self.tmp.name, 'pxc-audit.sqlite3'))
        for aid, options in (('desync_node', {}), ('resync_node', {'donor': True}),
                             ('bootstrap_pc', {'non_primary': True})):
            with self.subTest(action=aid):
                conn = PxcConnection(**options)
                _, _, plan = prepare(conn, aid)
                audit = dbops.AuditTrail(store, 'cluster_action', 'ui')
                result = m.execute_action(conn, plan, audit=audit, typed=plan.get('typed_guard'))
                self.assertEqual(result['status'], 'done', result)
                self.assertEqual(len(conn.writes), 1)
                self.assertEqual([(guard, sql) for guard, sql, _ in guarded_packets(conn.writes[0])],
                                 [(result['session_guard'][0], dbops.split_statements(sql)[0]['text'])
                                  for sql in plan['statements']])
                record = next(row for row in dbops.audit_report(store)['records'] if row['id'] == audit.id)
                self.assertEqual((record['status'], record['connection']['engine']), ('ok', 'mysql'))

    def test_period_binds_review_and_sets_actual_send_limit(self):
        for period in ('0', '10', '120', '600'):
            with self.subTest(period=period):
                conn = PxcConnection(period=period, after_mode='MAINTENANCE')
                report, _, plan = prepare(conn, 'maint_on')
                self.assertEqual(plan['timeout_s'], int(period) + 30)
                self.assertEqual(plan['expect']['pxc_maint_transition_period'], int(period))
                self.assertEqual(plan['expect']['pxc_maint_mode'], 'DISABLED')
                self.assertEqual(plan['expect']['server']['server_uuid'], report['server']['server_uuid'])
                self.assertEqual(plan['expect']['server']['wsrep_gcomm_uuid'], report['galera']['gcomm_uuid'])
                self.assertEqual(plan['statements'],
                                 [m.CLUSTER_ACTION_TAG + "SET GLOBAL pxc_maint_mode = 'MAINTENANCE';"])
                result = m.execute_action(conn, plan, typed=plan.get('typed_guard'))
                self.assertEqual(result['status'], 'done', result)
                self.assertEqual(conn.timeouts, [int(period) + 30])
                self.assertEqual(result['after']['pxc_maint_mode'], 'MAINTENANCE')

    def test_changed_period_or_mode_refuses_before_send(self):
        for setting, value in (('pxc_maint_transition_period', '11'), ('pxc_maint_mode', 'SHUTDOWN')):
            with self.subTest(setting=setting):
                conn = PxcConnection()
                _, _, plan = prepare(conn, 'maint_on')
                conn.variables[setting] = value
                result = m.execute_action(conn, plan, typed=plan.get('typed_guard'))
                self.assertEqual(result['status'], 'refused', result)
                self.assertIn('nothing was sent', result['message'].lower())
                self.assertEqual(conn.writes, [])

    def test_maintenance_timeout_is_judged_from_bound_readback(self):
        for mode, outcome in (('MAINTENANCE', 'done'), ('DISABLED', 'unknown'), (None, 'unknown')):
            with self.subTest(mode=mode):
                conn = PxcConnection(fail=connector_timeout())
                _, _, plan = prepare(conn, 'maint_on')
                original_send = conn.run_write

                def send(sql, extra_flags=None, timeout=None):
                    conn.variables['pxc_maint_mode'] = mode
                    return original_send(sql, extra_flags=extra_flags, timeout=timeout)

                conn.run_write = send
                result = m.execute_action(conn, plan, typed=plan.get('typed_guard'))
                self.assertEqual(result['status'], outcome, result)
                self.assertEqual(len(conn.writes), 1, 'A timeout never retries the write')
                if mode == 'MAINTENANCE':
                    self.assertEqual(result['after']['pxc_maint_mode'], mode)
                after_reads = conn.conn.calls[conn.read_count_at_send:]
                self.assertTrue(after_reads, 'A timeout must trigger a verification read')
                self.assertTrue(all('myflames_evidence_' in sql for sql, _ in after_reads),
                                'Verification must retain identity evidence')

    def test_timeout_readback_from_another_server_cannot_confirm_success(self):
        conn = PxcConnection(fail=connector_timeout())
        _, _, plan = prepare(conn, 'maint_on')
        original_send = conn.run_write

        def send(sql, extra_flags=None, timeout=None):
            conn.variables.update(pxc_maint_mode='MAINTENANCE',
                                  server_uuid='a1234567-1111-2222-3333-444444444444')
            return original_send(sql, extra_flags=extra_flags, timeout=timeout)

        conn.run_write = send
        result = m.execute_action(conn, plan, typed=plan.get('typed_guard'))
        self.assertEqual(result['status'], 'unknown', result)
        self.assertIsNone(result['after'])
        self.assertEqual(len(conn.writes), 1)

    def test_confirmed_maintenance_timeout_finishes_the_same_audit_record(self):
        from myflames.workspace_store import WorkspaceStore
        store = WorkspaceStore(os.path.join(self.tmp.name, 'pxc-timeout-audit.sqlite3'))
        conn = PxcConnection(after_mode='MAINTENANCE', fail=connector_timeout())
        _, _, plan = prepare(conn, 'maint_on')
        audit = dbops.AuditTrail(store, 'cluster_action', 'ui')
        result = m.execute_action(conn, plan, audit=audit, typed=plan.get('typed_guard'))
        self.assertEqual(result['status'], 'done', result)
        records = dbops.audit_report(store)['records']
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['status'], 'ok')
        self.assertEqual(records[0]['after']['pxc_maint_mode'], 'MAINTENANCE')


class TestBootstrapPeerConsumption(Home):
    def guard(self, result):
        patcher = mock.patch.object(galera_recovery, 'bootstrap_guard', return_value=result, create=True)
        guard = patcher.start()
        self.addCleanup(patcher.stop)
        return guard

    def test_guard_receives_bound_local_identity_rows_and_component_members(self):
        conn = PxcConnection(non_primary=True)
        state_uuid = 'a1234567-1111-2222-3333-444444444444'
        conn.status.update(wsrep_local_state_uuid=state_uuid, wsrep_last_committed='9007199254740993',
                           wsrep_local_recv_queue='3')
        rows = [{'profile_id': 'peer', 'outcome': 'read', 'gcomm_uuid': 'b1234567-1111-2222-3333-444444444444'}]
        provider = mock.Mock(return_value=rows)
        guard = self.guard(comparison())
        report, _, _ = prepare(conn, 'bootstrap_pc', lambda: {'bootstrap_peers': provider})
        provider.assert_called_once_with()
        guard.assert_called_once()
        own, supplied_rows, members = guard.call_args[0]
        self.assertEqual(own, {'state_uuid': state_uuid, 'last_committed': '9007199254740993',
                               'recv_queue': 3,
                               'gcomm_uuid': report['galera']['gcomm_uuid']})
        self.assertEqual(supplied_rows, rows)
        self.assertEqual({(member['name'], member['uuid']) for member in members},
                         {(member['name'], member['uuid']) for member in report['members']})
        self.assertTrue(all('profile_id' in member for member in members))

    def test_bound_local_receive_queue_refuses_bootstrap_until_drained(self):
        reason = ('This node is still applying 3 queued write sets; '
                  'wait until it reaches 0, then review again.')
        for queued in (3, 0):
            with self.subTest(queued=queued):
                conn = PxcConnection(non_primary=True)
                conn.status['wsrep_local_recv_queue'] = str(queued)
                report, checks = m.prepare_action(conn, 'bootstrap_pc',
                    group_checks=lambda: {'bootstrap_peers': lambda: []})
                self.assertTrue(report._galera_bound)
                self.assertEqual(report['galera']['metrics']['local_recv_queue'], queued)
                action = catalog(report, checks)['bootstrap_pc']
                self.assertEqual(action['enabled'], queued == 0, action)
                if queued:
                    self.assertEqual(action['why_not'], reason)
                    with self.assertRaisesRegex(ValueError, 'still applying 3 queued write sets'):
                        m.plan_action(report, 'bootstrap_pc', local(report)['key'], checks)
                else:
                    plan = m.plan_action(report, 'bootstrap_pc', local(report)['key'], checks)
                    self.assertEqual(plan['action'], 'bootstrap_pc')
                self.assertEqual(conn.writes, [])

    def test_ahead_peer_first_refusal_disables_bootstrap(self):
        reason = 'pxc-2 is ahead: seqno 42, this node 41. Bootstrap pxc-2 instead.'
        provider = mock.Mock(return_value=[{'profile_id': 'peer', 'outcome': 'read'}])
        self.guard(comparison(refuse=[reason, 'Another component is Primary.']))
        conn = PxcConnection(non_primary=True)
        report, checks = m.prepare_action(conn, 'bootstrap_pc', group_checks=lambda: {'bootstrap_peers': provider})
        action = catalog(report, checks)['bootstrap_pc']
        self.assertFalse(action['enabled'])
        self.assertEqual(action['why_not'], reason)
        with self.assertRaisesRegex(ValueError, 'pxc-2 is ahead'):
            m.plan_action(report, 'bootstrap_pc', local(report)['key'], checks)
        self.assertEqual(conn.writes, [])

    def test_component_profile_ids_come_from_group_identity_not_peer_rows(self):
        conn = PxcConnection(non_primary=True)
        report = m.read_status(conn)
        profiles = [{'id': 'saved-%d' % index, 'name': member['name'], 'host': member['host'],
                     'port': member['port'], 'group': 'G', 'remember_password': True,
                     'topology_identity': {'wsrep_node_uuid': member['uuid']}}
                    for index, member in enumerate(report['members'])]
        active = next(profile for profile in profiles if profile['name'] == local(report)['name'])
        peer_uuid = next(member['uuid'] for member in report['members'] if not member['local'])
        rows = [{'profile_id': 'do-not-route-here', 'outcome': 'outside_view', 'gcomm_uuid': peer_uuid}]
        guard = self.guard(comparison())
        prepare(conn, 'bootstrap_pc', lambda: {'bootstrap_peers': lambda: rows,
                'group_name': 'G', 'group_profiles': profiles, 'current_profile': active})
        _, passed_rows, members = guard.call_args[0]
        self.assertEqual(passed_rows, rows, 'Unread rows remain available to the guard for warnings')
        expected = {profile['topology_identity']['wsrep_node_uuid']: profile['id'] for profile in profiles}
        self.assertEqual({member['uuid']: member['profile_id'] for member in members}, expected)
        self.assertNotIn('do-not-route-here', [member['profile_id'] for member in members])

    def test_unread_peer_warning_and_exact_positions_are_bound_in_plan(self):
        warning = 'pxc-3 was not compared: no saved connection in this topology.'
        positions = [{'profile_id': 'peer', 'gcomm_uuid': 'b1234567-1111-2222-3333-444444444444',
                      'last_committed': '9007199254740993', 'cluster_status': 'non-Primary'}]
        self.guard(comparison(positions, warn=[warning]))
        _, _, plan = prepare(PxcConnection(non_primary=True), 'bootstrap_pc',
                             lambda: {'bootstrap_peers': lambda: []})
        self.assertIn(warning, plan['warnings'])
        self.assertNotIn(OUTSIDE_GROUP, plan['warnings'])
        self.assertEqual(plan['expect']['peer_positions'], positions)

    def test_peer_positions_are_read_again_and_changed_positions_send_nothing(self):
        first = [{'profile_id': 'peer', 'gcomm_uuid': 'b1234567-1111-2222-3333-444444444444',
                  'last_committed': '40', 'cluster_status': 'non-Primary'}]
        second = copy.deepcopy(first)
        second[0]['last_committed'] = '41'
        guard = self.guard(comparison())
        guard.side_effect = [comparison(first), comparison(second)]
        provider = mock.Mock(return_value=[])
        group = lambda: {'bootstrap_peers': provider}
        conn = PxcConnection(non_primary=True)
        _, _, plan = prepare(conn, 'bootstrap_pc', group)
        result = m.execute_action(conn, plan, typed=plan['typed_guard'], group_checks=group)
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(guard.call_count, 2)
        self.assertEqual(result['status'], 'refused', result)
        self.assertIn('nothing was sent', result['message'].lower())
        self.assertEqual(conn.writes, [])

    def test_bootstrap_outside_group_warns_without_loading_guard(self):
        guard = self.guard(comparison())
        _, _, plan = prepare(PxcConnection(non_primary=True), 'bootstrap_pc')
        self.assertIn(OUTSIDE_GROUP, plan['warnings'])
        guard.assert_not_called()

    def test_other_actions_never_read_bootstrap_peers(self):
        provider = mock.Mock(side_effect=AssertionError('No convenience peer reads'))
        for aid in ('desync_node', 'maint_on'):
            with self.subTest(action=aid):
                prepare(PxcConnection(), aid, lambda: {'bootstrap_peers': provider})
        provider.assert_not_called()

    def test_unbound_bootstrap_cannot_open_peer_connections(self):
        provider = mock.Mock(side_effect=AssertionError('Unbound evidence must not open peers'))
        with mock.patch.object(m, '_bind_galera_identity'):
            with self.assertRaises(ValueError):
                prepare(PxcConnection(non_primary=True), 'bootstrap_pc', lambda: {'bootstrap_peers': provider})
        provider.assert_not_called()


class CodershipConnection(Writes):
    """Derived Codership Galera Cluster for MySQL 8.x replay connection."""

    def __init__(self, version='8.0.42', donor=False, non_primary=False, wsrep_on='ON',
                 status_overrides=None):
        self.variables = {
            'version': version,
            'version_comment': 'Galera Cluster for MySQL',
            'wsrep_on': wsrep_on,
        }
        self.status = {}
        if non_primary:
            self.status.update(wsrep_cluster_status='non-Primary', wsrep_ready='OFF')
        if status_overrides:
            self.status.update(status_overrides)
        conn, _ = F.recorded('pxc-8.4-donor' if donor else 'pxc-8.4-healthy', edit=self.edit)
        super(CodershipConnection, self).__init__(conn)

    def edit(self, sql, text, count):
        if F.VARIABLES in sql:
            return F.set_pairs(text, self.variables)
        if F.WSREP in sql:
            return F.set_pairs(text, self.status)
        if 'SHOW GLOBAL STATUS WHERE Variable_name IN' in sql and self.status:
            return F.set_pairs(text, {k: v for k, v in self.status.items()
                                      if k in ('wsrep_gcomm_uuid', 'wsrep_connected', 'wsrep_cluster_size')})
        return text

    def run(self, sql, extra_flags=None, timeout=None, **kwargs):
        if 'mysql_innodb_cluster_metadata.schema_version' in sql:
            raise ConnectorError("ERROR 1146 (42S02): Table 'mysql_innodb_cluster_metadata.schema_version' doesn't exist")
        if 'mysql_innodb_cluster_metadata' in sql:
            for line in super(CodershipConnection, self).run(m.CLUSTER_TAG + m._preflight_variables_sql()).splitlines():
                if line.startswith('server_uuid\t'):
                    return line.split('\t', 1)[1] + '\n'
        return super(CodershipConnection, self).run(sql, extra_flags=extra_flags, timeout=timeout, **kwargs)


class TestCodershipActions(Home):
    def test_codership_80_and_84_catalog_privileges_and_execution(self):
        from _reviewed_replay import guarded_packets
        from myflames.workspace_store import WorkspaceStore
        store = WorkspaceStore(os.path.join(self.tmp.name, 'codership-audit.sqlite3'))
        for version in ('8.0.42', '8.4.6'):
            for aid, opts, want_sql in (
                ('desync_node', {}, 'SET GLOBAL wsrep_desync = ON;'),
                ('resync_node', {'donor': True}, 'SET GLOBAL wsrep_desync = OFF;'),
                ('bootstrap_pc', {'non_primary': True}, "SET GLOBAL wsrep_provider_options = 'pc.bootstrap=YES';"),
            ):
                with self.subTest(version=version, action=aid):
                    conn = CodershipConnection(version=version, **opts)
                    report, _, plan = prepare(conn, aid)
                    self.assertEqual((report['kind'], report['engine']), ('galera', 'mysql'))
                    self.assertEqual(plan['statements'], [m.CLUSTER_ACTION_TAG + want_sql])
                    audit = dbops.AuditTrail(store, 'cluster_action', 'ui')
                    result = m.execute_action(conn, plan, audit=audit, typed=plan.get('typed_guard'))
                    self.assertEqual(result['status'], 'done', result)
                    self.assertEqual(len(conn.writes), 1)
                    self.assertEqual([(guard, sql) for guard, sql, _ in guarded_packets(conn.writes[0])],
                                     [(result['session_guard'][0], dbops.split_statements(sql)[0]['text'])
                                      for sql in plan['statements']])

    def test_codership_8_accepts_system_variables_admin_or_super(self):
        for privilege in ('SUPER', 'SYSTEM_VARIABLES_ADMIN', 'USAGE'):
            with self.subTest(privilege=privilege):
                conn = GrantsClient('pxc-8.4-healthy', grants=[statement([privilege])], variables={
                    'version': '8.0.42', 'version_comment': 'Galera Cluster for MySQL', 'wsrep_on': 'ON'})
                report = m.read_status(conn)
                checks = m.action_checks(conn, report, 'desync_node')
                action = catalog(report, checks)['desync_node']
                self.assertEqual(action['missing_privileges'],
                                 [['SYSTEM_VARIABLES_ADMIN', 'SUPER']] if privilege == 'USAGE' else [])
                self.assertEqual(action['enabled'], privilege != 'USAGE')

    def test_codership_wsrep_on_off_disables_actions(self):
        # Connected Codership node with global wsrep_on=OFF reports kind='galera',
        # never falls through to Group Replication, and disables all actions.
        conn = CodershipConnection(version='8.0.42', wsrep_on='OFF')
        report = m.read_status(conn)
        self.assertEqual((report['kind'], report['engine']), ('galera', 'mysql'))
        self.assertTrue(report['available'])
        self.assertEqual(report['galera']['wsrep_on'], 'OFF')
        self.assertTrue(report._galera_bound)
        actions = catalog(report)
        self.assertFalse(any(entry['enabled'] for entry in actions.values()))
        self.assertIn('Galera replication is not enabled', actions['desync_node']['why_not'])

        # Connected Codership node with wsrep_on=OFF and hidden/missing gcomm UUID stays unbound Galera.
        unbound_conn = CodershipConnection(version='8.0.42', wsrep_on='OFF',
                                           status_overrides={'wsrep_gcomm_uuid': None})
        unbound = m.read_status(unbound_conn)
        self.assertEqual(unbound['kind'], 'galera')
        self.assertFalse(unbound._galera_bound)
        self.assertFalse(any(entry['enabled'] for entry in catalog(unbound).values()))

        # Disconnected Codership node with wsrep_on=OFF reports disconnected provider, not GR.
        off_conn = CodershipConnection(
            version='8.0.42', wsrep_on='OFF',
            status_overrides={'wsrep_gcomm_uuid': None, 'wsrep_connected': 'OFF', 'wsrep_cluster_size': '0'})
        off_report = m.read_status(off_conn)
        self.assertEqual(off_report['kind'], 'none')
        self.assertIn('wsrep_on is OFF, and the Galera provider', off_report['message'])

    def test_codership_unsupported_versions_skip_grants_and_refuse_at_plan_and_execute(self):
        for version in ('5.7.44', '8.5.0', '9.0.0'):
            for grants_mode in ('usage', 'unreadable'):
                with self.subTest(version=version, grants_mode=grants_mode):
                    grants = [statement(['USAGE'])] if grants_mode == 'usage' else None
                    conn = GrantsClient('pxc-8.4-healthy', grants=grants, variables={
                        'version': version, 'version_comment': 'Galera Cluster for MySQL', 'wsrep_on': 'ON'})
                    report = m.read_status(conn)
                    with mock.patch.object(dbops, 'read_grants', wraps=dbops.read_grants) as rg:
                        actions = catalog(report)
                    rg.assert_not_called()
                    self.assertEqual(set(actions), GALERA_ACTIONS)
                    for entry in actions.values():
                        self.assertFalse(entry['enabled'])
                        self.assertEqual(entry['why_not'], CODERSHIP_MIN_MSG)
                        self.assertEqual(entry['missing_privileges'], [])
                        self.assertIsNone(entry['grant_sql'])
                        self.assertFalse(entry['privileges_unreadable'])
                    with self.assertRaisesRegex(ValueError, 'require MySQL 8.0 or 8.4'):
                        m.plan_action(report, 'desync_node', local(report)['key'])

        # Refusal also holds at execute_action for pre-8.0, 8.5.0 and 9.0.0.
        for bad_version in ('5.7.44', '8.5.0', '9.0.0'):
            with self.subTest(execute_version=bad_version):
                ok_conn = CodershipConnection(version='8.0.42')
                _, _, plan = prepare(ok_conn, 'desync_node')
                bad_conn = CodershipConnection(version=bad_version)
                # Case 1: server version changed between review and execute.
                res_changed = m.execute_action(bad_conn, plan)
                self.assertEqual(res_changed['status'], 'refused')
                self.assertEqual(bad_conn.writes, [])
                # Case 2: reviewed plan claims the unsupported version directly.
                crafted = copy.deepcopy(plan)
                crafted['expect']['server_version'] = bad_version
                res_crafted = m.execute_action(bad_conn, crafted)
                self.assertEqual(res_crafted['status'], 'refused')
                self.assertIn('require MySQL 8.0 or 8.4', res_crafted['message'])
                self.assertEqual(bad_conn.writes, [])


class TestPxc57DetachedWsrepFallback(Home):
    ERR_1047 = "mysql client exited 1: ERROR 1047 (08S01) at line 2: WSREP has not yet prepared node for application use"

    def test_target_guarded_script_detached_wsrep_marker_and_extraction(self):
        guard = dbops.target_session_guard('mysql', {
            'server_uuid': '11111111-2222-3333-4444-555555555555',
            'wsrep_gcomm_uuid': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
        })
        script, lines = dbops.target_guarded_script(
            guard, ["SET GLOBAL wsrep_provider_options = 'pc.bootstrap=YES';"], detached_wsrep=True)
        self.assertIn(dbops._DETACHED_WSREP_FROM, script)
        self.assertEqual(dbops.target_script_markers(script), lines.markers)

    def test_evidence_and_grants_fallback_on_detached_wsrep_1047(self):
        from myflames.connector import PartialReadError
        calls = []
        values = {
            'server_uuid': '11111111-2222-3333-4444-555555555555',
            'version': '5.7.44-48-57',
            'version_comment': 'Percona XtraDB Cluster (GPL)',
            'wsrep_provider': '/usr/lib64/galera3/libgalera_smm.so',
            'wsrep_gcomm_uuid': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
            'wsrep_connected': 'ON',
            'wsrep_cluster_size': '1',
        }

        class DetachedFake(object):
            password = None
            def run(self, sql, extra_flags=None, **kwargs):
                calls.append(sql)
                if "SELECT 'myflames_evidence_" in sql and dbops._DETACHED_WSREP_FROM not in sql:
                    raise PartialReadError(TestPxc57DetachedWsrepFallback.ERR_1047, "")
                import re as _re
                m_ev = _re.search(r"SELECT '(myflames_evidence_[0-9a-f]{32})'", sql)
                prefix = ''.join('%s\t%s\n' % (k, v) for k, v in values.items()) + m_ev.group(1) + '\n'
                if 'myflames_grants_begin' in sql:
                    if dbops._DETACHED_WSREP_FROM not in sql:
                        raise PartialReadError(TestPxc57DetachedWsrepFallback.ERR_1047, prefix)
                    return prefix + (
                        "myflames_grants_begin\tmf@%\tmf@%\t5.7.44-48-57\t7\t1\tpxc-1\t3306\n"
                        "server_uuid\t11111111-2222-3333-4444-555555555555\n"
                        "myflames_grants_rows\n"
                        "GRANT SUPER ON *.* TO 'mf'@'%'\n"
                        "myflames_grants_end\tmf@%\tmf@%\t5.7.44-48-57\t7\t1\tpxc-1\t3306\n"
                        "server_uuid\t11111111-2222-3333-4444-555555555555\n"
                        "myflames_grants_done\n"
                    )
                return prefix + "wsrep_cluster_status\tnon-Primary\n"

        ev = dbops.TargetEvidenceConnection(DetachedFake())
        out = ev.run("/*myflames:cluster*/ SHOW GLOBAL STATUS LIKE 'wsrep_cluster_status'")
        self.assertEqual(out, "wsrep_cluster_status\tnon-Primary\n")
        self.assertTrue(ev._detached_select)
        self.assertEqual(len(calls), 2)
        grants = dbops.read_grants(ev, "/*myflames:cluster*/ ")
        self.assertTrue(grants['checked'], grants)
        self.assertEqual(grants['grants'], ["GRANT SUPER ON *.* TO 'mf'@'%'"])

    def test_pxc57_non_primary_bootstrap_uses_detached_wsrep_guard(self):
        conn = PxcConnection(version='5.7.44-48-57', non_primary=True)
        _, _, plan = prepare(conn, 'bootstrap_pc')
        sent = []
        orig_write = conn.run_write

        def capture_write(sql, extra_flags=None, timeout=None):
            sent.append(sql)
            # Strip the detached FROM clause for the synthetic replay helper.
            return orig_write(sql.replace(dbops._DETACHED_WSREP_FROM, ''), extra_flags=extra_flags, timeout=timeout)

        conn.run_write = capture_write
        result = m.execute_action(conn, plan, typed=plan['typed_guard'])
        self.assertEqual(result['status'], 'done', result)
        self.assertEqual(len(sent), 1)
        self.assertIn(dbops._DETACHED_WSREP_FROM, sent[0])

    def test_detached_wsrep_from_form_scoping_across_engines_versions_and_states(self):
        # PXC 5.7 Primary + wsrep_ready=OFF (e.g. Joining): maint_on, maint_off, resync_node use FROM form.
        for aid, kwargs in (
            ('maint_on', {'mode': 'DISABLED', 'local_state_comment': 'Joining', 'wsrep_ready': 'OFF'}),
            ('maint_off', {'mode': 'MAINTENANCE', 'local_state_comment': 'Joining', 'wsrep_ready': 'OFF'}),
            ('resync_node', {'donor': True, 'local_state_comment': 'Joining', 'wsrep_ready': 'OFF'}),
        ):
            with self.subTest(pxc57_primary_not_ready=aid):
                conn = PxcConnection(version='5.7.44-48-57', **kwargs)
                _, _, plan = prepare(conn, aid)
                sent = []
                orig_write = conn.run_write

                def capture_write(sql, extra_flags=None, timeout=None, orig=orig_write, out=sent):
                    out.append(sql)
                    return orig(sql.replace(dbops._DETACHED_WSREP_FROM, ''), extra_flags=extra_flags, timeout=timeout)

                conn.run_write = capture_write
                res = m.execute_action(conn, plan)
                self.assertEqual(res['status'], 'done', res)
                self.assertEqual(len(sent), 1)
                self.assertIn(dbops._DETACHED_WSREP_FROM, sent[0])

        # PXC 5.7 Primary + wsrep_ready=ON (Synced): no FROM form.
        conn_ready = PxcConnection(version='5.7.44-48-57', mode='DISABLED')
        _, _, plan_ready = prepare(conn_ready, 'maint_on')
        res_ready = m.execute_action(conn_ready, plan_ready)
        self.assertEqual(res_ready['status'], 'done', res_ready)
        self.assertNotIn(dbops._DETACHED_WSREP_FROM, conn_ready.writes[0])

        # PXC 8.4, Codership 8.0 and MariaDB 11.8 non-Primary: never use FROM form.
        for label, conn_other in (
            ('pxc-8.4', PxcConnection(version='8.4.11-11.1', non_primary=True)),
            ('codership-8.0', CodershipConnection(version='8.0.42', non_primary=True)),
            ('mariadb-11.8', Writes(F.conn('galera-11.8-non-primary'))),
        ):
            with self.subTest(other_non_primary=label):
                _, _, plan_other = prepare(conn_other, 'bootstrap_pc')
                res_other = m.execute_action(conn_other, plan_other, typed=plan_other['typed_guard'])
                self.assertEqual(res_other['status'], 'done', res_other)
                self.assertNotIn(dbops._DETACHED_WSREP_FROM, conn_other.writes[0])

    def test_preflight_and_connector_version_fallback_on_detached_wsrep_1047(self):
        from myflames.perf_common import Reader
        seen = []

        class DetachedConn(object):
            def run(self, sql, extra_flags=None, **kwargs):
                seen.append(sql)
                if "SELECT 'myflames_current_user', CURRENT_USER()" in sql and dbops._DETACHED_WSREP_FROM not in sql:
                    raise ConnectorError(TestPxc57DetachedWsrepFallback.ERR_1047)
                if 'SHOW GLOBAL VARIABLES' in sql:
                    return "version\t5.7.44-48-57\nmyflames_current_user\tmf_admin@%\n"
                return "Uptime\t100\n"

        server, current_user = m._preflight(Reader(DetachedConn(), m.CLUSTER_TAG))
        self.assertEqual((server.version, current_user), ('5.7.44-48-57', 'mf_admin@%'))
        self.assertTrue(any(dbops._DETACHED_WSREP_FROM in sql for sql in seen))

        conn = object.__new__(MySQLConnection)
        conn._version_cache = None
        conn._version_comment_cache = None
        conn.host, conn.port, conn.socket, conn.ssh_host, conn.ssh_port = '127.0.0.1', 34201, None, None, None
        ver_calls = []

        def fake_query_rows(sql):
            ver_calls.append(sql)
            if dbops._DETACHED_WSREP_FROM not in sql:
                raise ConnectorError(TestPxc57DetachedWsrepFallback.ERR_1047)
            return [['5.7.44-48-57']] if '@@version_comment' not in sql else [['Percona XtraDB Cluster (GPL)']]

        conn.query_rows = fake_query_rows
        self.assertEqual(conn.server_version(), '5.7.44-48-57')
        self.assertEqual(conn.server_version_comment(), 'Percona XtraDB Cluster (GPL)')
        self.assertEqual(len(ver_calls), 4)


if __name__ == '__main__':
    unittest.main()
