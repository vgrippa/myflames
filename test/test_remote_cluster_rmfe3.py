"""Node operations fix round RMF-E3 (Phase 3 and recovery run registry).

- SEC N2: Galera bootstrap needs host proof for every member: a saved same-machine
  proof that matches the host key and live /etc/hostname, or a gvwstate.dat my_uuid
  equal to the member's saved communication UUID. Otherwise proof_missing names it.
- SEC N4: Galera refusal texts and the rolling restart audit carry only allowlisted
  state names and normalized UUIDs, never raw server text.
- OPUS N4: a direct Phase 3 plan call keeps its request_secrets scope.
- OPUS N8: Galera rejoin peers are the stopped node's own cluster (grastate.dat UUID),
  so another Galera cluster in the topology is skipped, not a split brain.
- SEC hardening (c): quit and recovery cancel handle run entries that remote actions share;
  a started command keeps its claim after a quit (RM-SEC2 C2).
"""
import threading
import time
import unittest
from unittest import mock

from myflames import cluster_recovery, remote_actions, remote_cluster_actions, request_secrets, ssh_connections

import test_remote_cluster_actions as CA
import test_remote_cluster_bootstrap as B


HOSTILE = 'Synced\x1b]52;c;AAAA\x07 <b>UNTRUSTED_SERVER_TEXT</b> ' + 'A' * 5000


def _assert_clean_text(case, text):
    for needle in ('\x1b', '\x07', 'UNTRUSTED_SERVER_TEXT'):
        case.assertFalse(needle in text, 'server text reached the message: %r' % text[:160])
    case.assertLess(len(text), 400)


class BootstrapPeerHostProofTests(B.BootstrapRejoinHarness):
    """SEC N2: every bootstrap member needs host proof, not only the target."""

    def _plan_bootstrap(self):
        return remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}), self.workspace)

    def _clear_proof(self, pid):
        cur = self.store.remote_access_get(pid)
        self.store.remote_access_delete(pid, expect_revision=cur['revision'])
        self.store.remote_access_save(pid, {'ssh_connection_id': self.nodes[pid]['ssh']['id'],
                                            'unit': 'mariadb.service'})
        self.assertIsNone(self.store.remote_access_effective(pid)['last_proved'])

    def test_n2_alias_link_to_another_member_machine_refuses_proof_missing_with_zero_writes(self):
        # Probe p2b: n3 runs on db3 (SQL unreachable); its never-proved link reaches n2's machine.
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=290, safe=0)
        self.host_sql['db3.example'] = {'down': True}
        alias = ssh_connections.save(self.store, {
            'connection': {'name': 'db2 by address', 'host': '10.0.0.2', 'port': 22, 'user': 'ops',
                           'auth': 'password'},
            'secret': self.nodes['n2']['ssh_pw'],
        })['connection']
        line, _fp = B._fake_ssh_pubkey_line('10.0.0.2', seed=b'seed-n2')
        kh = self.nodes['n2']['kh_path']
        kh.write_text(kh.read_text(encoding='utf-8') + line, encoding='utf-8')
        self.host_to_pid['10.0.0.2'] = 'n2'
        for table in (self.host_show, self.host_boot_show, self.host_boot_enabled, self.host_sudo_ok, self.host_sftp):
            table['10.0.0.2'] = table['db2.example']
        cur = self.store.remote_access_get('n3')
        self.store.remote_access_save('n3', {'ssh_connection_id': alias['id'], 'unit': 'mariadb.service'},
                                      expect_revision=cur['revision'])
        saved = dict(self.nodes['n3']['ssh'])
        self.nodes['n3']['ssh'] = dict(saved, id=alias['id'])
        try:
            self._save_galera_node('n3')
        finally:
            self.nodes['n3']['ssh'] = saved

        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_bootstrap()
        self.assertEqual(ctx.exception.code, 'proof_missing')
        self.assertIn('galera-3', str(ctx.exception))
        self.assertEqual(self.write_cmds, [])

    def test_n2_peer_link_moved_to_another_host_and_saved_again_refuses_proof_missing(self):
        # Probe p2: n2 runs on db2 (SQL unreachable); its SSH connection is edited to dbx and saved again.
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n3', seqno=295, safe=0)
        self.host_sql['db2.example'] = {'down': True}
        ssh2 = self.nodes['n2']['ssh']
        line, _fp = B._fake_ssh_pubkey_line('dbx.example', seed=b'seed-dbx')
        kh = self.nodes['n2']['kh_path']
        kh.write_text(kh.read_text(encoding='utf-8') + line, encoding='utf-8')
        ssh_connections.save(self.store, {
            'connection': {'id': ssh2['id'], 'name': ssh2['name'], 'host': 'dbx.example', 'port': 22,
                           'user': 'ops', 'auth': 'password'},
            'secret': self.nodes['n2']['ssh_pw'],
        })
        self.host_to_pid['dbx.example'] = 'n2'
        self.nodes['n2']['ssh'] = ssh_connections.get(self.store, ssh2['id'])
        self.host_show['dbx.example'] = B._show_block(unit='mariadb.service', active='inactive', sub='dead',
                                                      pid=0, started='')
        self.host_boot_show['dbx.example'] = self.host_boot_show['db2.example']
        self.host_boot_enabled['dbx.example'] = dict(self.host_boot_enabled['db2.example'])
        self.host_sudo_ok['dbx.example'] = set()
        self.host_sftp['dbx.example'] = {
            '/etc/hostname': b'dbx\n',
            '/var/lib/mysql/grastate.dat': B._grastate_bytes(B.STATE_UUID, 250, safe=0),
        }
        link = self.store.remote_access_get('n2')
        self.store.remote_access_save('n2', {'ssh_connection_id': ssh2['id'], 'unit': 'mariadb.service'},
                                      expect_revision=link['revision'])
        orig_save = self.store.galera_node_save
        with mock.patch.object(self.store, 'galera_node_save',
                               side_effect=lambda pid, value, **kw: orig_save(pid, value, clear_stale=True)):
            self._save_galera_node('n2')

        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_bootstrap()
        self.assertEqual(ctx.exception.code, 'proof_missing')
        self.assertIn('galera-2', str(ctx.exception))
        self.assertEqual(self.write_cmds, [])

    def test_n2_proofless_peer_with_matching_gvwstate_is_proved_by_its_communication_uuid(self):
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=290, safe=0, gvwstate=B._gvwstate_bytes(B.GCOMM_2))
        self._stop_node('n3', seqno=295, safe=0)
        self._clear_proof('n2')
        planned = self._plan_bootstrap()
        by_pid = {n['profile_id']: n for n in planned['cluster_impact']['nodes']}
        self.assertEqual(by_pid['n1']['host_proof'], 'last_proved')
        self.assertEqual(by_pid['n2']['host_proof'], 'gvwstate')
        self.assertEqual(by_pid['n3']['host_proof'], 'last_proved')

        # A gvwstate.dat naming another node never proves the host.
        self.host_sftp['db2.example']['/var/lib/mysql/gvwstate.dat'] = B._gvwstate_bytes(B.GCOMM_3)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_bootstrap()
        self.assertEqual(ctx.exception.code, 'galera_uuid_mismatch')

        # Without a saved communication UUID the gvwstate.dat cannot prove the host.
        self.host_sftp['db2.example']['/var/lib/mysql/gvwstate.dat'] = B._gvwstate_bytes(B.GCOMM_2)
        self.nodes['n2'].pop('gcomm')
        self._save_galera_node('n2')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_bootstrap()
        self.assertEqual(ctx.exception.code, 'proof_missing')
        self.assertIn('galera-2', str(ctx.exception))
        self.assertEqual(self.write_cmds, [])

    def test_n2_peer_proof_lost_between_plan_and_run_refuses_with_zero_writes(self):
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=290, safe=0)
        self._stop_node('n3', seqno=295, safe=0)
        planned = self._plan_bootstrap()
        self._clear_proof('n3')
        result = remote_cluster_actions.run(
            self._run_payload(planned, typed='galera-1', options={'ack': True}), self.workspace)
        self.assertEqual(result['status'], 'refused')
        self.assertIn(result['outcome'], ('proof_missing', 'review'))
        self.assertEqual(self.write_cmds, [])

    def test_n4_bootstrap_running_peer_refusal_has_no_raw_cluster_status(self):
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n3', seqno=295, safe=0)
        state = B._galera_sql_state('db2.example', 102, B.GCOMM_2)
        state['galera_status'] = [row for row in state['galera_status'] if row[0] != 'wsrep_cluster_status']
        state['galera_status'].append(['wsrep_cluster_status', HOSTILE])
        self.host_sql['db2.example'] = state
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_bootstrap()
        self.assertEqual(ctx.exception.code, 'galera_node_running')
        body = ctx.exception.to_error_dict()
        _assert_clean_text(self, body['error'])
        self.assertIn('wsrep_cluster_status=unrecognized', body['error'])


class RollingRestartServerTextTests(CA.ClusterActionsHarness):
    """SEC N4: rolling restart refusals and audit use allowlisted names and normalized UUIDs."""

    def _set_status(self, host, **values):
        state = self.host_sql[host]
        rows = [row for row in state['galera_status'] if row[0] not in values]
        rows.extend([name, value] for name, value in values.items())
        state['galera_status'] = rows

    def _plan_rolling(self):
        return remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)

    def test_n4_rolling_non_primary_and_not_synced_refusals_never_echo_server_text(self):
        self._set_status('db2.example', wsrep_cluster_status=HOSTILE)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_rolling()
        self.assertEqual(ctx.exception.code, 'galera_non_primary')
        _assert_clean_text(self, ctx.exception.to_error_dict()['error'])
        self.assertIn('wsrep_cluster_status=unrecognized', str(ctx.exception))

        self.host_sql['db2.example'] = CA._galera_sql_state('db2.example', 102, CA.GCOMM_2)
        self._set_status('db2.example', wsrep_local_state='2', wsrep_local_state_comment=HOSTILE,
                         wsrep_ready=HOSTILE)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_rolling()
        self.assertEqual(ctx.exception.code, 'galera_not_synced')
        text = ctx.exception.to_error_dict()['error']
        _assert_clean_text(self, text)
        self.assertIn('state=2', text)
        self.assertIn('ready=unknown', text)

        # An allowlisted comment is shown as the provider spells it.
        self._set_status('db2.example', wsrep_local_state_comment='donor/desynced', wsrep_ready='ON')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_rolling()
        self.assertIn('state=Donor/Desynced', str(ctx.exception))

    def test_n4_rolling_impact_and_audit_store_normalized_uuids(self):
        for pid, gcomm in (('n1', CA.GCOMM_1), ('n2', CA.GCOMM_2), ('n3', CA.GCOMM_3)):
            host = self.nodes[pid]['host']
            self._set_status(host, wsrep_cluster_state_uuid=CA.STATE_UUID.upper(), wsrep_gcomm_uuid=gcomm.upper())
        planned = self._plan_rolling()
        impact = planned['cluster_impact']
        self.assertEqual(impact['cluster_state_uuid'], CA.STATE_UUID)
        for node in impact['nodes']:
            self.assertEqual(node['member_uuid'], node['member_uuid'].lower())

    def test_n4_rolling_member_with_invalid_state_uuid_refuses_without_echo(self):
        self._set_status('db2.example', wsrep_cluster_state_uuid=HOSTILE)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_rolling()
        self.assertEqual(ctx.exception.code, 'galera_state_unreadable')
        _assert_clean_text(self, ctx.exception.to_error_dict()['error'])
        self.assertEqual(self.write_cmds, [])


class PlanSecretsScopeTests(CA.ClusterActionsHarness):
    """OPUS N4: a direct Phase 3 plan call captures peer passwords for redaction."""

    def test_direct_plan_call_captures_peer_passwords(self):
        self.assertIsNone(request_secrets.current())
        seen = []
        original = remote_cluster_actions._check_no_cluster_pending

        def spy(workspace, action, pre):
            seen.append(request_secrets.values())
            return original(workspace, action, pre)

        with mock.patch.object(remote_cluster_actions, '_check_no_cluster_pending', side_effect=spy):
            remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
        self.assertEqual(len(seen), 1)
        for pid in ('n2', 'n3'):
            self.assertIn(self.nodes[pid]['db_pw'], seen[0])
        self.assertIsNone(request_secrets.current())


class RejoinOwnClusterPeerTests(CA.ClusterActionsHarness):
    """OPUS N8: rejoin peers are tied to the stopped node's grastate.dat cluster UUID."""

    def _add_other_cluster_member(self):
        self.store.save('profile', {
            'name': 'dr-galera', 'host': 'dr1.example', 'port': 3306, 'user': 'ops', 'type': 'production',
        }, 'dr1', password='dr-password', remember=True)
        self.store.save_connection_group(self.GROUP_NAME, ['n1', 'n2', 'n3', 'dr1'], previous_name=self.GROUP_NAME)
        for pid in ('n1', 'n2', 'n3'):
            self.nodes[pid]['profile'] = self.store.get('profile', pid)
        self.host_sql['dr1.example'] = CA._galera_sql_state(
            'dr1.example', 301, 'bbbbbbb1-1111-1111-0001-111111111111', state_uuid=CA.OTHER_STATE_UUID,
            cluster_size=3, cluster_weight=3)

    def _rejoin_ready(self):
        self.host_sql['db1.example'] = CA._galera_sql_state('db1.example', 101, CA.GCOMM_1, cluster_size=2,
                                                            cluster_weight=2)
        self.host_sql['db2.example'] = CA._galera_sql_state('db2.example', 102, CA.GCOMM_2, cluster_size=2,
                                                            cluster_weight=2)
        self._stop_node('n3', seqno=90, safe=0)

    def _plan_rejoin(self):
        return remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)

    def test_n8_another_galera_cluster_in_the_topology_is_skipped(self):
        self._add_other_cluster_member()
        self._rejoin_ready()
        planned = self._plan_rejoin()
        impact = planned['cluster_impact']
        self.assertEqual(impact['cluster_state_uuid'], CA.STATE_UUID)
        self.assertEqual(impact['primary_synced_peers'], 2)
        self.assertEqual(impact['expected_cluster_size'], 3)
        self.assertEqual(impact['skipped_members'], [['dr1', 'other_galera_cluster']])

        # Only the other cluster runs: this node's cluster has no Primary peer here.
        self.host_sql['db1.example'] = {'down': True}
        self.host_sql['db2.example'] = {'down': True}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_rejoin()
        self.assertEqual(ctx.exception.code, 'galera_uuid_mismatch')
        self.assertIn(CA.STATE_UUID, str(ctx.exception))
        self.assertEqual(self.write_cmds, [])

    def test_n8_two_primary_components_of_the_same_cluster_refuse_split_brain(self):
        self._rejoin_ready()
        self.host_sql['db1.example'] = CA._galera_sql_state('db1.example', 101, CA.GCOMM_1, cluster_size=1,
                                                            cluster_weight=1)
        self.host_sql['db2.example'] = CA._galera_sql_state('db2.example', 102, CA.GCOMM_2, cluster_size=1,
                                                            cluster_weight=1)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_rejoin()
        self.assertEqual(ctx.exception.code, 'galera_split_brain')

    def test_n8_nil_grastate_with_two_clusters_cannot_choose_and_refuses(self):
        self._add_other_cluster_member()
        self._rejoin_ready()
        self._stop_node('n3', seqno=-1, safe=0, state_uuid=B.NIL_UUID, gvwstate=B._gvwstate_bytes(CA.GCOMM_3))
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            self._plan_rejoin()
        self.assertEqual(ctx.exception.code, 'galera_split_brain')


class SharedRunRegistryTests(B.BootstrapRejoinHarness):
    """SEC hardening (c): recovery quit and cancel read run entries shared with remote actions."""

    def _remote_entry(self, kind=remote_actions.OPERATION):
        return {'owner': 'x', 'profile_id': 'n1', 'progress_id': 'p' * 32, 'event': threading.Event(), 'kind': kind}

    def test_shutdown_without_workspace_handles_remote_entries(self):
        entry = self._remote_entry()
        key = remote_actions._run_key(self.workspace, 'n1')
        with cluster_recovery._RUN_LOCK:
            cluster_recovery._RUNS[key] = entry
        cluster_recovery.shutdown(None, join_wait=0)
        self.assertTrue(entry['event'].is_set())

    def test_shutdown_of_this_workspace_cancels_its_remote_actions_only(self):
        mine = self._remote_entry(kind=remote_actions.CLUSTER_OPERATION)
        other = self._remote_entry()
        with cluster_recovery._RUN_LOCK:
            cluster_recovery._RUNS[remote_actions._run_key(self.workspace, 'n1')] = mine
            cluster_recovery._RUNS[('/elsewhere/workspace.sqlite3', 'remote_service', 'n1')] = other
        cluster_recovery.shutdown(self.workspace, join_wait=0)
        self.assertTrue(mine['event'].is_set())
        self.assertFalse(other['event'].is_set())

    def test_recovery_cancel_on_a_key_held_by_a_remote_action_is_a_clear_refusal(self):
        node = {'node': 'n1', 'last_proved_gcomm_uuid': B.GCOMM_1}
        entry = self._remote_entry()
        with cluster_recovery._RUN_LOCK:
            cluster_recovery._RUNS[cluster_recovery._run_key(self.workspace, node)] = entry
        with mock.patch.object(cluster_recovery, '_session', return_value={'id': 's1'}), \
                mock.patch.object(cluster_recovery, '_node', return_value=node):
            with self.assertRaises(ValueError) as ctx:
                cluster_recovery._cancel({'session': 's1', 'node': 'n1'}, self.workspace)
        self.assertIn('Remote management', str(ctx.exception))
        self.assertFalse(entry['event'].is_set())

    def test_quit_during_a_running_rejoin_cancels_it_and_keeps_its_claim(self):
        self.host_sql['db1.example'] = B._galera_sql_state('db1.example', 101, B.GCOMM_1, cluster_size=2,
                                                           cluster_weight=2)
        self.host_sql['db2.example'] = B._galera_sql_state('db2.example', 102, B.GCOMM_2, cluster_size=2,
                                                           cluster_weight=2)
        self._stop_node('n3', seqno=90, safe=0)
        planned = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        spawned = threading.Event()

        def hang_until_cancelled(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn is not None:
                on_spawn()
            spawned.set()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not cancel.is_set():
                time.sleep(0.01)
            return {'exit_code': None, 'output': '', 'truncated': False, 'outcome': 'unknown',
                    'reason': 'The SSH command was stopped; it may have run.'}

        self.write_handler = hang_until_cancelled
        results = []
        worker = threading.Thread(target=lambda: results.append(remote_cluster_actions.run(
            self._run_payload(planned, typed='galera-3'), self.workspace)))
        worker.start()
        self.addCleanup(worker.join, 15)
        self.assertTrue(spawned.wait(30), 'the run never spawned its command')
        cluster_recovery.shutdown(self.workspace, join_wait=5)
        # An Event or join returns as soon as the other side is done; the
        # long limits only keep a loaded CI runner from failing the wait itself.
        worker.join(60)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0]['status'], 'unknown')
        self.assertEqual(results[0]['message'], remote_actions.QUIT_PENDING_MESSAGE)
        # RM-SEC2 C2: the quit cancels the watching, not the started command, so its
        # claim stays pending (with its spawn time) and blocks the node and its cluster.
        pending = self.store.audit_records(status='pending')
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]['id'], results[0]['audit_id'])
        self.assertTrue(pending[0]['target'].get('spawned_at'))
        cluster_recovery._registry(self.workspace).closed = False
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'pending_audit')


if __name__ == '__main__':
    unittest.main()
