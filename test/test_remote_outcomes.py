"""Outcome, rejoin --no-block, and acknowledge wait tests (Lane RMF-D3: R7, R8, R9)."""
import datetime
import json
import os
import sys
import unittest
from unittest import mock

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
if _TEST_DIR not in sys.path:
    sys.path.insert(0, _TEST_DIR)

from myflames import (
    cluster_recovery,
    dbops,
    galera_host,
    remote_actions,
    remote_cluster_actions,
    remote_service,
)
from myflames.connector import ConnectorError

from test_remote_cluster_actions import (
    ClusterActionsHarness,
    GCOMM_1,
    GCOMM_2,
    GCOMM_3,
    STATE_UUID,
    _galera_sql_state,
    _show_block,
    _sudo_1915,
)


class RemoteOutcomesTests(ClusterActionsHarness):
    """Failing-first regression tests for R7, R8, and R9."""

    def setUp(self):
        super().setUp()
        for host in self.host_sudo_ok:
            self.host_sudo_ok[host].add('restart_all')

    def _fake_host_run(self, argv, record, secret, timeout_s, cancel=None, cap=1 << 20,
                       host_key_alias=None, on_spawn=None, read_only=False, before_login=None,
                       remote_action=False):
        if read_only and argv[:6] == ['sudo', '-n', '-l', '-l', '--', 'systemctl'] and len(argv) == 9 and argv[6:8] == ['start', '--no-block']:
            galera_host._command(argv, read_only=True, remote_action=False)
            if before_login:
                before_login()
            host = record['host']
            self.ro_cmds.append((host, list(argv)))
            unit = argv[8]
            ov = (self.host_sudo_override.get((host, 'restart_all', unit))
                  or self.host_sudo_override.get((host, 'restart_all')))
            if ov is not None:
                return dict(ov)
            if 'restart_all' in self.host_sudo_ok[host]:
                return {'exit_code': 0, 'output': _sudo_1915('start --no-block', unit),
                        'truncated': False, 'outcome': 'ok', 'reason': None}
            return {'exit_code': 1, 'output': 'sudo: a password is required\n',
                    'truncated': False, 'outcome': 'error', 'reason': None}
        if not read_only and argv[:6] == ['sudo', '-n', '--', 'systemctl', 'start', '--no-block'] and len(argv) == 7:
            galera_host._command(argv, read_only=False, remote_action=remote_action)
            host = record['host']
            pid = self.host_to_pid[host]
            info = self.nodes[pid]
            self.assertIs(remote_action, True)
            if cancel is not None and cancel.is_set():
                return {'exit_code': None, 'output': '', 'truncated': False, 'outcome': 'error',
                        'reason': 'Cancelled before SSH started; nothing was run.'}
            self.write_cmds.append((host, list(argv), timeout_s, host_key_alias))
            if self.write_handler is not None:
                return self.write_handler(host, argv, record, secret, timeout_s, cancel=cancel, on_spawn=on_spawn)
            if on_spawn is not None:
                on_spawn()
            self.next_pid += 1
            new_pid = self.next_pid
            unit = argv[6]
            self.host_show[host] = _show_block(unit=unit, pid=new_pid, started='@1700000200')
            self.host_sql[host] = _galera_sql_state(
                host, new_pid, info['gcomm'], state_uuid=STATE_UUID, cluster_size=3, cluster_weight=3,
                now='1700000205', uptime='5')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = ('%d\n' % new_pid).encode('utf-8')
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}
        return super()._fake_host_run(
            argv, record, secret, timeout_s, cancel=cancel, cap=cap,
            host_key_alias=host_key_alias, on_spawn=on_spawn,
            read_only=read_only, before_login=before_login, remote_action=remote_action,
        )

    def test_r7_rejoin_sst_failure_returns_failed_status_and_audit_outcome(self):
        self._stop_node('n3', seqno=90, safe=0)
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2, cluster_weight=2)

        def sst_abort(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.host_show[host] = _show_block(
                unit='mariadb.service', active='failed', sub='failed', pid=0, started='')
            self.host_sql[host] = _galera_sql_state(
                host, 710, GCOMM_3, cluster_size=3, cluster_weight=3,
                local_state=0, comment='Joining: State Transfer failed', ready='OFF',
                now='1700000305', uptime='5',
            )
            self.host_sql[host]['ping_error'] = ConnectorError('ERROR 1047 (08S01): WSREP has not yet prepared node')
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = sst_abort
        planned = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        res = remote_cluster_actions.run(self._run_payload(planned, typed='galera-3'), self.workspace)

        self.assertEqual(res['steps'][0]['verification']['state'], 'failed')
        self.assertEqual(res['status'], 'failed')
        self.assertEqual(res['outcome'], 'failed')
        self.assertIsNone(res['after_report'])
        audits = [a for a in self.store.audit_records() if a['operation'] == remote_cluster_actions.OPERATION]
        self.assertEqual(audits[0]['outcome'], 'failed')

    def test_r8_galera_rejoin_uses_no_block_and_per_verb_sudo_check(self):
        self._stop_node('n3', seqno=90, safe=0)
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2, cluster_weight=2)

        # Granting only blocking `systemctl start` must NOT pass rejoin's --no-block sudo check.
        self.host_sudo_ok['db3.example'] = {'restart', 'start', 'stop'}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_denied:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx_denied.exception.code, 'sudo_denied')
        self.assertIn('systemctl start --no-block mariadb.service', ctx_denied.exception.sudoers_line)
        self.assertIn('systemctl start --no-block mariadb.service', ctx_denied.exception.fix)

        # With start --no-block granted, plan emits --no-block argv and verifies Joined -> Synced.
        self.host_sudo_ok['db3.example'] = {'restart_all'}
        self.ro_cmds.clear()
        planned = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(
            planned['commands'][0]['argv'],
            ['sudo', '-n', '--', 'systemctl', 'start', '--no-block', 'mariadb.service'],
        )
        self.assertEqual(
            planned['commands'][0]['command'],
            'sudo -n -- systemctl start --no-block mariadb.service',
        )
        self.assertEqual(
            planned['sudo']['matched_command'],
            '/usr/bin/systemctl start --no-block mariadb.service',
        )
        self.assertIn(
            ('db3.example', ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', '--no-block', 'mariadb.service']),
            self.ro_cmds,
        )

        # Simulate non-blocking return followed by Joining poll then Synced poll.
        polls = {'n': 0}
        orig_read_sql = remote_cluster_actions._read_sql_state

        def joining_then_synced(ws, route, *args, **kwargs):
            if self.write_cmds and route.get('host') == 'db3.example':
                polls['n'] += 1
                if polls['n'] == 1:
                    self.host_show['db3.example'] = _show_block(
                        unit='mariadb.service', active='activating', sub='start', pid=777, started='@1700000250')
                    self.host_sql['db3.example'] = _galera_sql_state(
                        'db3.example', 777, GCOMM_3, cluster_size=3, cluster_weight=3,
                        local_state=1, comment='Joining: receiving State Transfer', ready='OFF',
                        now='1700000255', uptime='5',
                    )
                    self.host_sql['db3.example']['ping_error'] = ConnectorError('ERROR 1047 (08S01): WSREP has not yet prepared node')
                elif polls['n'] >= 2:
                    self.host_show['db3.example'] = _show_block(
                        unit='mariadb.service', active='active', sub='running', pid=777, started='@1700000250')
                    self.host_sql['db3.example'] = _galera_sql_state(
                        'db3.example', 777, GCOMM_3, cluster_size=3, cluster_weight=3,
                        local_state=4, comment='Synced', ready='ON',
                        now='1700000260', uptime='10',
                    )
                    self.host_sftp['db3.example']['/run/mysqld/mysqld.pid'] = b'777\n'
            return orig_read_sql(ws, route, *args, **kwargs)

        def nb_write(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = nb_write
        # Two polls (Joining, then Synced): give verification room on a slow
        # runner; it ends as soon as the node reports Synced.
        with mock.patch.object(remote_cluster_actions, '_read_sql_state', side_effect=joining_then_synced), \
                mock.patch.object(remote_cluster_actions, 'VERIFY_GALERA_TIMEOUT_S', 15), \
                mock.patch.object(remote_actions, 'VERIFY_GALERA_TIMEOUT_S', 15):
            res = remote_cluster_actions.run(self._run_payload(planned, typed='galera-3'), self.workspace)
        self.assertEqual(res['status'], 'done')
        self.assertEqual(res['outcome'], 'ok')
        self.assertEqual(res['steps'][0]['verification']['state'], 'verified')
        self.assertEqual(self.write_cmds[0][1], ['sudo', '-n', '--', 'systemctl', 'start', '--no-block', 'mariadb.service'])

    def test_r9_acknowledge_waits_for_ssh_verification_and_after_report(self):
        def _insert_pending(action, cluster_kind, age_seconds):
            audit = dbops.AuditTrail(
                self.store, remote_cluster_actions.OPERATION if action.startswith('galera_') or action.startswith('ic_') else remote_actions.OPERATION,
                'ui', connection=self._conn_dict('n1'), safety={'type': 'production', 'read_only': False},
            )
            old_ts = (datetime.datetime.now(datetime.timezone.utc)
                      - datetime.timedelta(seconds=age_seconds)).isoformat()
            audit_id = audit.attempt(
                ['sudo -n -- systemctl start --no-block mariadb.service'],
                target={
                    'action': action,
                    'profile_id': 'n1',
                    'unit': 'mariadb.service',
                    'ssh_id': self.nodes['n1']['ssh']['id'],
                    'cluster_kind': cluster_kind,
                    'spawned_at': old_ts,
                },
            )
            conn = self.store._transaction()
            try:
                conn.execute('UPDATE audit SET attempted_at = ? WHERE id = ?', (old_ts, audit_id))
                conn.execute('COMMIT')
            finally:
                conn.close()
            return audit_id

        # 1. Galera action aged RUN_TIMEOUT + PENDING_MARGIN + 30 (990 s) or + VERIFY_GALERA_TIMEOUT_S (1260 s) is still too soon.
        for age_s in (
            cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN + 30,
            cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN + remote_actions.VERIFY_GALERA_TIMEOUT_S + 10,
        ):
            aid = _insert_pending('galera_rejoin', 'galera', age_s)
            with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                remote_actions.acknowledge({'connection': self._conn_dict('n1'), 'profile_id': 'n1'}, self.workspace)
            self.assertEqual(ctx.exception.code, 'too_soon', 'Expected too_soon for Galera pending audit at %s s' % age_s)
            dbops.complete(self.store, aid, 'unknown', outcome='unknown')

        # 2. Non-Galera action aged RUN_TIMEOUT + PENDING_MARGIN + VERIFY_TIMEOUT_S + 10 is still too soon while after-report runs.
        aid_ic = _insert_pending('ic_restart_member', 'group_replication',
                                 cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN + remote_actions.VERIFY_TIMEOUT_S + 10)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_ic:
            remote_actions.acknowledge({'connection': self._conn_dict('n1'), 'profile_id': 'n1'}, self.workspace)
        self.assertEqual(ctx_ic.exception.code, 'too_soon')
        dbops.complete(self.store, aid_ic, 'unknown', outcome='unknown')

        # 2b. With production verify timeouts (120 s vs 300 s), an age between the two waits
        # clears non-Galera but still blocks Galera. The last poll's bound is the sum of its
        # bounded calls (SEC N6), so the waits are 2143 s and 2323 s with today's timeouts.
        base = (cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN
                + remote_actions._verify_poll_bound_s() + remote_actions.SQL_TIMEOUT
                + 11 * remote_service.TIMEOUT)
        between = base + 120 + 10
        with mock.patch.object(remote_actions, 'VERIFY_TIMEOUT_S', 120), \
             mock.patch.object(remote_actions, 'VERIFY_GALERA_TIMEOUT_S', 300):
            aid_gal = _insert_pending('galera_rejoin', 'galera', between)
            with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_gal:
                remote_actions.acknowledge({'connection': self._conn_dict('n1'), 'profile_id': 'n1'}, self.workspace)
            self.assertEqual(ctx_gal.exception.code, 'too_soon')
            dbops.complete(self.store, aid_gal, 'unknown', outcome='unknown')

            aid_svc = _insert_pending('service_restart', None, between)
            svc_ack = remote_actions.acknowledge({'connection': self._conn_dict('n1'), 'profile_id': 'n1'}, self.workspace)
            self.assertEqual(svc_ack, {'acknowledged': True, 'audit_id': aid_svc})

        # 3. Once aged past SSH + verification + after-report + PENDING_MARGIN, acknowledge succeeds.
        aid_ok = _insert_pending('galera_rejoin', 'galera', base + remote_actions.VERIFY_GALERA_TIMEOUT_S + 10)
        ack_res = remote_actions.acknowledge({'connection': self._conn_dict('n1'), 'profile_id': 'n1'}, self.workspace)
        self.assertEqual(ack_res, {'acknowledged': True, 'audit_id': aid_ok})

        # 4. cluster_recovery (galera_host_command) still clears after RUN_TIMEOUT + PENDING_MARGIN (990 s).
        cr_audit = dbops.AuditTrail(
            self.store, cluster_recovery.OPERATION, 'ui',
            connection=self._conn_dict('n1'), safety={'type': 'production', 'read_only': False},
        )
        old_cr = (datetime.datetime.now(datetime.timezone.utc)
                  - datetime.timedelta(seconds=cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN + 30)).isoformat()
        cr_id = cr_audit.attempt(
            ['sudo -n -- systemctl start --no-block mariadb.service'],
            target={'node': 'n1', 'profile_id': 'n1', 'unit': 'mariadb.service',
                    'ssh_id': self.nodes['n1']['ssh']['id'], 'spawned_at': old_cr},
        )
        conn = self.store._transaction()
        try:
            conn.execute('UPDATE audit SET attempted_at = ? WHERE id = ?', (old_cr, cr_id))
            conn.execute('COMMIT')
        finally:
            conn.close()
        cr_ack = remote_actions.acknowledge({'connection': self._conn_dict('n1'), 'profile_id': 'n1'}, self.workspace)
        self.assertEqual(cr_ack, {'acknowledged': True, 'audit_id': cr_id})

    def test_r7_remote_actions_verification_failure_records_failed_audit_outcome(self):
        self.store.delete_connection_group(self.GROUP_NAME)
        prof = self.store.get('profile', 'n1')
        conn_d = {'host': prof['host'], 'port': prof['port'], 'user': prof['user'], 'profile_id': 'n1'}
        planned = remote_actions.plan(
            {'connection': conn_d, 'profile_id': 'n1', 'action': 'service_restart', 'options': {}},
            self.workspace,
        )

        orig_open_sql = remote_actions._open_sql

        def mutate_endpoint_during_verify(ws, route, *args, **kwargs):
            if self.write_cmds:
                ws.store.save('profile', {
                    'name': 'galera-1', 'host': 'moved-r7.example', 'port': 3306, 'user': 'ops', 'type': 'production',
                }, 'n1', password=self.nodes['n1']['db_pw'], remember=True)
            return orig_open_sql(ws, route, *args, **kwargs)

        def ok_restart(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.host_show[host] = _show_block(unit='mariadb.service', pid=888, started='@1700000300')
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = ok_restart
        with mock.patch.object(remote_actions, '_open_sql', side_effect=mutate_endpoint_during_verify):
            res = remote_actions.run(
                {'connection': conn_d, 'profile_id': 'n1', 'action': 'service_restart', 'options': {},
                 'review_token': planned['review_token'], 'typed': 'galera-1',
                 'progress_id': planned['progress_id']},
                self.workspace,
            )
        self.assertEqual(res['steps'][0]['verification']['state'], 'failed')
        audits = [a for a in self.store.audit_records() if a['operation'] == remote_actions.OPERATION]
        self.assertEqual(audits[0]['outcome'], 'failed')


if __name__ == '__main__':
    unittest.main()
