"""Regression tests for node operations re-review findings N1, N2 and N4 (Lane RMF-C).

- N1: _read_after_report runs only when verification.state == 'verified' (in both
  remote_actions and remote_cluster_actions); _read_after_report and
  _verify_cluster_node's poll_guard check link_core, ssh_record_hash and host keys
  so nothing reads or records last_proved against a drifted SSH connection, link or key.
- N2: remote_actions._pending_rows and acknowledge match pending topology claims
  via member_profile_ids, member_ssh_units and member_gcomm_uuids so a Phase 2
  service action on a peer refuses across processes while a bootstrap claim is pending.
- N4: Galera state comment in verification detail is allowlisted to the Galera
  provider's own state strings (../galera/galera/src/replicator_smm_stats.cpp:28-65,263-273)
  and never echoes untrusted server text.
"""
import contextlib
import datetime
import os
from pathlib import Path
import sys
import types
import unittest
from unittest import mock

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
if _TEST_DIR not in sys.path:
    sys.path.insert(0, _TEST_DIR)

from myflames import (
    cluster_recovery,
    dbops,
    remote_actions,
    remote_cluster_actions,
    remote_service,
    ssh_connections,
)
from myflames.connector import ConnectorError
from myflames.workspace_store import WorkspaceStore

import test_remote_proof_binding as _pb_mod
from test_remote_cluster_actions import (
    ClusterActionsHarness,
    GCOMM_1,
    GCOMM_2,
    GCOMM_3,
    GR_UUID_1,
    GR_UUID_2,
    GR_UUID_3,
    STATE_UUID,
    _fake_ssh_pubkey_line as _cl_pubkey_line,
    _galera_sql_state,
    _grastate_bytes,
    _ic_sql_state,
    _show_block as _cl_show_block,
)


def _ic_state(hostname, pid, server_uuid, members, now='1700000100', uptime='100'):
    state = _ic_sql_state(hostname, pid, server_uuid, members, now=now, uptime=uptime)
    if 'group_replication_group_name' in remote_actions.SQL_GR_VARS:
        row = list(state['gr_vars'][0])
        if len(row) == 5:
            row.append('cccccccc-cccc-cccc-cccc-cccccccccccc')
        state['gr_vars'] = [row]
    return state


class Phase2ReReviewFixesTests(unittest.TestCase):
    """N1 tests for remote_actions.run and _read_after_report."""

    setUp = _pb_mod.RemoteProofBindingTests.setUp
    _clear_runs = _pb_mod.RemoteProofBindingTests._clear_runs
    _conn_dict = _pb_mod.RemoteProofBindingTests._conn_dict
    _plan = _pb_mod.RemoteProofBindingTests._plan
    _run = _pb_mod.RemoteProofBindingTests._run
    _fake_ssh_options = _pb_mod.RemoteProofBindingTests._fake_ssh_options
    _fake_local_ssh_tool = _pb_mod.RemoteProofBindingTests._fake_local_ssh_tool
    _fake_host_run = _pb_mod.RemoteProofBindingTests._fake_host_run

    def test_n1_failed_and_timeout_verification_never_call_read_service(self):
        # 1. Timeout (restarted_ok=False: PID and started_at unchanged) must skip _read_after_report.
        planned = self._plan('service_restart')

        def noop_restart(argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            on_spawn()
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = noop_restart
        read_calls = []
        orig_read = remote_service.read_service

        def spy_read(*args, **kwargs):
            read_calls.append((args, kwargs))
            return orig_read(*args, **kwargs)

        with mock.patch.object(remote_actions, 'VERIFY_TIMEOUT_S', 0.05), \
                mock.patch.object(remote_service, 'read_service', side_effect=spy_read):
            res = self._run(planned)
        self.assertEqual(res['status'], 'done')
        self.assertEqual(res['steps'][0]['verification']['state'], 'timeout')
        self.assertIsNone(res['after_report'])
        self.assertEqual(read_calls, [])
        self.assertIsNone(self.store.remote_access_get('p1')['last_proved'])

        # 2. Failed verification on known_hosts drift must never call read_service.
        planned2 = self._plan('service_restart')
        alt_line, _alt_fp = _pb_mod._fake_ssh_pubkey_line('db1.example', seed=b'n1-kh-drift')

        def drift_kh(path):
            if path == '/etc/hostname':
                self.kh_path.write_text(alt_line, encoding='utf-8')

        def arm_drift(argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            on_spawn()
            self.show_text = _pb_mod._show_block(pid=208, started='@1700000200')
            self.sql_identity = [['/run/mysqld/mysqld.pid', 'db1.example', '1700000210', '8.4.7']]
            self.sql_uptime = [['Uptime', '10']]
            self.sql_main_pid = [['208']]
            self.sftp_files['/run/mysqld/mysqld.pid'] = b'208\n'
            self.sftp_read_hook = drift_kh
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = arm_drift
        with mock.patch.object(remote_service, 'read_service', side_effect=spy_read):
            res2 = self._run(planned2)
        self.assertEqual(res2['status'], 'failed')
        self.assertEqual(res2['steps'][0]['verification']['state'], 'failed')
        self.assertIsNone(res2['after_report'])
        self.assertEqual(read_calls, [])
        self.assertIsNone(self.store.remote_access_get('p1')['last_proved'])

    def test_n1_read_after_report_guards_link_core_ssh_hash_and_host_keys(self):
        pre = remote_actions._preflight(self.workspace, self._conn_dict(), 'p1', 'service_restart')

        read_calls = []
        orig_read = remote_service.read_service

        def spy_read(*args, **kwargs):
            read_calls.append(1)
            return orig_read(*args, **kwargs)

        # Missing trust/link_core/ssh fails closed without calling read_service.
        with mock.patch.object(remote_service, 'read_service', side_effect=spy_read):
            self.assertIsNone(remote_actions._read_after_report(self.workspace, {'ctx': pre['ctx']}))
        self.assertEqual(read_calls, [])

        # 1. Host key drift before _read_after_report -> None, zero read_service calls, no last_proved.
        alt_line, _alt_fp = _pb_mod._fake_ssh_pubkey_line('db1.example', seed=b'n1-after-kh-drift')
        self.kh_path.write_text(alt_line, encoding='utf-8')
        with mock.patch.object(remote_service, 'read_service', side_effect=spy_read):
            rep_kh = remote_actions._read_after_report(self.workspace, pre)
        self.assertIsNone(rep_kh)
        self.assertEqual(read_calls, [])
        self.assertIsNone(self.store.remote_access_get('p1')['last_proved'])
        self.kh_path.write_text(self.kh_line, encoding='utf-8')

        # 2. SSH connection edited before _read_after_report -> None, zero read_service calls.
        ssh_connections.save(self.store, {
            'connection': {
                'id': self.ssh['id'],
                'name': 'DB1 SSH Renamed',
                'host': 'db1.example',
                'port': 22,
                'user': 'ops',
                'auth': 'password',
            },
            'secret': 'ssh-secret-value-99',
        })
        with mock.patch.object(remote_service, 'read_service', side_effect=spy_read):
            rep_ssh = remote_actions._read_after_report(self.workspace, pre)
        self.assertIsNone(rep_ssh)
        self.assertEqual(read_calls, [])
        self.assertIsNone(self.store.remote_access_get('p1')['last_proved'])

        # Refresh pre after restoring SSH; test remote_access link change.
        pre2 = remote_actions._preflight(self.workspace, self._conn_dict(), 'p1', 'service_restart')
        cur_link = self.store.remote_access_get('p1')
        self.store.remote_access_save(
            'p1',
            {'ssh_connection_id': self.ssh['id'], 'unit': 'mariadb.service'},
            expect_revision=cur_link['revision'],
        )
        with mock.patch.object(remote_service, 'read_service', side_effect=spy_read):
            rep_link = remote_actions._read_after_report(self.workspace, pre2)
        self.assertIsNone(rep_link)
        self.assertEqual(read_calls, [])
        self.assertIsNone(self.store.remote_access_get('p1')['last_proved'])

        # 3. Restore unit, verify unchanged _read_after_report succeeds, and mid-read drift aborts.
        cur_link2 = self.store.remote_access_get('p1')
        self.store.remote_access_save(
            'p1',
            {'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service'},
            expect_revision=cur_link2['revision'],
        )
        pre3 = remote_actions._preflight(self.workspace, self._conn_dict(), 'p1', 'service_restart')

        def mid_read_kh_edit(path):
            if path == '/etc/hostname':
                self.kh_path.write_text(alt_line, encoding='utf-8')

        self.sftp_read_hook = mid_read_kh_edit
        rep_mid = remote_actions._read_after_report(self.workspace, pre3)
        self.assertIsNone(rep_mid)
        self.assertIsNone(self.store.remote_access_get('p1')['last_proved'])

        # 4. Unchanged path returns a valid remote-service-1.1 report.
        self.kh_path.write_text(self.kh_line, encoding='utf-8')
        self.sftp_read_hook = None
        rep_ok = remote_actions._read_after_report(self.workspace, pre3)
        self.assertIsNotNone(rep_ok)
        self.assertEqual(rep_ok['schema'], 'remote-service-1.1')

    def test_n1_verified_restart_returns_after_report_after_revision_bump(self):
        # Successful verification records last_proved (bumping remote_access revision);
        # _read_after_report must still succeed on the bumped revision and return a report.
        planned = self._plan('service_restart')

        def ok_restart(argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            on_spawn()
            self.show_text = _pb_mod._show_block(pid=208, started='@1700000200')
            self.sql_identity = [['/run/mysqld/mysqld.pid', 'db1.example', '1700000210', '8.4.7']]
            self.sql_uptime = [['Uptime', '10']]
            self.sql_main_pid = [['208']]
            self.sftp_files['/run/mysqld/mysqld.pid'] = b'208\n'
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = ok_restart
        res = self._run(planned)
        self.assertEqual(res['status'], 'done')
        self.assertEqual(res['steps'][0]['verification']['state'], 'verified')
        self.assertIsNotNone(res['after_report'])
        self.assertEqual(res['after_report']['schema'], 'remote-service-1.1')
        self.assertIsNotNone(self.store.remote_access_get('p1')['last_proved'])


class ClusterReReviewFixesTests(ClusterActionsHarness):
    """N1 (cluster), N2 (cross-process topology claim) and N4 (Galera comment) tests."""

    @contextlib.contextmanager
    def _verify_window(self, seconds):
        """Widen the Galera verification window (the harness uses 0.25 s) for a
        case that needs a second poll to reach its verdict, so the result does
        not depend on the runner's speed: on a loaded CI runner the first poll
        alone took longer than 0.25 s and the run ended 'joining' after it. The
        second poll returns the verdict, so a wide window costs nothing."""
        with mock.patch.object(remote_cluster_actions, 'VERIFY_GALERA_TIMEOUT_S', seconds), \
                mock.patch.object(remote_actions, 'VERIFY_GALERA_TIMEOUT_S', seconds):
            yield

    def _setup_ic_cluster(self):
        members = [
            [GR_UUID_1, 'db1.example', 3306, 'ONLINE', 'PRIMARY'],
            [GR_UUID_2, 'db2.example', 3306, 'ONLINE', 'SECONDARY'],
            [GR_UUID_3, 'db3.example', 3306, 'ONLINE', 'SECONDARY'],
        ]
        for pid, uuid in (('n1', GR_UUID_1), ('n2', GR_UUID_2), ('n3', GR_UUID_3)):
            host = self.nodes[pid]['host']
            os_pid = self.nodes[pid]['os_pid']
            self.host_sql[host] = _ic_state(host, os_pid, uuid, members)
            self.host_show[host] = _cl_show_block(unit='mysql.service', pid=os_pid, started='@1700000000')
            self.host_sudo_ok[host] = {'restart', 'start', 'stop'}
            cur = self.store.remote_access_get(pid)
            self.store.remote_access_save(
                pid,
                {'ssh_connection_id': self.nodes[pid]['ssh']['id'], 'unit': 'mysql.service'},
                expect_revision=cur['revision'],
            )
            self.nodes[pid]['unit'] = 'mysql.service'
            self._record_proof(pid)
        return members

    def test_n1_cluster_verify_poll_guard_catches_kh_ssh_link_drift_and_skips_after_report(self):
        members = self._setup_ic_cluster()
        alt_line, alt_fp = _cl_pubkey_line('db2.example', seed=b'n1-cluster-kh-drift')
        read_calls = []
        orig_read = remote_service.read_service

        def spy_read(*args, **kwargs):
            read_calls.append(1)
            return orig_read(*args, **kwargs)

        # 1. known_hosts changes during _verify_cluster_node on ic_restart_member.
        planned = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n2'), self.workspace)
        old_lp = dict(self.store.remote_access_get('n2')['last_proved'])
        kh_file = self.nodes['n2']['kh_path']
        orig_kh = kh_file.read_text(encoding='utf-8')

        def mutate_kh_during_verify(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.host_show[host] = _cl_show_block(unit='mysql.service', pid=402, started='@1700000200')
            self.host_sql[host] = _ic_state(host, 402, GR_UUID_2, members, now='1700000205', uptime='5')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = b'402\n'
            # Rewrite db2.example key line in known_hosts right after restart exits.
            lines = [ln for ln in orig_kh.splitlines(True) if not ln.startswith('db2.example ')]
            kh_file.write_text(''.join(lines) + alt_line, encoding='utf-8')
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = mutate_kh_during_verify
        with mock.patch.object(remote_service, 'read_service', side_effect=spy_read):
            res_kh = remote_cluster_actions.run(
                self._run_payload(planned, typed=self.nodes['n2']['name']), self.workspace)
        self.assertEqual(res_kh['status'], 'done')
        self.assertEqual(res_kh['steps'][0]['verification']['state'], 'failed')
        self.assertIsNone(res_kh['after_report'])
        self.assertEqual(read_calls, [])
        self.assertEqual(self.store.remote_access_get('n2')['last_proved']['host_key_fingerprint'], old_lp['host_key_fingerprint'])
        self.assertNotEqual(self.store.remote_access_get('n2')['last_proved']['host_key_fingerprint'], alt_fp)

        # Restore known_hosts and PID state.
        kh_file.write_text(orig_kh, encoding='utf-8')
        self.host_show['db2.example'] = _cl_show_block(unit='mysql.service', pid=102, started='@1700000000')
        self.host_sql['db2.example'] = _ic_state('db2.example', 102, GR_UUID_2, members)
        self.host_sftp['db2.example']['/run/mysqld/mysqld.pid'] = b'102\n'

        # 2. SSH connection edited during _verify_cluster_node.
        planned_ssh = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n2'), self.workspace)

        def mutate_ssh_during_verify(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.host_show[host] = _cl_show_block(unit='mysql.service', pid=403, started='@1700000210')
            self.host_sql[host] = _ic_state(host, 403, GR_UUID_2, members, now='1700000215', uptime='5')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = b'403\n'
            ssh_connections.save(self.store, {
                'connection': {
                    'id': self.nodes['n2']['ssh']['id'],
                    'name': 'Node2 SSH Tampered',
                    'host': 'db2.example',
                    'port': 22,
                    'user': 'ops',
                    'auth': 'password',
                },
                'secret': self.nodes['n2']['ssh_pw'],
            })
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = mutate_ssh_during_verify
        with mock.patch.object(remote_service, 'read_service', side_effect=spy_read):
            res_ssh = remote_cluster_actions.run(
                self._run_payload(planned_ssh, typed=self.nodes['n2']['name']), self.workspace)
        self.assertEqual(res_ssh['status'], 'done')
        self.assertEqual(res_ssh['steps'][0]['verification']['state'], 'failed')
        self.assertIsNone(res_ssh['after_report'])
        self.assertEqual(read_calls, [])

        # 3. remote_access link edited during _verify_cluster_node.
        self.host_show['db2.example'] = _cl_show_block(unit='mysql.service', pid=102, started='@1700000000')
        self.host_sql['db2.example'] = _ic_state('db2.example', 102, GR_UUID_2, members)
        self.host_sftp['db2.example']['/run/mysqld/mysqld.pid'] = b'102\n'
        planned_link = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n2'), self.workspace)

        def mutate_link_during_verify(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.host_show[host] = _cl_show_block(unit='mysql.service', pid=404, started='@1700000220')
            self.host_sql[host] = _ic_state(host, 404, GR_UUID_2, members, now='1700000225', uptime='5')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = b'404\n'
            cur = self.store.remote_access_get('n2')
            self.store.remote_access_save(
                'n2',
                {'ssh_connection_id': self.nodes['n2']['ssh']['id'], 'unit': 'mariadb.service'},
                expect_revision=cur['revision'],
            )
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = mutate_link_during_verify
        with mock.patch.object(remote_service, 'read_service', side_effect=spy_read):
            res_link = remote_cluster_actions.run(
                self._run_payload(planned_link, typed=self.nodes['n2']['name']), self.workspace)
        self.assertEqual(res_link['status'], 'done')
        self.assertEqual(res_link['steps'][0]['verification']['state'], 'failed')
        self.assertIsNone(res_link['after_report'])
        self.assertEqual(read_calls, [])

    def test_n1_cluster_verified_single_and_rolling_return_after_report(self):
        # 1. Verified single cluster action (ic_restart_member) returns after_report after revision bump.
        members = self._setup_ic_cluster()
        planned = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n2'), self.workspace)

        def ok_ic_restart(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.host_show[host] = _cl_show_block(unit='mysql.service', pid=410, started='@1700000300')
            self.host_sql[host] = _ic_state(host, 410, GR_UUID_2, members, now='1700000305', uptime='5')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = b'410\n'
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = ok_ic_restart
        res = remote_cluster_actions.run(
            self._run_payload(planned, typed=self.nodes['n2']['name']), self.workspace)
        self.assertEqual(res['status'], 'done')
        self.assertEqual(res['steps'][0]['verification']['state'], 'verified')
        self.assertIsNotNone(res['after_report'])
        self.assertEqual(res['after_report']['schema'], 'remote-service-1.1')

    def test_n1_cluster_rolling_restart_returns_after_report_and_guards_drift(self):
        # Verified rolling restart across 3 Galera nodes returns after_report even though each
        # node's verification bumped remote_access revision.
        planned = remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)

        def ok_rolling_write(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.next_pid += 1
            new_pid = self.next_pid
            info = self.nodes[self.host_to_pid[host]]
            self.host_show[host] = _cl_show_block(unit='mariadb.service', pid=new_pid, started='@1700000300')
            self.host_sql[host] = _galera_sql_state(
                host, new_pid, info['gcomm'], cluster_size=3, cluster_weight=3,
                now='1700000305', uptime='5',
            )
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = ('%d\n' % new_pid).encode('utf-8')
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = ok_rolling_write
        res = remote_cluster_actions.run(
            self._run_payload(planned, typed=self.GROUP_NAME), self.workspace)
        self.assertEqual(res['status'], 'done')
        self.assertEqual(len(res['steps']), 3)
        self.assertTrue(all(s['verification']['state'] == 'verified' for s in res['steps']))
        self.assertIsNotNone(res['after_report'])
        self.assertEqual(res['after_report']['schema'], 'remote-service-1.1')

        # If known_hosts changes after the final node verifies and before _read_after_report,
        # _read_after_report must return None without calling read_service.
        planned2 = remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
        kh_file = self.nodes['n1']['kh_path']
        orig_kh = kh_file.read_text(encoding='utf-8')
        alt_line, _alt_fp = _cl_pubkey_line('db1.example', seed=b'n1-rolling-after-drift')
        read_calls = []
        orig_read = remote_service.read_service
        orig_verify = remote_cluster_actions._verify_cluster_node
        verified_count = {'n': 0}

        def drift_after_last_verify(ws, node_ctx, cancel_event):
            ver, proved = orig_verify(ws, node_ctx, cancel_event)
            if ver.get('state') == 'verified':
                verified_count['n'] += 1
                if verified_count['n'] == 3:
                    lines = [ln for ln in orig_kh.splitlines(True) if not ln.startswith('db1.example ')]
                    kh_file.write_text(''.join(lines) + alt_line, encoding='utf-8')
            return ver, proved

        with mock.patch.object(remote_cluster_actions, '_verify_cluster_node', side_effect=drift_after_last_verify), \
                mock.patch.object(remote_service, 'read_service', side_effect=lambda *a, **kw: (read_calls.append(1), orig_read(*a, **kw))[1]):
            res2 = remote_cluster_actions.run(
                self._run_payload(planned2, typed=self.GROUP_NAME), self.workspace)
        self.assertEqual(res2['status'], 'done')
        self.assertIsNone(res2['after_report'])
        self.assertEqual(read_calls, [])

    def test_n1_cluster_verify_multi_iteration_keeps_own_revision_and_catches_later_drift(self):
        # 1. Multi-iteration Galera rejoin: poll 1 proves & bumps revision while Joined (state 3),
        #    poll 2 sees Synced (state 4) -> verified and returns after_report.
        self._stop_node('n3', seqno=90, safe=0)
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2, cluster_weight=2)
        polls = {'n': 0}

        def start_joined(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.host_show[host] = _cl_show_block(unit='mariadb.service', pid=720, started='@1700000400')
            self.host_sql[host] = _galera_sql_state(
                host, 720, GCOMM_3, cluster_size=3, cluster_weight=3,
                local_state=3, comment='Joined', ready='OFF', now='1700000405', uptime='5',
            )
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = b'720\n'
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        orig_read_sql = remote_cluster_actions._read_sql_state

        def promote_on_second_poll(ws, route, *args, **kwargs):
            if self.write_cmds and route.get('host') == 'db3.example':
                polls['n'] += 1
                if polls['n'] == 2:
                    self.host_sql['db3.example'] = _galera_sql_state(
                        'db3.example', 720, GCOMM_3, cluster_size=3, cluster_weight=3,
                        local_state=4, comment='Synced', ready='ON', now='1700000407', uptime='7',
                    )
            return orig_read_sql(ws, route, *args, **kwargs)

        self.write_cmds.clear()
        self.write_handler = start_joined
        p1 = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        with self._verify_window(30.0), \
                mock.patch.object(remote_cluster_actions, '_read_sql_state', side_effect=promote_on_second_poll):
            r1 = remote_cluster_actions.run(self._run_payload(p1, typed='galera-3'), self.workspace)
        self.assertGreaterEqual(polls['n'], 2)
        self.assertEqual(r1['steps'][0]['verification']['state'], 'verified')
        self.assertIsNotNone(r1['after_report'])
        self.assertEqual(r1['after_report']['schema'], 'remote-service-1.1')

        # 2. External link edit between poll 1 (after own revision bump) and poll 2 -> failed, no after_report.
        self._stop_node('n3', seqno=90, safe=0)
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2, cluster_weight=2)
        polls2 = {'n': 0}
        read_calls = []
        orig_read = remote_service.read_service

        def external_edit_on_second_poll(ws, route, *args, **kwargs):
            if self.write_cmds and route.get('host') == 'db3.example':
                polls2['n'] += 1
                if polls2['n'] == 2:
                    cur = self.store.remote_access_get('n3')
                    self.store.remote_access_save(
                        'n3',
                        {'ssh_connection_id': self.nodes['n3']['ssh']['id'], 'unit': 'mysql.service'},
                        expect_revision=cur['revision'],
                    )
            return orig_read_sql(ws, route, *args, **kwargs)

        self.write_cmds.clear()
        self.write_handler = start_joined
        p2 = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        with self._verify_window(30.0), \
                mock.patch.object(remote_cluster_actions, '_read_sql_state', side_effect=external_edit_on_second_poll), \
                mock.patch.object(remote_service, 'read_service', side_effect=lambda *a, **kw: (read_calls.append(1), orig_read(*a, **kw))[1]):
            r2 = remote_cluster_actions.run(self._run_payload(p2, typed='galera-3'), self.workspace)
        self.assertEqual(r2['steps'][0]['verification']['state'], 'failed')
        self.assertIsNone(r2['after_report'])
        self.assertEqual(read_calls, [])

    def test_n2_cross_process_bootstrap_topology_claim_blocks_peer_service_start_and_allows_ack(self):
        # Stop all 3 Galera nodes as in a full-cluster outage before bootstrap.
        self._stop_node('n1', seqno=100, safe=1)
        self._stop_node('n2', seqno=95, safe=0)
        self._stop_node('n3', seqno=90, safe=0)

        # Two separate WorkspaceStore instances sharing one SQLite database file (simulates two processes).
        db_path = self.store.path
        store1 = WorkspaceStore(db_path)
        store2 = WorkspaceStore(db_path)
        ws1 = types.SimpleNamespace(store=store1)
        ws2 = types.SimpleNamespace(store=store2)

        def peer_conn(pid):
            p = store2.get('profile', pid)
            return {
                'host': p['host'], 'port': p['port'], 'user': p['user'],
                'profile_id': pid, 'group_name': self.GROUP_NAME,
            }

        # Service Start on a saved Galera node refuses and points to Start / Rejoin (R2), before any
        # claim exists; the pending-claim checks below still run first once a claim exists.
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_member:
            remote_actions.plan(
                {'connection': peer_conn('n2'), 'profile_id': 'n2', 'action': 'service_start', 'options': {}},
                ws2,
            )
        self.assertEqual(ctx_member.exception.code, 'galera_use_rejoin')
        planned_n2 = {'review_token': 'stale-token-from-an-earlier-review', 'progress_id': 'p' * 32}

        # Process 1 inserts a cross-process pending galera_bootstrap topology claim on n1 covering n1, n2, n3.
        member_specs = [
            ('n1', self.nodes['n1']['ssh']['id'], 'mariadb.service', GCOMM_1),
            ('n2', self.nodes['n2']['ssh']['id'], 'mariadb.service', GCOMM_2),
            ('n3', self.nodes['n3']['ssh']['id'], 'mariadb.service', GCOMM_3),
        ]
        n1_prof = store1.get('profile', 'n1')
        n1_route = {
            'host': n1_prof['host'], 'port': n1_prof['port'], 'user': n1_prof['user'],
            'profile_id': 'n1', 'group_name': self.GROUP_NAME,
        }
        n1_safety = dbops.connection_safety(n1_prof, n1_route, store=store1)
        n1_policy = dbops.decide('risky', n1_safety['type'], n1_safety['read_only'], self.nodes['n1']['name'])
        boot_audit = dbops.AuditTrail(
            store1, remote_cluster_actions.OPERATION, 'ui',
            connection=n1_route, safety=n1_safety, policy=n1_policy,
        )
        remote_cluster_actions._claim_cluster_attempt(
            boot_audit, 'n1', self.nodes['n1']['ssh']['id'], 'mariadb.service', ws1,
            'sudo -n -- galera_new_cluster',
            {
                'action': 'galera_bootstrap', 'profile_id': 'n1', 'unit': 'mariadb.service',
                'ssh_id': self.nodes['n1']['ssh']['id'], 'spawned_at': None,
                'cluster_kind': 'galera', 'member_uuid': GCOMM_1,
            },
            {'proof': {'mode': 'last_proved'}},
            gcomm_uuid=GCOMM_1, group_name=self.GROUP_NAME, member_specs=member_specs, topology_claim=True,
        )
        remote_actions._record_spawn(boot_audit, remote_cluster_actions.OPERATION)

        # Ensure _RUNS is empty so every refusal is enforced strictly via the shared SQLite DB.
        with cluster_recovery._RUN_LOCK:
            cluster_recovery._RUNS.clear()

        # 1. Process 2 plan on peer n2 refuses pending_audit.
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_plan:
            remote_actions.plan(
                {'connection': peer_conn('n2'), 'profile_id': 'n2', 'action': 'service_start', 'options': {}},
                ws2,
            )
        self.assertEqual(ctx_plan.exception.code, 'pending_audit')

        # 2. Process 2 run on peer n2 with pre-existing valid review token refuses pending_audit, zero writes.
        self.write_cmds.clear()
        res_run = remote_actions.run({
            'connection': peer_conn('n2'),
            'profile_id': 'n2',
            'action': 'service_start',
            'options': {},
            'review_token': planned_n2['review_token'],
            'typed': self.nodes['n2']['name'],
            'progress_id': planned_n2['progress_id'],
        }, ws2)
        self.assertEqual(res_run['status'], 'refused')
        self.assertEqual(res_run['outcome'], 'pending_audit')
        self.assertEqual(self.write_cmds, [])

        # 3. Direct BEGIN IMMEDIATE _claim_attempt on store2 for n2 (and by ssh_unit / gcomm_uuid alone) refuses.
        # 3a. Matched by member_profile_ids only.
        rows_pid = list(remote_actions._pending_rows('n2', None, None, ws2))
        self.assertEqual([r['id'] for r in rows_pid], [boot_audit.id])
        # 3b. Matched by member_ssh_units only (different profile_id, no gcomm_uuid).
        rows_su = list(remote_actions._pending_rows(
            'other-profile-id', self.nodes['n2']['ssh']['id'], 'mariadb.service', ws2))
        self.assertEqual([r['id'] for r in rows_su], [boot_audit.id])
        # 3c. Matched by member_gcomm_uuids only (different profile_id and different ssh/unit).
        rows_gc = list(remote_actions._pending_rows(
            'other-profile-id', 'other-ssh-id', 'other.service', ws2, gcomm_uuid=GCOMM_2))
        self.assertEqual([r['id'] for r in rows_gc], [boot_audit.id])

        n2_prof = store2.get('profile', 'n2')
        n2_safety = dbops.connection_safety(n2_prof, peer_conn('n2'), store=store2)
        n2_policy = dbops.decide('risky', n2_safety['type'], n2_safety['read_only'], self.nodes['n2']['name'])
        peer_audit = dbops.AuditTrail(
            store2, remote_actions.OPERATION, 'ui',
            connection=peer_conn('n2'), safety=n2_safety, policy=n2_policy,
        )
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_claim:
            remote_actions._claim_attempt(
                peer_audit, 'n2', self.nodes['n2']['ssh']['id'], 'mariadb.service', ws2,
                'sudo -n -- systemctl start mariadb.service',
                {'action': 'service_start', 'profile_id': 'n2', 'unit': 'mariadb.service'},
                {}, gcomm_uuid=GCOMM_2,
            )
        self.assertEqual(ctx_claim.exception.code, 'pending_audit')

        # 4. acknowledge() on peer n2 via ws2 sees the pending topology claim:
        #    busy if topology lock is active in-process, too_soon while fresh (NOT no_pending),
        #    then succeeds once aged past timeout.
        topo_key = remote_cluster_actions._topology_run_key(ws2, self.GROUP_NAME)
        with cluster_recovery._RUN_LOCK:
            cluster_recovery._RUNS[topo_key] = {'kind': remote_cluster_actions.OPERATION}
        try:
            with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_busy:
                remote_actions.acknowledge({'connection': peer_conn('n2'), 'profile_id': 'n2'}, ws2)
            self.assertEqual(ctx_busy.exception.code, 'busy')
        finally:
            with cluster_recovery._RUN_LOCK:
                cluster_recovery._RUNS.pop(topo_key, None)

        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_early:
            remote_actions.acknowledge({'connection': peer_conn('n2'), 'profile_id': 'n2'}, ws2)
        self.assertEqual(ctx_early.exception.code, 'too_soon')

        # Also verify acknowledge matches via member_ssh_units when link.unit is None
        # (falling back to last_proved.unit) and profile_id/gcomm do not match top-level fields.
        alt_prof = store2.save('profile', {
            'name': 'peer-alias', 'host': 'db2.example', 'port': 3306, 'user': 'ops', 'type': 'production',
        }, 'n2-alias', password=self.nodes['n2']['db_pw'], remember=True)
        alt_link = store2.remote_access_save('n2-alias', {'ssh_connection_id': self.nodes['n2']['ssh']['id'], 'unit': None})
        store2.remote_access_record_proof('n2-alias', {
            'proved_at': '2026-12-08T10:00:00+00:00',
            'ssh_connection_id': self.nodes['n2']['ssh']['id'],
            'unit': 'mariadb.service',
            'host_key_fingerprint': self.nodes['n2']['fp'],
            'hostname': self.nodes['n2']['short_host'],
        }, expect_revision=alt_link['revision'])
        alt_conn = {
            'host': alt_prof['host'], 'port': alt_prof['port'], 'user': alt_prof['user'],
            'profile_id': 'n2-alias',
        }
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_alias_early:
            remote_actions.acknowledge({'connection': alt_conn, 'profile_id': 'n2-alias'}, ws2)
        self.assertEqual(ctx_alias_early.exception.code, 'too_soon')

        # Age attempted_at and spawned_at past SSH + verification + after-report + PENDING_MARGIN.
        old_iso = (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(seconds=3000)
        ).isoformat()
        conn = store1._transaction()
        try:
            row = conn.execute('SELECT target FROM audit WHERE id = ?', (boot_audit.id,)).fetchone()
            import json
            target_obj = json.loads(row[0])
            target_obj['spawned_at'] = old_iso
            conn.execute(
                'UPDATE audit SET attempted_at = ?, target = ? WHERE id = ?',
                (old_iso, json.dumps(target_obj), boot_audit.id),
            )
            conn.execute('COMMIT')
        finally:
            conn.close()

        ack_res = remote_actions.acknowledge({'connection': peer_conn('n2'), 'profile_id': 'n2'}, ws2)
        self.assertTrue(ack_res['acknowledged'])
        self.assertEqual(ack_res['audit_id'], boot_audit.id)

        # Once acknowledged, the claim no longer blocks peer n2: Service Start now reaches the
        # Galera membership check (R2) instead of pending_audit.
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_after:
            remote_actions.plan(
                {'connection': peer_conn('n2'), 'profile_id': 'n2', 'action': 'service_start', 'options': {}},
                ws2,
            )
        self.assertEqual(ctx_after.exception.code, 'galera_use_rejoin')
        self.assertEqual(list(remote_actions._pending_rows('n2', None, None, ws2)), [])

    def test_n4_galera_failed_state_comment_allowlisted_never_echoes_raw_text(self):
        # 1. Known Galera provider failure comments are allowed cleanly.
        for known_comment in (
            'Joining: State Transfer failed',
            'Joining: State Transfer request failed',
        ):
            self._stop_node('n3', seqno=90, safe=0)
            self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
            self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2, cluster_weight=2)

            def fail_known(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None, cmt=known_comment):
                if on_spawn:
                    on_spawn()
                self.host_show[host] = _cl_show_block(
                    unit='mariadb.service', active='activating', sub='start', pid=710, started='@1700000300')
                self.host_sql[host] = _galera_sql_state(
                    host, 710, GCOMM_3, cluster_size=3, cluster_weight=3,
                    local_state=0, comment=cmt, ready='OFF', now='1700000305', uptime='5',
                )
                self.host_sql[host]['ping_error'] = ConnectorError('ERROR 1047 (08S01): WSREP has not yet prepared node')
                return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

            self.write_handler = fail_known
            p = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
            r = remote_cluster_actions.run(self._run_payload(p, typed='galera-3'), self.workspace)
            ver = r['steps'][0]['verification']
            self.assertEqual(ver['state'], 'failed')
            self.assertIn(known_comment, ver['detail'])
            self.assertIsNone(r['after_report'])

        # 2. Untrusted/malicious server comment with 'failed', HTML, ANSI, secrets, and long payload
        #    must NEVER be echoed into verification['detail'] or result['message'].
        self._stop_node('n3', seqno=90, safe=0)
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2, cluster_weight=2)
        evil_comment = (
            'SST failed: <script>alert(1)</script>\x1b[31m '
            + self.nodes['n3']['ssh_pw'] + ' ' + self.nodes['n3']['db_pw'] + ' '
            + 'UNTRUSTED_SERVER_PAYLOAD_' + ('Z' * 1000)
        )

        def fail_evil(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.host_show[host] = _cl_show_block(
                unit='mariadb.service', active='activating', sub='start', pid=711, started='@1700000310')
            self.host_sql[host] = _galera_sql_state(
                host, 711, GCOMM_3, cluster_size=3, cluster_weight=3,
                local_state=0, comment=evil_comment, ready='OFF', now='1700000315', uptime='5',
            )
            self.host_sql[host]['ping_error'] = ConnectorError('ERROR 1047 (08S01): WSREP has not yet prepared node')
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = fail_evil
        read_calls = []
        orig_read = remote_service.read_service
        p_evil = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        with mock.patch.object(remote_service, 'read_service', side_effect=lambda *a, **kw: (read_calls.append(1), orig_read(*a, **kw))[1]):
            r_evil = remote_cluster_actions.run(self._run_payload(p_evil, typed='galera-3'), self.workspace)
        ver_evil = r_evil['steps'][0]['verification']
        self.assertEqual(ver_evil['state'], 'failed')
        self.assertIsNone(r_evil['after_report'])
        self.assertEqual(read_calls, [])
        for text in (ver_evil['detail'], r_evil['message']):
            self.assertNotIn('<script>', text)
            self.assertNotIn('\x1b', text)
            self.assertNotIn('UNTRUSTED_SERVER_PAYLOAD', text)
            self.assertNotIn(self.nodes['n3']['ssh_pw'], text)
            self.assertNotIn(self.nodes['n3']['db_pw'], text)
            self.assertLessEqual(len(text), 200)


if __name__ == '__main__':
    unittest.main()
