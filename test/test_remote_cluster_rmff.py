"""Node operations fix round RMF-F (confirmation 6e4e2ef5: C1-C3, H2, H4).

- C1: every read a guard depends on must have answered. A rolling restart
  refuses cluster_state_unreadable when a member's SHOW GLOBAL VARIABLES or
  SHOW GLOBAL STATUS failed, and a member whose identity read fails is never
  skipped as "not a Galera node".
- C2: a quit does not end the claim of a host command that already started:
  its audit row stays pending, blocks its node and cluster, and acknowledge
  confirms it only after the wait.
- C3: a Service Start planned without a Galera kind that answers wsrep_on=ON
  after the start ends failed and names the component size.
- H2: acknowledge returns the Recovery advisor refusal for a quit-interrupted
  Recovery advisor row it cannot clear.
- H4: a saved Group Replication identity relaxes the saved-sibling Galera
  refusal only when the topology is opened and its members are read live.
"""
import datetime
import sqlite3
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from myflames import (cluster_recovery, connector, dbops, remote_actions, remote_cluster_actions,
                      remote_service, ssh_connections)
from myflames.connector import ConnectorError

import test_remote_cluster_bootstrap as B


ERR_1040 = 'ERROR 1040 (08004): Too many connections'
ERR_TIMEOUT = 'Query timed out after 20s.'


class _FlakyConn(B._FakeSqlConn):
    """One read (or the login) of one host fails while the others answer."""

    def __enter__(self):
        spec = self.owner.flaky_login.get(self.options.get('host'))
        if spec is not None:
            raise ConnectorError(spec)
        return super().__enter__()

    def query_rows(self, sql):
        spec = self.owner.flaky.get(self.options.get('host'))
        if spec is not None and sql in spec[0]:
            raise ConnectorError(spec[1])
        return super().query_rows(sql)


class _FlakyHarness(B.BootstrapRejoinHarness):
    def setUp(self):
        super().setUp()
        self.flaky = {}
        self.flaky_login = {}
        patcher = mock.patch.object(connector, 'MySQLConnection', side_effect=lambda **opts: _FlakyConn(self, opts))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _plan_rolling(self):
        return remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)

    def _refused(self, fn):
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            fn()
        return ctx.exception


class C1RollingPartialReadTests(_FlakyHarness):
    """Q2 a1-a3 and b: a failed Galera read on any member refuses; nothing is sent."""

    def test_a1_peer_variables_read_fails_while_it_runs_with_a_bootstrap_address(self):
        self.host_sql['db2.example'] = B._galera_sql_state('db2.example', 102, B.GCOMM_2, addr='gcomm://')
        self.assertEqual(self._refused(self._plan_rolling).code, 'galera_bootstrap_config')
        for err in (ERR_1040, ERR_TIMEOUT):
            self.flaky = {'db2.example': ((remote_actions.SQL_GALERA_VARS,), err)}
            exc = self._refused(self._plan_rolling)
            self.assertEqual(exc.code, 'cluster_state_unreadable', err)
            self.assertIn('galera-2', str(exc))
        self.assertEqual(self.write_cmds, [])

    def test_a2_active_member_variables_read_fails(self):
        self.host_sql['db1.example'] = B._galera_sql_state('db1.example', 101, B.GCOMM_1, addr='gcomm://')
        self.flaky = {'db1.example': ((remote_actions.SQL_GALERA_VARS,), ERR_1040)}
        self.assertEqual(self._refused(self._plan_rolling).code, 'cluster_state_unreadable')
        self.assertEqual(self.write_cmds, [])

    def test_a3_healthy_cluster_one_member_variables_read_fails(self):
        self.flaky = {'db3.example': ((remote_actions.SQL_GALERA_VARS,), ERR_1040)}
        self.assertEqual(self._refused(self._plan_rolling).code, 'cluster_state_unreadable')
        self.assertEqual(self.write_cmds, [])

    def test_a3b_one_member_status_read_fails(self):
        self.flaky = {'db3.example': ((remote_actions.SQL_GALERA_STATUS,), ERR_1040)}
        self._refused(self._plan_rolling)
        self.assertEqual(self.write_cmds, [])

    def test_b_identity_read_error_returns_the_error_and_is_never_not_galera(self):
        self.store.galera_node_delete('n1')
        self.flaky = {'db1.example': ((remote_service.SQL_IDENTITY,), ERR_1040)}
        ctx = remote_actions._resolve_target(self.store, self._conn_dict('n1'), 'n1')
        state = remote_actions._read_sql_state(self.workspace, ctx['route'])
        self.assertTrue(state['sql']['answered'])
        self.assertEqual(len(state['galera_read_errors']), 1)
        ordered = remote_cluster_actions._resolve_rolling_order(ctx, None)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as caught:
            remote_cluster_actions._classify_rolling_members(
                self.workspace, ctx, ordered, lambda: None, None, [], {})
        self.assertEqual(caught.exception.code, 'galera_peer_unhealthy')
        self.assertIn('galera-1', str(caught.exception))

    def test_b_identity_read_without_a_row_returns_an_error(self):
        state = dict(self.host_sql['db1.example'], identity=[])
        self.host_sql['db1.example'] = state
        ctx = remote_actions._resolve_target(self.store, self._conn_dict('n1'), 'n1')
        got = remote_actions._read_sql_state(self.workspace, ctx['route'])
        self.assertFalse(got['sql']['answered'])
        self.assertEqual(len(got['galera_read_errors']), 1)

    def test_b_login_answered_with_a_server_error_is_never_not_galera(self):
        self.store.galera_node_delete('n2')
        self.flaky_login = {'db2.example': ERR_1040}
        exc = self._refused(self._plan_rolling)
        self.assertNotEqual(exc.code, 'not_galera')
        self.assertIn('galera-2', str(exc))
        self.assertEqual(self.write_cmds, [])


class C1RollingFiveNodeTests(_FlakyHarness):
    """Q3 case 4: five members; the active member's identity read answers ERROR 1040."""

    GCOMM = {'n4': 'aaaaaaa4-4444-4444-0001-444444444444', 'n5': 'aaaaaaa5-5555-5555-0001-555555555555'}

    def setUp(self):
        super().setUp()
        for pid, name, host, short_host, os_pid in (('n4', 'galera-4', 'db4.example', 'db4', 104),
                                                    ('n5', 'galera-5', 'db5.example', 'db5', 105)):
            gcomm, db_pw, ssh_pw = self.GCOMM[pid], 'db-pass-' + pid, 'ssh-pass-' + pid
            prof = self.store.save('profile', {'name': name, 'host': host, 'port': 3306, 'user': 'ops',
                                               'type': 'production'}, pid, password=db_pw, remember=True)
            saved_ssh = ssh_connections.save(self.store, {
                'connection': {'name': name + ' SSH', 'host': host, 'port': 22, 'user': 'ops', 'auth': 'password'},
                'secret': ssh_pw})['connection']
            ssh = ssh_connections.get(self.store, saved_ssh['id'])
            kh_path = Path(ssh['_known_hosts'])
            kh_line, fp = B._fake_ssh_pubkey_line(host, seed=('seed-' + pid).encode('ascii'))
            kh_path.write_text(kh_path.read_text(encoding='utf-8') + kh_line, encoding='utf-8')
            link = self.store.remote_access_save(pid, {'ssh_connection_id': ssh['id'], 'unit': 'mariadb.service'})
            self.nodes[pid] = {'id': pid, 'name': name, 'host': host, 'short_host': short_host, 'os_pid': os_pid,
                               'gcomm': gcomm, 'db_pw': db_pw, 'ssh_pw': ssh_pw, 'profile': prof, 'ssh': ssh,
                               'kh_path': kh_path, 'kh_line': kh_line, 'fp': fp, 'link': link,
                               'unit': 'mariadb.service'}
            self.host_to_pid[host] = pid
            self.host_sftp[host] = {'/etc/hostname': (short_host + '\n').encode('utf-8'),
                                    '/run/mysqld/mysqld.pid': ('%d\n' % os_pid).encode('utf-8'),
                                    '/var/lib/mysql/grastate.dat': B._grastate_bytes(B.STATE_UUID, 100, safe=0)}
            self.host_show[host] = B._show_block(unit='mariadb.service', pid=os_pid, started='@1700000000')
            self.host_boot_show[host] = self.host_boot_show['db1.example']
            self.host_boot_enabled[host] = dict(self.host_boot_enabled['db1.example'])
            self.host_sudo_ok[host] = {'restart', 'start', 'stop', 'restart_all', 'galera_new_cluster'}
        self.store.save_connection_group(self.GROUP_NAME, ['n1', 'n2', 'n3', 'n4', 'n5'],
                                         previous_name=self.GROUP_NAME)
        for pid in ('n1', 'n2', 'n3', 'n4', 'n5'):
            info = self.nodes[pid]
            info['profile'] = self.store.get('profile', pid)
            self.host_sql[info['host']] = B._galera_sql_state(info['host'], info['os_pid'], info['gcomm'],
                                                              cluster_size=5, cluster_weight=5)
            self._save_galera_node(pid)
            self._record_proof(pid)

    def test_active_member_identity_error_without_saved_evidence_refuses(self):
        self.assertEqual(self._plan_rolling()['cluster_impact']['order'], ['n2', 'n3', 'n4', 'n5', 'n1'])
        info = self.nodes['n1']
        self.host_sql['db1.example'] = B._galera_sql_state(
            'db1.example', info['os_pid'], info['gcomm'], cluster_size=5, cluster_weight=5, local_state=2,
            comment='Donor/Desynced', desync='ON')
        self.assertEqual(self._refused(self._plan_rolling).code, 'galera_peer_unhealthy')
        self.flaky = {'db1.example': ((remote_service.SQL_IDENTITY,), ERR_1040)}
        self.store.galera_node_delete('n1')
        exc = self._refused(self._plan_rolling)
        self.assertNotEqual(exc.code, 'not_galera')
        self.assertIn('galera-1', str(exc))
        self.assertEqual(self.write_cmds, [])


class C2QuitKeepsSpawnedClaimTests(B.BootstrapRejoinHarness):
    """Q4 steps 4-5: after a quit, the spawned command's claim stays until it is confirmed."""

    def _hang_until_cancelled(self, spawned):
        def handler(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn is not None:
                on_spawn()
            spawned.set()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not cancel.is_set():
                time.sleep(0.01)
            return {'exit_code': None, 'output': '', 'truncated': False, 'outcome': 'unknown',
                    'reason': 'SSH was cancelled; it may have run.'}
        return handler

    def _age_row(self, audit_id, seconds):
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)).isoformat()
        row = next(r for r in self.store.audit_records() if r['id'] == audit_id)
        target = dict(row['target'], spawned_at=old)
        import json
        with sqlite3.connect(str(self.store.path)) as conn:
            conn.execute('UPDATE audit SET attempted_at = ?, target = ? WHERE id = ?',
                         (old, json.dumps(target), audit_id))

    def _quit_during(self, run_call):
        spawned = threading.Event()
        self.write_handler = self._hang_until_cancelled(spawned)
        results = []
        worker = threading.Thread(target=lambda: results.append(run_call()))
        worker.start()
        self.addCleanup(worker.join, 15)
        self.assertTrue(spawned.wait(30), 'the run never spawned its command')
        cluster_recovery.shutdown(self.workspace, join_wait=cluster_recovery.SHUTDOWN_JOIN_SECONDS)
        # An Event or join returns as soon as the other side is done; the
        # long limits only keep a loaded CI runner from failing the wait itself.
        worker.join(60)
        self.assertFalse(worker.is_alive())
        cluster_recovery._registry(self.workspace).closed = False
        return results[0]

    def _plan_n2_code(self, group):
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload(
                'service_restart', pid='n2', connection=self._conn_dict('n2', group_name=group)), self.workspace)
        return ctx.exception.code

    def test_quit_during_service_restart_keeps_the_claim_until_acknowledged_after_the_wait(self):
        planned = remote_actions.plan(self._plan_payload('service_restart', pid='n1'), self.workspace)
        result = self._quit_during(
            lambda: remote_actions.run(self._run_payload(planned, typed='galera-1'), self.workspace))
        self.assertEqual((result['status'], result['outcome']), ('unknown', 'unknown'))
        self.assertIn('quit', result['message'])
        pending = self.store.audit_records(status='pending')
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]['id'], result['audit_id'])
        self.assertTrue(pending[0]['target'].get('spawned_at'))
        # Restart of n2 waits for the claim, opened either way.
        self.assertEqual(self._plan_n2_code(None), 'pending_audit')
        self.assertEqual(self._plan_n2_code(self.GROUP_NAME), 'pending_audit')
        # n1 comes back as a Joiner: opened without its topology, the peers are inferred,
        # so only the claim stops Restart of n2 (Q4 step 5).
        self.host_sql['db1.example'] = B._galera_sql_state(
            'db1.example', 901, B.GCOMM_1, local_state=1, comment='Joining: receiving State Transfer', ready='OFF')
        self.assertEqual(self._plan_n2_code(None), 'pending_audit')
        ack = {'connection': self._conn_dict('n1', group_name=None), 'profile_id': 'n1'}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.acknowledge(ack, self.workspace)
        self.assertEqual(ctx.exception.code, 'too_soon')
        self._age_row(result['audit_id'], 4 * 3600)
        got = remote_actions.acknowledge(ack, self.workspace)
        self.assertEqual(got, {'acknowledged': True, 'audit_id': result['audit_id']})
        self.assertEqual(self.store.audit_records(status='pending'), [])

    def test_user_cancel_after_spawn_still_finishes_the_row_unknown(self):
        planned = remote_actions.plan(self._plan_payload('service_restart', pid='n1'), self.workspace)
        spawned = threading.Event()
        self.write_handler = self._hang_until_cancelled(spawned)
        results = []
        worker = threading.Thread(target=lambda: results.append(
            remote_actions.run(self._run_payload(planned, typed='galera-1'), self.workspace)))
        worker.start()
        self.addCleanup(worker.join, 15)
        self.assertTrue(spawned.wait(30), 'the run never spawned its command')
        remote_actions.cancel({'connection': self._conn_dict('n1'), 'profile_id': 'n1',
                               'progress_id': planned['progress_id']}, self.workspace)
        # An Event or join returns as soon as the other side is done; the
        # long limits only keep a loaded CI runner from failing the wait itself.
        worker.join(60)
        self.assertFalse(worker.is_alive(), 'the run did not finish after the cancel')
        self.assertEqual(results[0]['status'], 'unknown')
        self.assertEqual(self.store.audit_records(status='pending'), [])

    def test_quit_during_rolling_restart_keeps_the_running_step_claimed(self):
        planned = remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
        result = self._quit_during(lambda: remote_cluster_actions.run(
            self._run_payload(planned, typed=self.GROUP_NAME), self.workspace))
        self.assertEqual(result['status'], 'unknown')
        pending = self.store.audit_records(status='pending')
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]['target'].get('profile_id'), 'n2')
        self.assertTrue(pending[0]['target'].get('spawned_at'))
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload(
                'service_restart', pid='n3', connection=self._conn_dict('n3', group_name=None)), self.workspace)
        self.assertEqual(ctx.exception.code, 'pending_audit')


class C3ServiceStartBecomesGaleraTests(B.BootstrapRejoinHarness):
    """Q12: a start planned without a Galera kind that answers wsrep_on=ON is never verified."""

    NEW_UUID = '99999999-9999-9999-9999-999999999999'

    def _start_unknown_membership(self, size):
        for pid in ('n1', 'n2', 'n3'):
            self.store.galera_node_delete(pid)
        self.store.delete_connection_group(self.GROUP_NAME)
        self._stop_node('n1', seqno=300, safe=1)
        self._record_proof('n1')
        conn = self._conn_dict('n1', group_name=None)
        planned = remote_actions.plan(self._plan_payload('service_start', pid='n1', connection=conn), self.workspace)
        self.assertIsNone(planned.get('cluster_impact'))

        def start(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            on_spawn()
            self.host_show[host] = B._show_block(unit='mariadb.service', pid=777, started='@1700000200')
            self.host_sql[host] = B._galera_sql_state(host, 777, B.GCOMM_1, state_uuid=self.NEW_UUID,
                                                      cluster_size=size, cluster_weight=size, now='1700000205',
                                                      uptime='5', addr='gcomm://')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = b'777\n'
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = start
        return remote_actions.run(self._run_payload(planned, typed='galera-1', connection=conn), self.workspace)

    def test_new_one_node_primary_ends_failed_naming_the_size(self):
        res = self._start_unknown_membership(1)
        verification = res['steps'][0]['verification']
        self.assertEqual((res['status'], res['outcome'], verification['state']), ('failed', 'failed', 'failed'))
        self.assertIn('1 node', verification['detail'])
        self.assertIn('wsrep_on=ON', verification['detail'])
        row = next(r for r in self.store.audit_records() if r['id'] == res['audit_id'])
        self.assertEqual(row['outcome'], 'failed')

    def test_galera_node_that_joined_a_larger_component_also_ends_failed(self):
        res = self._start_unknown_membership(3)
        verification = res['steps'][0]['verification']
        self.assertEqual(verification['state'], 'failed')
        self.assertIn('3 nodes', verification['detail'])


class C3UnreadableVariablesAfterStartTests(_FlakyHarness):
    """C3 with C1's rule: a failed SHOW GLOBAL VARIABLES after the start is never read as "not Galera"."""

    def test_status_names_a_primary_component_while_variables_fail(self):
        for pid in ('n1', 'n2', 'n3'):
            self.store.galera_node_delete(pid)
        self.store.delete_connection_group(self.GROUP_NAME)
        self._stop_node('n1', seqno=300, safe=1)
        self._record_proof('n1')
        conn = self._conn_dict('n1', group_name=None)
        planned = remote_actions.plan(self._plan_payload('service_start', pid='n1', connection=conn), self.workspace)

        def start(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            on_spawn()
            self.host_show[host] = B._show_block(unit='mariadb.service', pid=777, started='@1700000200')
            self.host_sql[host] = B._galera_sql_state(host, 777, B.GCOMM_1, cluster_size=1, cluster_weight=1,
                                                      now='1700000205', uptime='5', addr='gcomm://')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = b'777\n'
            self.flaky = {host: ((remote_actions.SQL_GALERA_VARS,), ERR_1040)}
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = start
        res = remote_actions.run(self._run_payload(planned, typed='galera-1', connection=conn), self.workspace)
        verification = res['steps'][0]['verification']
        self.assertEqual((res['status'], verification['state']), ('failed', 'failed'))
        self.assertIn('1 node', verification['detail'])


class H2AcknowledgeRecoveryUnknownTests(B.BootstrapRejoinHarness):
    """Q10: acknowledge never says acknowledged for a Recovery advisor row it cannot clear."""

    def test_acknowledge_returns_the_recovery_advisor_refusal(self):
        audit = dbops.AuditTrail(self.store, cluster_recovery.OPERATION, 'ui', connection=self._conn_dict('n2'))
        audit.attempt(['sudo -n -- galera_new_cluster'],
                      target={'node': 'n2', 'gcomm_uuid': B.GCOMM_2, 'ssh_id': self.nodes['n2']['ssh']['id']},
                      verified={})
        audit.complete('unknown', outcome='unknown', message=cluster_recovery.SHUTDOWN_UNKNOWN_MESSAGE,
                       after={'interrupted_by_shutdown': True, 'acknowledged_outcome_unknown': False, 'node': 'n2'})
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)).isoformat()
        with sqlite3.connect(str(self.store.path)) as conn:
            conn.execute('UPDATE audit SET attempted_at=? WHERE id=?', (old, audit.id))
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.acknowledge({'connection': self._conn_dict('n2'), 'profile_id': 'n2'}, self.workspace)
        self.assertEqual(ctx.exception.code, 'pending_audit')
        self.assertIn('Recovery advisor', str(ctx.exception))
        row = next(r for r in self.store.audit_records() if r['id'] == audit.id)
        self.assertEqual((row['status'], row['after'].get('acknowledged_outcome_unknown')), ('unknown', False))
        with self.assertRaises(remote_actions.RemoteActionRefusal) as again:
            remote_actions.plan(self._plan_payload('service_restart', pid='n2'), self.workspace)
        self.assertEqual(again.exception.code, 'pending_audit')


class H4SavedGroupReplicationClaimTests(B.BootstrapRejoinHarness):
    """Q11: a saved Group Replication identity is no exemption while membership is not read live."""

    GR_GROUP = 'cccccccc-1111-1111-1111-111111111111'

    def _plan_start(self, group):
        return remote_actions.plan(self._plan_payload(
            'service_start', pid='n1', connection=self._conn_dict('n1', group_name=group)), self.workspace)

    def setUp(self):
        super().setUp()
        self.store.galera_node_delete('n1')
        self._stop_node('n1', seqno=300, safe=1)
        self.store.record_topology_identity('n1', {'cluster_kind': 'group_replication', 'gr_group_name': self.GR_GROUP})

    def test_standalone_open_with_saved_galera_siblings_refuses(self):
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_start(None)
        self.assertEqual(ctx.exception.code, 'galera_use_rejoin')
        self.assertIn('galera-2', str(ctx.exception))
        self.assertIn('topology', ctx.exception.fix)
        self.assertEqual(self.write_cmds, [])

    def test_topology_open_still_reads_the_siblings_live(self):
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_start(self.GROUP_NAME)
        self.assertEqual(ctx.exception.code, 'galera_use_rejoin')
        self.assertIn('wsrep_on=ON', str(ctx.exception))

    def test_standalone_open_without_saved_galera_siblings_still_plans(self):
        for pid in ('n2', 'n3'):
            self.store.galera_node_delete(pid)
        planned = self._plan_start(None)
        self.assertEqual(planned['commands'][0]['command'], 'sudo -n -- systemctl start mariadb.service')


if __name__ == '__main__':
    unittest.main()
