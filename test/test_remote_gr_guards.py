"""Regression tests for Group Replication guards and Phase 2 remote action hardening (RMF-B2).

Covers:
- RMBR-B F4 & F7: SQL_GR_VARS reads @@global.group_replication_group_name on MySQL 8.0/8.4
  and unpacks all 6 columns; a configured OFFLINE GR member gets every GR guard while an
  unconfigured GR plugin stays allowed.
- RMBR-A F9: multi-primary GR (group_replication_single_primary_mode=OFF) does not set
  primary_failover=True or emit a Make primary warning, while single-primary GR still does.
- RMBR-B F6(a): untrusted server text (wsrep_cluster_address URI options, non-enum GR
  member state) never leaks secrets or control sequences into refusals or audit records
  (without reading request_secrets.values(), preserving test_request_secrets_readers).
- RMBR-B F6(c): progress_id validation in run() and cancel() uses fullmatch and refuses a
  trailing newline.
- RMBR-B F6(d): final_check() in run() checks galera_node_revision before spawn (including
  inside cluster_recovery._SpawnGuard after review-token consumption).
"""
import unittest
from unittest import mock

from myflames import cluster_recovery, galera_host, remote_actions, request_secrets
from myflames.connector import ConnectorError
from test_remote_service_actions import RemoteActionsHarness


class GroupReplicationGuardTests(RemoteActionsHarness):
    """RMBR-B F4, RMBR-B F7 (OFFLINE GR member) and RMBR-A F9 (multi-primary GR)."""

    def _set_mysql_identity(self, version='8.4.7'):
        self.default_sql = dict(
            self.default_sql,
            identity=[['/run/mysqld/mysqld.pid', 'db1.example', '1700000100', version]],
            uptime=[['Uptime', '100']],
            main_pid=[['104']],
            galera_vars=[],
            galera_status=[],
        )

    def test_f4_sql_gr_vars_reads_group_name_and_refuses_configured_offline_member_on_80_and_84(self):
        # Engine ground truth: ../mysql-server/plugin/group_replication/src/plugin.cc:4414-4422,5367
        # defines group_replication_group_name; ps_information.cc:46-78,97-105 emits a single local
        # OFFLINE row both when unconfigured and when a configured member is OFFLINE.
        self.assertIn('@@global.group_replication_group_name', remote_actions.SQL_GR_VARS)

        group_uuid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        for version in ('8.0.41', '8.4.7'):
            with self.subTest(version=version):
                self._set_mysql_identity(version)
                # 6-column SQL_GR_VARS succeeds on 8.0/8.4 without falling back.
                self.default_sql['gr_vars'] = [[
                    'uuid-1', 'OFF', 'OFF', 'ON', 'OFF', group_uuid, None,
                ]]
                self.default_sql['gr_vars_fallback'] = []
                self.default_sql['gr_members'] = [
                    ['uuid-1', 'db1.example', 3306, 'OFFLINE', ''],
                ]
                for action in ('service_restart', 'service_stop'):
                    with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                        remote_actions.plan(self._plan_payload(action), self.workspace)
                    self.assertEqual(ctx.exception.code, 'gr_no_quorum')

                # Bootstrap ON on a configured OFFLINE member hits gr_bootstrap_on first.
                self.default_sql['gr_vars'] = [[
                    'uuid-1', 'OFF', 'ON', 'ON', 'OFF', group_uuid, None,
                ]]
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_boot:
                    remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
                self.assertEqual(ctx_boot.exception.code, 'gr_bootstrap_on')

                # Configured OFFLINE local member alongside 2 ONLINE peers hits gr_member_not_online.
                self.default_sql['gr_vars'] = [[
                    'uuid-1', 'OFF', 'OFF', 'ON', 'OFF', group_uuid, None,
                ]]
                self.default_sql['gr_members'] = [
                    ['uuid-1', 'db1.example', 3306, 'OFFLINE', ''],
                    ['uuid-2', 'db2.example', 3306, 'ONLINE', 'PRIMARY'],
                    ['uuid-3', 'db3.example', 3306, 'ONLINE', 'SECONDARY'],
                ]
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_off:
                    remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
                self.assertEqual(ctx_off.exception.code, 'gr_member_not_online')

                # Verify SQL_GR_VARS_FALLBACK was never needed on 8.0/8.4.
                queries = [sql for _host, sql in self.sql_queries]
                self.assertIn(remote_actions.SQL_GR_VARS, queries)
                self.assertNotIn(remote_actions.SQL_GR_VARS_FALLBACK, queries)
                self.sql_queries.clear()

    def test_f4_unconfigured_offline_gr_plugin_stays_allowed_while_unknown_group_name_fails_closed(self):
        self._set_mysql_identity('8.4.7')
        self.default_sql['gr_members'] = [
            ['uuid-1', 'db1.example', 3306, 'OFFLINE', ''],
        ]
        for empty_val in ('', None, 'NULL'):
            with self.subTest(empty_val=empty_val):
                self.default_sql['gr_vars'] = [[
                    'uuid-1', 'OFF', 'OFF', 'ON', 'OFF', empty_val, None,
                ]]
                planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
                self.assertIsNone(planned['cluster_impact'])

        # Fallback path (e.g. older server where SQL_GR_VARS fails) still reads group_name and guards OFFLINE.
        self.default_sql['gr_vars'] = ConnectorError('ERROR 1193 (HY000): Unknown system variable')
        self.default_sql['gr_vars_fallback'] = [
            ['server_uuid', 'uuid-1'],
            ['group_replication_group_name', 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'],
            ['group_replication_start_on_boot', 'OFF'],
            ['group_replication_bootstrap_group', 'OFF'],
            ['group_replication_single_primary_mode', 'ON'],
            ['super_read_only', 'OFF'],
        ]
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_fb:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx_fb.exception.code, 'gr_no_quorum')

        # Direct _check_gr_quorum check: missing group_replication_group_name fails closed on 1-row OFFLINE.
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_unknown:
            remote_actions._check_gr_quorum(
                'service_restart', 'restart', 'Restart service',
                {
                    'server_uuid': 'uuid-1',
                    'group_replication_start_on_boot': 'OFF',
                    'group_replication_bootstrap_group': 'OFF',
                    'group_replication_single_primary_mode': 'ON',
                },
                [{'member_id': 'uuid-1', 'member_host': 'db1', 'member_port': 3306,
                  'state': 'OFFLINE', 'role': ''}],
                None,
            )
        self.assertEqual(ctx_unknown.exception.code, 'gr_no_quorum')

    def test_f9_multi_primary_gr_skips_primary_failover_warning_and_single_primary_keeps_it(self):
        # Engine ground truth: ../mysql-server/plugin/group_replication/src/member_info.cc:626-628
        # reports every ONLINE member as PRIMARY in multi-primary mode, and
        # gcs_event_handlers.cc:1000-1002 skips leader election when !in_primary_mode().
        self._set_mysql_identity('8.4.7')
        group_uuid = 'cccccccc-cccc-cccc-cccc-cccccccccccc'
        multi_members = [
            ['uuid-1', 'db1.example', 3306, 'ONLINE', 'PRIMARY'],
            ['uuid-2', 'db2.example', 3306, 'ONLINE', 'PRIMARY'],
            ['uuid-3', 'db3.example', 3306, 'ONLINE', 'PRIMARY'],
        ]
        self.default_sql['gr_vars'] = [[
            'uuid-1', 'ON', 'OFF', 'OFF', 'OFF', group_uuid, None,
        ]]
        self.default_sql['gr_members'] = multi_members

        for action in ('service_restart', 'service_stop'):
            with self.subTest(action=action):
                planned = remote_actions.plan(self._plan_payload(action), self.workspace)
                impact = planned['cluster_impact']
                self.assertEqual(impact['kind'], 'group_replication')
                self.assertIs(impact['single_primary_mode'], False)
                self.assertIs(impact['primary_failover'], False)
                self.assertFalse(any('failover' in w.lower() or 'make primary' in w.lower()
                                     for w in planned['warnings']))

        # Direct ic_restart_member check in multi-primary mode also skips primary_failover.
        impact, warnings = remote_actions._check_gr_quorum(
            'ic_restart_member', 'restart', 'Restart InnoDB Cluster member',
            {
                'server_uuid': 'uuid-1',
                'group_replication_group_name': group_uuid,
                'group_replication_start_on_boot': 'ON',
                'group_replication_bootstrap_group': 'OFF',
                'group_replication_single_primary_mode': 'OFF',
                'persisted_group_replication_bootstrap_group': None,
                'persisted_bootstrap_group_status': 'checked',
            },
            [
                {'member_id': 'uuid-1', 'state': 'ONLINE', 'role': 'PRIMARY'},
                {'member_id': 'uuid-2', 'state': 'ONLINE', 'role': 'PRIMARY'},
                {'member_id': 'uuid-3', 'state': 'ONLINE', 'role': 'PRIMARY'},
            ],
            None,
        )
        self.assertIs(impact['single_primary_mode'], False)
        self.assertIs(impact['primary_failover'], False)
        # Only the option-file note (the persisted value was read): no failover warning.
        self.assertEqual(warnings, [impact['bootstrap_group_my_cnf_note']])

        # 2-node multi-primary still refuses on quorum loss.
        self.default_sql['gr_members'] = multi_members[:2]
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_loss:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx_loss.exception.code, 'gr_quorum_loss')

        # Single-primary mode (ON) with PRIMARY target still sets primary_failover=True and warns.
        self.default_sql['gr_vars'] = [[
            'uuid-1', 'ON', 'OFF', 'ON', 'OFF', group_uuid, None,
        ]]
        self.default_sql['gr_members'] = [
            ['uuid-1', 'db1.example', 3306, 'ONLINE', 'PRIMARY'],
            ['uuid-2', 'db2.example', 3306, 'ONLINE', 'SECONDARY'],
            ['uuid-3', 'db3.example', 3306, 'ONLINE', 'SECONDARY'],
        ]
        sp_plan = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertIs(sp_plan['cluster_impact']['single_primary_mode'], True)
        self.assertIs(sp_plan['cluster_impact']['primary_failover'], True)
        self.assertTrue(any('failover' in w.lower() and 'make primary' in w.lower()
                            for w in sp_plan['warnings']))


class SmallHardeningTests(RemoteActionsHarness):
    """RMBR-B F6(a) refusal redaction, F6(c) progress_id fullmatch, F6(d) final_check galera_node_revision."""

    def _set_galera_healthy(self, cluster_address='gcomm://db1,db2,db3'):
        self.default_sql = dict(
            self.default_sql,
            identity=[['/run/mysqld/mysqld.pid', 'db1.example', '1700000100', '11.4.4-MariaDB']],
            uptime=[['Uptime', '100']],
            main_pid=[['104']],
            galera_vars=[
                ['wsrep_on', 'ON'],
                ['wsrep_cluster_address', cluster_address],
                ['wsrep_provider_options', 'pc.weight = 1;'],
                ['wsrep_desync', 'OFF'],
            ],
            galera_status=[
                ['wsrep_cluster_status', 'Primary'],
                ['wsrep_cluster_size', '3'],
                ['wsrep_cluster_weight', '3'],
                ['wsrep_local_state', '4'],
                ['wsrep_local_state_comment', 'Synced'],
                ['wsrep_ready', 'ON'],
                ['wsrep_cluster_state_uuid', '11111111-1111-1111-1111-111111111111'],
                ['wsrep_gcomm_uuid', '22222222-2222-2222-2222-222222222222'],
            ],
            gr_vars=None,
            gr_members=[],
        )

    def test_f6a_bootstrap_cluster_address_refusal_redacts_request_secrets_in_plan_and_run(self):
        hostile_addr = 'gcomm://0.0.0.0?a=db-secret-value-42&b=ssh-secret-value-99&\x1b[31mred'
        # Plan: untrusted wsrep_cluster_address echoing secrets must be redacted in RemoteActionRefusal.
        self._set_galera_healthy(cluster_address=hostile_addr)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_plan:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx_plan.exception.code, 'galera_bootstrap_config')
        plan_msg = str(ctx_plan.exception)
        self.assertIn('(0.0.0.0)', plan_msg)
        self.assertNotIn('db-secret-value-42', plan_msg)
        self.assertNotIn('ssh-secret-value-99', plan_msg)
        self.assertNotIn('\x1b', plan_msg)

        # IPv6 unspecified address also emits only the canonical wildcard IP.
        ipv6_msg = remote_actions._bootstrap_cluster_address_problem(
            'gcomm://[0:0:0:0:0:0:0:0]:4567?k=db-secret-value-42'
        )
        self.assertIn('(::)', ipv6_msg)
        self.assertNotIn('db-secret-value-42', ipv6_msg)

        # Run: plan while healthy, then drift to hostile wsrep_cluster_address during run preflight
        # (before run() assigns db_password / ssh_secret). Both response and audit must redact secrets.
        self._set_galera_healthy(cluster_address='gcomm://db1,db2,db3')
        planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self._set_galera_healthy(cluster_address=hostile_addr)
        result = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)
        self.assertEqual(result['status'], 'refused')
        self.assertEqual(result['outcome'], 'galera_bootstrap_config')
        self.assertEqual(self.write_cmds, [])
        for text in (result['message'], result['steps'][0]['reason'], self.store.audit_records()[0]['message']):
            self.assertNotIn('db-secret-value-42', text)
            self.assertNotIn('ssh-secret-value-99', text)
            self.assertNotIn('\x1b', text)

        # GR member state echoed in refusal also redacts request secrets and ANSI escapes.
        with request_secrets.scope():
            request_secrets.capture('db-secret-value-42')
            with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_gr:
                remote_actions._check_gr_quorum(
                    'service_restart', 'restart', 'Restart service',
                    {
                        'server_uuid': 'uuid-1',
                        'group_replication_group_name': 'dddddddd-dddd-dddd-dddd-dddddddddddd',
                        'group_replication_start_on_boot': 'ON',
                        'group_replication_bootstrap_group': 'OFF',
                        'group_replication_single_primary_mode': 'ON',
                    },
                    [
                        {'member_id': 'uuid-1', 'state': 'ONLINE', 'role': 'PRIMARY'},
                        {'member_id': 'uuid-2', 'state': 'ONLINE', 'role': 'SECONDARY'},
                        {'member_id': 'uuid-3', 'state': 'BAD_db-secret-value-42_\x1b[31m', 'role': 'SECONDARY'},
                    ],
                    None,
                )
        self.assertEqual(ctx_gr.exception.code, 'gr_unhealthy_member')
        self.assertNotIn('db-secret-value-42', str(ctx_gr.exception))
        self.assertNotIn('\x1b', str(ctx_gr.exception))

    def test_f6c_progress_id_rejects_trailing_newline_in_run_and_cancel(self):
        planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        bad_pid = planned['progress_id'] + '\n'

        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_run:
            remote_actions.run(
                self._run_payload(dict(planned, progress_id=bad_pid), typed='db1-prod'),
                self.workspace,
            )
        self.assertEqual(ctx_run.exception.code, 'invalid_request')
        self.assertEqual(self.write_cmds, [])

        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_cancel:
            remote_actions.cancel(
                {'connection': self._conn_dict(), 'profile_id': 'p1', 'progress_id': bad_pid},
                self.workspace,
            )
        self.assertEqual(ctx_cancel.exception.code, 'invalid_request')

    def _put_p1_in_group(self):
        self.store.save_connection_group('gal-topo', ['p1'])
        self.profile = self.store.get('profile', 'p1')

    def test_f6d_final_check_checks_galera_node_revision_inside_spawn_guard(self):
        self._put_p1_in_group()
        # Save an initial galera_node record so plan binds its revision.
        self.store.galera_node_save('p1', {
            'ssh_connection_id': self.ssh['id'],
            'sftp_state_dir': '/var/lib/mysql',
            'sudo': True,
            'install': {'kind': 'systemd', 'unit': 'mysql.service', 'state_dir': '/var/lib/mysql',
                        'datadir': '/var/lib/mysql',
                        'config': {'wsrep_new_cluster': False, 'wsrep_cluster_address': 'gcomm://db1,db2,db3'}},
            'install_provenance': {'gcomm_uuid': '22222222-2222-2222-2222-222222222222', 'at': '2026-12-08T10:00:00Z'},
            'bound': self.store._galera_profile_bound(self.profile),
        })
        # The saved Galera record names this server a Galera node, so it answers as one: a saved
        # Galera node that reports no membership refuses cluster_state_unreadable (SEC N1).
        from test_remote_cluster_actions import _galera_sql_state
        galera_answer = _galera_sql_state('db1.example', 104, '22222222-2222-2222-2222-222222222222')
        self.default_sql = dict(self.default_sql, galera_vars=galera_answer['galera_vars'],
                                galera_status=galera_answer['galera_status'])
        planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)

        # Mutate galera_node AFTER review token consumption, immediately before _SpawnGuard runs.
        orig_host_run = self._fake_host_run
        bumped = [False]

        def bump_galera_before_spawn(argv, record, secret, timeout_s, **kwargs):
            if not kwargs.get('read_only') and not bumped[0]:
                bumped[0] = True
                self.store.galera_node_save('p1', {
                    'ssh_connection_id': self.ssh['id'],
                    'sftp_state_dir': '/var/lib/mysql',
                    'sudo': True,
                    'install': {'kind': 'systemd', 'unit': 'mysql.service', 'state_dir': '/var/lib/mysql',
                                'datadir': '/var/lib/mysql',
                                'config': {'wsrep_new_cluster': True, 'wsrep_cluster_address': 'gcomm://db1,db2,db3'}},
                    'install_provenance': {'gcomm_uuid': '22222222-2222-2222-2222-222222222222', 'at': '2026-12-08T10:05:00Z'},
                    'bound': self.store._galera_profile_bound(self.profile),
                })
            return orig_host_run(argv, record, secret, timeout_s, **kwargs)

        with mock.patch.object(galera_host, 'run', side_effect=bump_galera_before_spawn):
            result = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)

        self.assertTrue(bumped[0])
        self.assertEqual(result['status'], 'refused')
        self.assertEqual(result['outcome'], 'galera_node_changed')
        self.assertEqual(self.write_cmds, [])
        self.assertEqual(self.store.audit_records()[0]['status'], 'refused')

    def test_f6d_final_check_refuses_when_galera_node_added_after_none_plan(self):
        self._put_p1_in_group()
        # Plan when no galera_node exists (galera_node_revision is None).
        self.assertIsNone(self.store.galera_node_effective('p1'))
        planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)

        orig_host_run = self._fake_host_run
        added = [False]

        def add_galera_before_spawn(argv, record, secret, timeout_s, **kwargs):
            if not kwargs.get('read_only') and not added[0]:
                added[0] = True
                self.store.galera_node_save('p1', {
                    'ssh_connection_id': self.ssh['id'],
                    'sftp_state_dir': '/var/lib/mysql',
                    'sudo': True,
                    'install': {'kind': 'systemd', 'unit': 'mysql.service', 'state_dir': '/var/lib/mysql',
                                'datadir': '/var/lib/mysql',
                                'config': {'wsrep_new_cluster': True}},
                    'bound': self.store._galera_profile_bound(self.profile),
                })
            return orig_host_run(argv, record, secret, timeout_s, **kwargs)

        with mock.patch.object(galera_host, 'run', side_effect=add_galera_before_spawn):
            result = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)

        self.assertTrue(added[0])
        self.assertEqual(result['status'], 'refused')
        self.assertEqual(result['outcome'], 'galera_node_changed')
        self.assertEqual(self.write_cmds, [])
        self.assertEqual(self.store.audit_records()[0]['status'], 'refused')


if __name__ == '__main__':
    unittest.main()
