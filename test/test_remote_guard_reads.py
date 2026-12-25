"""Phase 2 node-operation guards: failed reads, peer views, refusal text and Service Start (lane RMF-E1).

- SEC N1: a failed Galera or Group Replication read is never "not a cluster
  member": Stop and Restart refuse cluster_state_unreadable unless the server
  answered a clean negative (wsrep_on OFF or absent; the GR plugin's variables
  absent), and refuse when saved Galera or GR evidence names the target while
  the live answer shows no membership. Plain MariaDB reports wsrep_on=OFF with
  wsrep_cluster_status=Disconnected and an empty wsrep_cluster_address
  (../mariadb-server/sql/wsrep_mysqld.cc:287, sql/sys_vars.cc:6406-6413), which
  is a clean negative. MySQL without the GR plugin answers 1193 for
  @@group_replication_* variables.
- SEC N3: the quorum guard never counts more peers than wsrep_cluster_size - 1,
  refuses a peer whose wsrep_cluster_size or wsrep_cluster_weight differs from
  the target's, caps the peer weight at the target's view, refuses a member
  saved as Galera that answers non-Galera, and warns on partial verification.
- SEC N4: Galera refusal text uses the known state comments and normalized UUIDs.
- SEC N5 + OPUS N1: Service Start exempts only Group Replication evidence; the
  sibling probe always runs on a consented topology; unreadable siblings refuse.
- OPUS N2: Service Start of a saved GR member verifies as Group Replication.
- OPUS N9: a GR answer without the persisted bootstrap column is unreadable.
- Rolling restart reads the active member through _read_sql_state, so its
  failed Galera reads now refuse there too instead of skipping the member.
"""
import os
import contextlib
import json
import sqlite3
import sys
import unittest
from unittest import mock

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
if _TEST_DIR not in sys.path:
    sys.path.insert(0, _TEST_DIR)

from myflames import connector, remote_actions, remote_cluster_actions
from myflames.connector import ConnectorError
from myflames.workspace_store import _galera_key

import test_remote_cluster_actions as cact
import test_remote_cluster_bootstrap as boot
import test_remote_service_actions as svc
from test_remote_cluster_actions import ClusterActionsHarness
from test_remote_cluster_bootstrap import BootstrapRejoinHarness, GCOMM_1, GCOMM_2, GCOMM_3, STATE_UUID
from test_remote_service_actions import RemoteActionsHarness, _show_block

GR_GROUP_UUID = 'cccccccc-1111-1111-1111-111111111111'
U1 = 'aaaaaaaa-0000-0000-0000-000000000001'
U2 = 'aaaaaaaa-0000-0000-0000-000000000002'
U3 = 'aaaaaaaa-0000-0000-0000-000000000003'
CLUSTER_READS = (remote_actions.SQL_GALERA_VARS, remote_actions.SQL_GALERA_STATUS, remote_actions.SQL_GR_VARS,
                 remote_actions.SQL_GR_VARS_FALLBACK, remote_actions.SQL_GR_MEMBERS)
CLIENT_ERRORS = (
    'ERROR 1040 (08004): Too many connections',
    'ERROR 2013 (HY000): Lost connection to MySQL server during query',
    'Query timed out after 20s.',
)


def _flaky_class(base):
    class Flaky(base):
        def query_rows(self, sql):
            spec = getattr(self.owner, 'flaky', {}).get(self.options.get('host'))
            if spec is not None and sql in spec[0]:
                raise ConnectorError(spec[1])
            return super().query_rows(sql)
    return Flaky


def _mariadb_standalone(hostname='db1.example', pid=104):
    # ../mariadb-server/sql/wsrep_mysqld.cc:287 (wsrep_cluster_status "Disconnected"),
    # sql/sys_vars.cc:6406-6413 (wsrep_cluster_address DEFAULT("")).
    return {
        'down': False,
        'identity': [['/run/mysqld/mysqld.pid', hostname, '1700000100', '11.4.4-MariaDB']],
        'uptime': [['Uptime', '100']],
        'main_pid': [[str(pid)]],
        'galera_vars': [['wsrep_on', 'OFF'], ['wsrep_cluster_address', ''], ['wsrep_desync', 'OFF']],
        'galera_status': [
            ['wsrep_cluster_status', 'Disconnected'], ['wsrep_cluster_size', '0'],
            ['wsrep_cluster_state_uuid', ''], ['wsrep_local_state', '0'],
            ['wsrep_local_state_comment', 'Initialized'], ['wsrep_ready', 'OFF'], ['wsrep_connected', 'OFF'],
        ],
        'gr_vars': None,
        'gr_vars_fallback': [],
        'gr_members': [],
    }


def _gr7(server_uuid, start_on_boot='ON', bootstrap='OFF', persisted=None, group=GR_GROUP_UUID):
    return [[server_uuid, start_on_boot, bootstrap, 'ON', 'OFF', group, persisted]]


class GaleraReadErrorTests(BootstrapRejoinHarness):
    """SEC N1 on a 2-node Galera component (Restart of n1 must never plan)."""

    def setUp(self):
        super().setUp()
        self.flaky = {}
        patcher = mock.patch.object(connector, 'MySQLConnection',
                                    side_effect=lambda **opts: _flaky_class(boot._FakeSqlConn)(self, opts))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.host_sql['db1.example'] = boot._galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2,
                                                              cluster_weight=2)
        self.host_sql['db2.example'] = boot._galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2,
                                                              cluster_weight=2)
        st = boot._galera_sql_state('db3.example', 103, GCOMM_3)
        st['galera_vars'] = [['wsrep_on', 'OFF']]
        st['galera_status'] = []
        self.host_sql['db3.example'] = st
        self.store.galera_node_delete('n3')

    def _plan(self, standalone):
        conn = self._conn_dict('n1', group_name=None if standalone else self.GROUP_NAME)
        return remote_actions.plan(self._plan_payload('service_restart', pid='n1', connection=conn), self.workspace)

    def test_n1_failed_cluster_reads_refuse_plan(self):
        with self.assertRaises(remote_actions.RemoteActionRefusal) as control:
            self._plan(False)
        self.assertEqual(control.exception.code, 'galera_quorum_loss')
        for standalone in (False, True):
            for error in CLIENT_ERRORS:
                with self.subTest(standalone=standalone, error=error):
                    self.flaky = {'db1.example': (CLUSTER_READS, error)}
                    with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                        self._plan(standalone)
                    self.assertEqual(ctx.exception.code, 'cluster_state_unreadable')
                    self.assertNotIn('Too many', str(ctx.exception))
        self.assertEqual(self.write_cmds, [])

    def test_n1_failed_cluster_reads_refuse_run_with_zero_writes(self):
        # A healthy 3-node component plans; the reads then fail at run.
        for host, pid, gcomm in (('db1.example', 101, GCOMM_1), ('db2.example', 102, GCOMM_2),
                                 ('db3.example', 103, GCOMM_3)):
            self.host_sql[host] = boot._galera_sql_state(host, pid, gcomm)
        planned = self._plan(False)
        self.assertEqual(planned['cluster_impact']['kind'], 'galera')
        self.flaky = {'db1.example': (CLUSTER_READS, CLIENT_ERRORS[0])}
        result = remote_actions.run(self._run_payload(planned, typed='galera-1'), self.workspace)
        self.assertEqual(result['status'], 'refused')
        self.assertEqual(result['outcome'], 'cluster_state_unreadable')
        self.assertEqual(self.write_cmds, [])

    def test_n1_wsrep_on_with_failed_status_read_refuses_unreadable(self):
        self.flaky = {'db1.example': ((remote_actions.SQL_GALERA_STATUS,), CLIENT_ERRORS[1])}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan(True)
        self.assertEqual(ctx.exception.code, 'cluster_state_unreadable')

    def test_n1_saved_galera_record_with_live_negative_refuses(self):
        # n1 keeps its saved Galera record but answers as a plain MariaDB server.
        self.host_sql['db1.example'] = _mariadb_standalone('db1.example', 101)
        for standalone in (False, True):
            with self.subTest(standalone=standalone):
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                    self._plan(standalone)
                self.assertEqual(ctx.exception.code, 'cluster_state_unreadable')
                self.assertIn('saved', str(ctx.exception).lower())
        self.assertEqual(self.write_cmds, [])


class RollingRestartActiveMemberReadTests(ClusterActionsHarness):
    """SEC N1 variant: the active member's failed Galera reads reach rolling restart's classification."""

    def test_n1_rolling_restart_refuses_when_the_active_member_cannot_be_read(self):
        self.flaky = {}
        patcher = mock.patch.object(connector, 'MySQLConnection',
                                    side_effect=lambda **opts: _flaky_class(cact._FakeSqlConn)(self, opts))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store.galera_node_delete('n1')
        self.flaky = {'db1.example': ((remote_actions.SQL_GALERA_VARS, remote_actions.SQL_GALERA_STATUS),
                                      CLIENT_ERRORS[0])}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_peer_unhealthy')
        self.assertIn('could not be read', str(ctx.exception))
        self.assertEqual(self.write_cmds, [])


class SingleServerReadTests(RemoteActionsHarness):
    """SEC N1 and OPUS N9 on one server."""

    def setUp(self):
        super().setUp()
        self.flaky = {}
        patcher = mock.patch.object(connector, 'MySQLConnection',
                                    side_effect=lambda **opts: _flaky_class(svc._FakeSqlConn)(self, opts))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _plan(self, action='service_restart'):
        return remote_actions.plan(self._plan_payload(action), self.workspace)

    def test_n1_plain_mariadb_wsrep_off_is_a_clean_negative(self):
        self.default_sql = _mariadb_standalone()
        for action in ('service_restart', 'service_stop'):
            with self.subTest(action=action):
                planned = self._plan(action)
                self.assertIsNone(planned['cluster_impact'])

    def test_n1_galera_variables_unreadable_refuses(self):
        self.default_sql = _mariadb_standalone()
        self.flaky = {'db1.example': ((remote_actions.SQL_GALERA_VARS,), CLIENT_ERRORS[0])}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan()
        self.assertEqual(ctx.exception.code, 'cluster_state_unreadable')

    def test_n1_mysql_without_gr_plugin_plans_and_gr_reads_failing_refuse(self):
        # Control: 1193 on the plugin variables and a fallback without them is a clean negative.
        planned = self._plan()
        self.assertIsNone(planned['cluster_impact'])
        # Neither GR variable read answers: refuse, never "not a member".
        self.default_sql['gr_vars'] = ConnectorError(CLIENT_ERRORS[0])
        self.flaky = {'db1.example': ((remote_actions.SQL_GR_VARS_FALLBACK,), CLIENT_ERRORS[0])}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan()
        self.assertEqual(ctx.exception.code, 'cluster_state_unreadable')
        # Every cluster read fails after identity answered.
        self.flaky = {'db1.example': (CLUSTER_READS, CLIENT_ERRORS[1])}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_all:
            self._plan()
        self.assertEqual(ctx_all.exception.code, 'cluster_state_unreadable')

    def test_n1_saved_cluster_identity_with_live_negative_refuses(self):
        for identity in ({'cluster_kind': 'galera', 'wsrep_cluster_uuid': STATE_UUID},
                         {'cluster_kind': 'group_replication', 'gr_group_name': GR_GROUP_UUID},
                         {'cluster_kind': 'innodb_cluster', 'gr_group_name': GR_GROUP_UUID}):
            with self.subTest(identity=identity):
                self.store.record_topology_identity('p1', identity)
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                    self._plan()
                self.assertEqual(ctx.exception.code, 'cluster_state_unreadable')
                self.assertIn('saved', str(ctx.exception).lower())
        self.assertEqual(self.write_cmds, [])

    def test_n9_gr_answer_without_persisted_column_is_unreadable(self):
        members = [[U1, 'db1.example', 3306, 'ONLINE', 'SECONDARY'],
                   [U2, 'db2.example', 3306, 'ONLINE', 'PRIMARY'],
                   [U3, 'db3.example', 3306, 'ONLINE', 'SECONDARY']]
        self.default_sql['gr_members'] = members
        self.default_sql['gr_vars'] = _gr7(U1)
        planned = self._plan()
        self.assertEqual(planned['cluster_impact']['kind'], 'group_replication')
        for shape in ([row[:6] for row in _gr7(U1)], [row[:5] for row in _gr7(U1)]):
            with self.subTest(columns=len(shape[0])):
                self.default_sql['gr_vars'] = shape
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                    self._plan()
                self.assertEqual(ctx.exception.code, 'gr_unreadable')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as direct:
            remote_actions._check_gr_quorum(
                'service_restart', 'restart', 'Restart',
                {'server_uuid': U1, 'group_replication_group_name': GR_GROUP_UUID,
                 'group_replication_start_on_boot': 'ON', 'group_replication_bootstrap_group': 'OFF',
                 'group_replication_single_primary_mode': 'ON'},
                [{'member_id': u, 'state': 'ONLINE', 'role': 'SECONDARY'} for u in (U1, U2, U3)],
                None,
            )
        self.assertEqual(direct.exception.code, 'gr_unreadable')


class GaleraPeerViewTests(BootstrapRejoinHarness):
    """SEC N3 (probe P1) on Restart of n1."""

    def _two_node(self):
        self.host_sql['db1.example'] = boot._galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2,
                                                              cluster_weight=2)
        self.host_sql['db2.example'] = boot._galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2,
                                                              cluster_weight=2)

    def _plan(self):
        return remote_actions.plan(self._plan_payload('service_restart', pid='n1'), self.workspace)

    def _refused(self):
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan()
        return ctx.exception

    def test_n3_member_outside_the_component_claiming_synced_refuses(self):
        self._two_node()
        self.host_sql['db3.example'] = boot._galera_sql_state('db3.example', 103, GCOMM_3, cluster_size=2,
                                                              cluster_weight=2)
        self.assertEqual(self._refused().code, 'galera_view_mismatch')

    def test_n3_large_pc_weight_from_an_extra_member_refuses(self):
        self._two_node()
        self.host_sql['db3.example'] = boot._galera_sql_state('db3.example', 103, GCOMM_3, cluster_size=2,
                                                              cluster_weight=2, pc_weight=50)
        self.assertEqual(self._refused().code, 'galera_view_mismatch')

    def test_n3_peer_weight_is_capped_by_the_target_view(self):
        self._two_node()
        self.host_sql['db2.example'] = boot._galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2,
                                                              cluster_weight=2, pc_weight=50)
        st = boot._galera_sql_state('db3.example', 103, GCOMM_3)
        st['galera_vars'] = [['wsrep_on', 'OFF']]
        st['galera_status'] = []
        self.host_sql['db3.example'] = st
        self.store.galera_node_delete('n3')
        self.assertEqual(self._refused().code, 'galera_quorum_loss')

    def test_n3_peer_cluster_size_or_weight_differs_refuses(self):
        self.host_sql['db3.example'] = boot._galera_sql_state('db3.example', 103, GCOMM_3, cluster_size=4,
                                                              cluster_weight=4)
        self.assertEqual(self._refused().code, 'galera_view_mismatch')
        self.host_sql['db3.example'] = boot._galera_sql_state('db3.example', 103, GCOMM_3, cluster_weight=5)
        self.assertEqual(self._refused().code, 'galera_view_mismatch')

    def test_n3_saved_galera_member_answering_non_galera_refuses(self):
        st = boot._galera_sql_state('db3.example', 103, GCOMM_3)
        st['galera_vars'] = [['wsrep_on', 'OFF']]
        st['galera_status'] = []
        self.host_sql['db3.example'] = st
        exc = self._refused()
        self.assertEqual(exc.code, 'galera_peer_unhealthy')
        self.assertIn('galera-3', str(exc))

    def test_n3_partial_verification_warns(self):
        st = boot._galera_sql_state('db3.example', 103, GCOMM_3)
        st['galera_vars'] = [['wsrep_on', 'OFF']]
        st['galera_status'] = []
        self.host_sql['db3.example'] = st
        self.store.galera_node_delete('n3')
        planned = self._plan()
        self.assertEqual(planned['cluster_impact']['peers_checked'], 1)
        self.assertTrue(any('1 of the 2 other' in w for w in planned['warnings']), planned['warnings'])


class GaleraRefusalTextTests(BootstrapRejoinHarness):
    """SEC N4: server text in Galera refusals, impact and audit."""

    HOSTILE = 'Synced\x1b]52;c;AAAA\x07 ' + 'A' * 5000

    def _plan(self, pid='n1'):
        return remote_actions.plan(self._plan_payload('service_restart', pid=pid), self.workspace)

    def _assert_clean(self, text):
        self.assertNotIn('\x1b', text)
        self.assertNotIn('\x07', text)
        self.assertNotIn('AAAA', text)
        self.assertLess(len(text), 600)

    def test_n4_target_state_text_is_allowlisted(self):
        st = boot._galera_sql_state('db1.example', 101, GCOMM_1)
        st['galera_status'] = [r for r in st['galera_status'] if r[0] != 'wsrep_cluster_status']
        st['galera_status'].append(['wsrep_cluster_status', self.HOSTILE])
        self.host_sql['db1.example'] = st
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan()
        self.assertEqual(ctx.exception.code, 'galera_non_primary')
        self._assert_clean(str(ctx.exception))
        self.host_sql['db1.example'] = boot._galera_sql_state('db1.example', 101, GCOMM_1, local_state=2,
                                                              comment=self.HOSTILE, ready=self.HOSTILE)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx2:
            self._plan()
        self.assertEqual(ctx2.exception.code, 'galera_not_synced')
        self._assert_clean(str(ctx2.exception))
        self.host_sql['db1.example'] = boot._galera_sql_state('db1.example', 101, GCOMM_1, local_state=2,
                                                              comment='Donor/Desynced')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx3:
            self._plan()
        self.assertIn('Donor/Desynced', str(ctx3.exception))

    def test_n4_peer_state_text_is_allowlisted(self):
        self.host_sql['db2.example'] = boot._galera_sql_state('db2.example', 102, GCOMM_2, local_state=2,
                                                              comment=self.HOSTILE, desync=self.HOSTILE)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan()
        self.assertEqual(ctx.exception.code, 'galera_peer_unhealthy')
        self._assert_clean(str(ctx.exception))

    def test_n4_impact_and_audit_uuids_are_normalized(self):
        lettered = 'bbbbbbbb-cccc-dddd-eeee-ffffffffffff'
        for host, pid, gcomm in (('db2.example', 102, GCOMM_2), ('db3.example', 103, GCOMM_3)):
            self.host_sql[host] = boot._galera_sql_state(host, pid, gcomm, state_uuid=lettered)
        self.host_sql['db1.example'] = boot._galera_sql_state('db1.example', 101, GCOMM_1.upper(),
                                                              state_uuid=lettered.upper())
        planned = self._plan()
        impact = planned['cluster_impact']
        self.assertEqual(impact['cluster_state_uuid'], lettered)
        self.assertEqual(impact['member_uuid'], GCOMM_1.lower())
        result = remote_actions.run(self._run_payload(planned, typed='galera-1'), self.workspace)
        self.assertEqual(result['status'], 'done')
        audit = self.store.audit_records()[0]
        self.assertNotIn(GCOMM_1.upper(), str(audit))
        self.assertNotIn(lettered.upper(), str(audit))
        self.assertIn(lettered, str(audit))
        self.host_sql['db1.example'] = boot._galera_sql_state('db1.example', 101, 'not-a-uuid\x1b[31m')
        self.assertIsNone(self._plan()['cluster_impact']['member_uuid'])


class ServiceStartMembershipTests(RemoteActionsHarness):
    """SEC N5, OPUS N1 and OPUS N2 for Service Start of a stopped server."""

    def _make_stopped(self):
        self.show_text = _show_block(unit='mysql.service', active='inactive', sub='dead', pid=0, started='')
        self.default_sql = dict(self.default_sql, down=True)
        self._record_proof('p1')

    def _add_sibling(self, topology='topo-e1', remember=True):
        self.store.save('profile', {'name': 'db2', 'host': 'db2.example', 'port': 3306, 'user': 'ops',
                                    'type': 'production'}, 'p2', password='peer2-password', remember=remember)
        self.store.save_connection_group(topology, ['p1', 'p2'])
        self.profile = self.store.get('profile', 'p1')
        return self._conn_dict(group_name=topology)

    def _plan(self, connection=None):
        return remote_actions.plan(self._plan_payload('service_start', connection=connection), self.workspace)

    def _refused(self, connection=None):
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan(connection)
        return ctx.exception

    def test_opus_n1_async_replica_identity_is_not_an_exemption(self):
        self._make_stopped()
        topo = self._add_sibling()
        self.host_sql['db2.example'] = boot._galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2,
                                                              cluster_weight=2)
        self.store.record_topology_identity('p1', {'source_uuids': ['eeeeeeee-1111-1111-1111-111111111111']})
        # The live sibling probe runs although this server is saved as an async replica.
        self.assertEqual(self._refused(topo).code, 'galera_use_rejoin')
        self.assertTrue(any(o.get('host') == 'db2.example' for o in self.sql_opens))
        # Saved Galera evidence on the sibling refuses from saved details alone.
        self.store.record_topology_identity('p2', {'cluster_kind': 'galera', 'wsrep_cluster_uuid': STATE_UUID})
        self.sql_opens.clear()
        self.assertEqual(self._refused().code, 'galera_use_rejoin')
        self.assertEqual(self._refused(topo).code, 'galera_use_rejoin')
        self.assertEqual(self.sql_opens, [])
        self.assertEqual(self.write_cmds, [])

    def test_sec_n5_unreadable_sibling_refuses_plan_and_run(self):
        self._make_stopped()
        topo = self._add_sibling()
        self.host_sql['db2.example'] = _mariadb_standalone('db2.example', 102)
        planned = self._plan(topo)
        self.assertEqual(planned['action'], 'service_start')
        for warning in planned['warnings']:
            self.assertNotIn('no Galera member', warning)
        self.host_sql['db2.example'] = {'down': True}
        exc = self._refused(topo)
        self.assertEqual(exc.code, 'cluster_state_unreadable')
        self.assertIn('db2', str(exc))
        result = remote_actions.run(self._run_payload(planned, typed='db1-prod', connection=topo), self.workspace)
        self.assertEqual(result['status'], 'refused')
        self.assertEqual(result['outcome'], 'cluster_state_unreadable')
        self.assertEqual(self.write_cmds, [])

    def test_sec_n5_unchecked_sibling_is_named_and_bound(self):
        self._make_stopped()
        topo = self._add_sibling(remember=False)
        planned = self._plan(topo)
        text = ' '.join(planned['warnings'])
        self.assertIn('db2', text)
        self.assertNotIn('no Galera member', text)

    def test_sec_n5_group_replication_server_still_probes_siblings_and_warns(self):
        self._make_stopped()
        self.store.record_topology_identity('p1', {'cluster_kind': 'group_replication',
                                                   'gr_group_name': GR_GROUP_UUID})
        planned = self._plan()
        self.assertTrue(any('Start / Rejoin' in w for w in planned['warnings']), planned['warnings'])
        topo = self._add_sibling()
        self.host_sql['db2.example'] = boot._galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2,
                                                              cluster_weight=2)
        self.assertEqual(self._refused(topo).code, 'galera_use_rejoin')
        self.assertEqual(self.write_cmds, [])

    def test_opus_n2_start_of_a_group_replication_member_verifies_the_group(self):
        self._make_stopped()
        self.store.record_topology_identity('p1', {'server_uuid': U1, 'cluster_kind': 'innodb_cluster',
                                                   'gr_group_name': GR_GROUP_UUID})
        self.profile = self.store.get('profile', 'p1')
        planned = self._plan()
        self.assertTrue(any('persisted' in w and 'group_replication_bootstrap_group' in w
                            for w in planned['warnings']), planned['warnings'])
        # After start the member is alone in its own group: never verified.
        self.default_sql = dict(self.default_sql, gr_vars=_gr7(U1, bootstrap='OFF', persisted='ON'),
                                gr_members=[[U1, 'db1.example', 3306, 'ONLINE', 'PRIMARY']])
        result = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)
        self.assertNotEqual(result['steps'][0]['verification']['state'], 'verified')

    def test_opus_n2_start_of_a_group_replication_member_rejoining_verifies(self):
        self._make_stopped()
        self.store.record_topology_identity('p1', {'server_uuid': U1, 'cluster_kind': 'group_replication',
                                                   'gr_group_name': GR_GROUP_UUID})
        self.profile = self.store.get('profile', 'p1')
        planned = self._plan()
        self.default_sql = dict(self.default_sql, gr_vars=_gr7(U1),
                                gr_members=[[U1, 'db1.example', 3306, 'ONLINE', 'SECONDARY'],
                                            [U2, 'db2.example', 3306, 'ONLINE', 'PRIMARY'],
                                            [U3, 'db3.example', 3306, 'ONLINE', 'SECONDARY']])
        result = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)
        self.assertEqual(result['steps'][0]['verification']['state'], 'verified')
        self.assertIn('Group Replication', result['steps'][0]['verification']['detail'])



class DamagedGaleraEvidenceTests(BootstrapRejoinHarness):
    """Damaged saved Galera records fail closed while absent records keep current behavior."""

    def _damage_node_record(self, profile_id):
        self.store.galera_node_save(profile_id, {
            'ssh_connection_id': self.nodes[profile_id]['ssh']['id'], 'sudo': True,
        })
        with contextlib.closing(sqlite3.connect(str(self.store.path))) as conn, conn:
            conn.execute('UPDATE records SET payload=? WHERE id=?', ('{damaged', _galera_key(profile_id)))

    def _assert_unreadable(self, call, member_name=None):
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            call()
        self.assertEqual(ctx.exception.code, 'cluster_state_unreadable')
        self.assertIn('The saved cluster state for', str(ctx.exception))
        self.assertIn('cannot be read', str(ctx.exception))
        self.assertIn('Refusing this action', str(ctx.exception))
        self.assertNotIn('Refusing to start it', str(ctx.exception))
        self.assertIn('Read members', str(ctx.exception))
        if member_name:
            self.assertIn(member_name, str(ctx.exception))

    def test_unreadable_record_refusal_is_action_neutral_across_actions(self):
        self._damage_node_record('n2')
        for action in ('service_start', 'service_restart', 'service_stop'):
            with self.subTest(action=action):
                self._assert_unreadable(
                    lambda a=action: remote_actions.plan(self._plan_payload(a, pid='n1'), self.workspace),
                    'galera-2')
        with self.subTest(action='galera_rolling_restart'):
            self._assert_unreadable(
                lambda: remote_cluster_actions.plan(
                    self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace),
                'galera-2')
        self.assertEqual(self.ro_cmds, [])
        self.assertEqual(self.write_cmds, [])

    def test_preflight_target_damaged_refuses_before_transport(self):
        self._damage_node_record('n1')
        self._assert_unreadable(lambda: remote_actions.plan(
            self._plan_payload('service_restart', pid='n1'), self.workspace))
        self.assertEqual(self.ro_cmds, [])
        self.assertEqual(self.write_cmds, [])

    def test_preflight_peer_damaged_refuses_before_target_sql_or_ssh(self):
        self._damage_node_record('n2')
        with mock.patch.object(connector, 'MySQLConnection', side_effect=AssertionError('SQL connection opened')):
            self._assert_unreadable(lambda: remote_actions.plan(
                self._plan_payload('service_restart', pid='n1'), self.workspace), 'galera-2')
        self.assertEqual(self.ro_cmds, [])
        self.assertEqual(self.write_cmds, [])

    def test_quorum_target_damaged_refuses_and_absent_is_unchanged(self):
        self.store.galera_node_delete('n1')
        self.assertEqual(remote_actions._check_galera_quorum(
            'service_restart', 'restart', self.workspace, {'profile': self.store.get('profile', 'n1')}, 'n1',
            {}, {}, None, lambda: None), (None, [], []))
        self._damage_node_record('n1')
        self._assert_unreadable(lambda: remote_actions._check_galera_quorum(
            'service_restart', 'restart', self.workspace, {'profile': self.store.get('profile', 'n1')}, 'n1',
            {}, {}, None, lambda: None))

    def test_saved_peer_guard_damaged_refuses_and_absent_is_unchanged(self):
        member = self.store.get('profile', 'n2')
        self.store.galera_node_delete('n2')
        self.assertIsNone(remote_actions._refuse_saved_galera_peer(self.store, member))
        self._damage_node_record('n2')
        self._assert_unreadable(lambda: remote_actions._refuse_saved_galera_peer(self.store, member), 'galera-2')

    def test_unverified_peer_guard_damaged_refuses_and_absent_is_unchanged(self):
        member = self.store.get('profile', 'n2')
        self.store.galera_node_delete('n2')
        remote_actions._check_unverified_galera_members(self.store, [member], 1, 2)
        self._damage_node_record('n2')
        self._assert_unreadable(
            lambda: remote_actions._check_unverified_galera_members(self.store, [member], 1, 2), 'galera-2')

    def test_rolling_saved_evidence_guard_damaged_refuses_and_absent_is_unchanged(self):
        member = self.store.get('profile', 'n2')
        self.store.galera_node_delete('n2')
        self.assertFalse(remote_cluster_actions._saved_galera_evidence(self.store, member))
        self._damage_node_record('n2')
        self._assert_unreadable(lambda: remote_cluster_actions._saved_galera_evidence(self.store, member), 'galera-2')


if __name__ == '__main__':
    unittest.main()
