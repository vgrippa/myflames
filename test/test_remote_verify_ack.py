"""Node operations fix round RMF-E2: outcomes, verification, acknowledge and redaction.

Items (RM-gate.md SEC ids, RMOPUS2-answer.md OPUS ids):
- OPUS N3: a failed Phase 2 verification returns status and outcome failed.
- OPUS N6: a unit that ends failed after systemctl restart or start exited 0
  ends verification as failed for every cluster kind.
- SEC N6: the acknowledge wait counts every bounded call of the last poll.
- OPUS N5: acknowledge resolves a cluster-scoped claim from the member it
  blocks, and the pending_audit refusal names the blocking member and audit.
- Group Replication exact rejoin: verification compares the fixed part of
  VIEW_ID with the reviewed snapshot, bound in the review token.
- SEC hardening (b): a database password with ESC or BEL is hidden in host
  output that galera_host already escaped.

Engine ground truth for VIEW_ID:
- ../mysql-server/plugin/group_replication/libmysqlgcs/src/bindings/xcom/gcs_xcom_view_identifier.cc:33-41
  (the representation is "<fixed_part>:<monotonic_part>")
- ../mysql-server/plugin/group_replication/libmysqlgcs/src/bindings/xcom/gcs_xcom_state_exchange.cc:481-512,1068-1096
  (a member with an installed view keeps its fixed part; a member that boots a group
  picks a new time-based fixed part; joiners adopt the existing members' view)
- ../mysql-server/storage/perfschema/table_replication_group_member_stats.cc:160-161
  and ../mysql-server/plugin/group_replication/src/ps_information.cc:211-219
  (performance_schema.replication_group_member_stats.VIEW_ID and MEMBER_ID)
"""
import datetime
import os
import sys
import unittest
from unittest import mock

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
if _TEST_DIR not in sys.path:
    sys.path.insert(0, _TEST_DIR)

from myflames import (
    cluster_recovery,
    connector,
    dbops,
    galera_host,
    remote_actions,
    remote_cluster_actions,
    remote_service,
    sftp,
)
from myflames.workspace_store import WorkspaceStore

import test_remote_cluster_actions as cl_base
import test_remote_gr_verify as grv
import test_remote_proof_binding as pb_base


U1, U2, U3 = grv.U1, grv.U2, grv.U3
GR_GROUP = grv.GR_GROUP
VIEW_A = '17000000001234567:7'
VIEW_A_LATER = '17000000001234567:9'
VIEW_B = '17000009999876543:1'


def _members(*rows):
    return [list(r) for r in rows]


MEMBERS_3 = _members(
    [U1, 'db1', 3306, 'ONLINE', 'SECONDARY'],
    [U2, 'db2', 3306, 'ONLINE', 'PRIMARY'],
    [U3, 'db3', 3306, 'ONLINE', 'SECONDARY'],
)

_grv_query_rows = grv._extended_pb_query_rows


def _view_pb_query_rows(self, sql):
    owner = self.owner
    if sql == getattr(remote_actions, 'SQL_GR_VIEW_ID', None):
        if getattr(owner, 'sql_down', False):
            raise connector.ConnectorError("ERROR 2003 (HY000): Can't connect to MySQL server")
        view = getattr(owner, 'gr_view', None)
        if isinstance(view, Exception):
            raise view
        return [] if view is None else [[view]]
    return _grv_query_rows(self, sql)


class Phase2VerifyTests(unittest.TestCase):
    """Phase 2 (remote_actions) verification on the single-node harness."""

    _base = grv.Phase2GrAndGaleraVerifyTests
    _clear_runs = _base._clear_runs
    _conn_dict = _base._conn_dict
    _plan = _base._plan
    _run = _base._run
    _fake_ssh_options = _base._fake_ssh_options
    _fake_local_ssh_tool = _base._fake_local_ssh_tool
    _fake_host_run = _base._fake_host_run
    _restart_handler = _base._restart_handler

    def setUp(self):
        self._base.setUp(self)
        self.gr_view = None
        patch_qr = mock.patch.object(pb_base._FakeSqlConn, 'query_rows', _view_pb_query_rows)
        patch_qr.start()
        self.addCleanup(patch_qr.stop)

    def _active_gr(self, view=VIEW_A):
        self.show_text = pb_base._show_block(pid=104, started='@1700000000')
        self.sql_identity = [['/run/mysqld/mysqld.pid', 'db1.example', '1700000100', '8.4.7']]
        self.sql_uptime = [['Uptime', '100']]
        self.sql_main_pid = [['104']]
        self.sftp_files['/run/mysqld/mysqld.pid'] = b'104\n'
        self.gr = {'vars': [U1, 'ON', 'OFF', 'ON', 'ON', GR_GROUP, 'NULL'], 'members': _members(*MEMBERS_3)}
        self.gr_view = view

    def _restart_with_view(self, view_after, members_after=None):
        inner = self._restart_handler(members_after=members_after or MEMBERS_3)

        def handler(argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            res = inner(argv, record, secret, timeout_s, cancel=cancel, on_spawn=on_spawn)
            self.gr_view = view_after
            return res
        return handler

    # ---- OPUS N6: failed unit for every kind ---------------------------------

    def test_n6_standalone_restart_failed_unit_ends_failed(self):
        planned = self._plan('service_restart')
        self.assertIsNone(planned['cluster_impact'])
        self.write_handler = self._restart_handler(active='failed', sub='failed', pid=0, started='@1700000200')
        res = self._run(planned)
        verification = res['steps'][0]['verification']
        self.assertEqual(verification['state'], 'failed')
        self.assertIn('failed state', verification['detail'])

    def test_n6_group_replication_restart_failed_unit_ends_failed(self):
        self._active_gr()
        planned = self._plan('service_restart')
        self.assertEqual(planned['cluster_impact']['kind'], 'group_replication')
        self.write_handler = self._restart_handler(
            members_after=MEMBERS_3, active='failed', sub='failed', pid=0, started='@1700000200')
        res = self._run(planned)
        self.assertEqual(res['steps'][0]['verification']['state'], 'failed')

    # ---- OPUS N3: Phase 2 result outcome -------------------------------------

    def test_n3_failed_verification_returns_failed_status_and_outcome(self):
        planned = self._plan('service_restart')
        self.write_handler = self._restart_handler(active='failed', sub='failed', pid=0, started='@1700000200')
        res = self._run(planned)
        self.assertEqual(res['steps'][0]['verification']['state'], 'failed')
        self.assertEqual(res['status'], 'failed')
        self.assertEqual(res['outcome'], 'failed')
        # The command itself exited 0: the step outcome stays ok, the audit says failed.
        self.assertEqual(res['steps'][0]['outcome'], 'ok')
        self.assertEqual(res['steps'][0]['exit_code'], 0)
        audit = [a for a in self.store.audit_records() if a['operation'] == remote_actions.OPERATION][0]
        self.assertEqual(audit['outcome'], 'failed')

    def test_n3_verified_and_timeout_keep_done(self):
        planned = self._plan('service_restart')
        self.write_handler = self._restart_handler()
        res = self._run(planned)
        self.assertEqual((res['status'], res['outcome']), ('done', 'ok'))
        self.assertEqual(res['steps'][0]['verification']['state'], 'verified')

    # ---- Group Replication exact rejoin (VIEW_ID) ------------------------------

    def test_view_id_read_is_the_local_member_row(self):
        sql = remote_actions.SQL_GR_VIEW_ID
        self.assertIn('performance_schema.replication_group_member_stats', sql)
        self.assertIn('VIEW_ID', sql)
        self.assertIn('MEMBER_ID = @@server_uuid', sql)
        self.assertEqual(remote_actions._view_id_fixed_part('17000000001234567:7'), '17000000001234567')
        for bad in ('', None, 'abc:1', '123', ':5', '12:x', '12:3:4', ' 12:3'):
            self.assertIsNone(remote_actions._view_id_fixed_part(bad), bad)

    def test_view_id_new_fixed_part_after_restart_is_failed_not_rejoined(self):
        self._active_gr(view=VIEW_A)
        planned = self._plan('service_restart')
        self.assertEqual(planned['cluster_impact']['kind'], 'group_replication')
        # The member came back ONLINE with three members, but in a group view with
        # another fixed part: it booted a new group (the others joined it).
        self.write_handler = self._restart_with_view(VIEW_B)
        res = self._run(planned)
        verification = res['steps'][0]['verification']
        self.assertEqual(verification['state'], 'failed')
        self.assertIn('group view', verification['detail'])
        self.assertEqual(res['outcome'], 'failed')

    def test_view_id_same_fixed_part_after_restart_verifies(self):
        self._active_gr(view=VIEW_A)
        planned = self._plan('service_restart')
        self.write_handler = self._restart_with_view(VIEW_A_LATER)
        res = self._run(planned)
        self.assertEqual(res['steps'][0]['verification']['state'], 'verified')

    def test_view_id_unreadable_after_restart_is_never_verified(self):
        self._active_gr(view=VIEW_A)
        planned = self._plan('service_restart')
        self.write_handler = self._restart_with_view(
            connector.ConnectorError('ERROR 1142 (42000): SELECT command denied'))
        res = self._run(planned)
        self.assertEqual(res['steps'][0]['verification']['state'], 'timeout')

    def test_view_id_fixed_part_is_bound_in_the_review_token(self):
        self._active_gr(view=VIEW_A)
        planned = self._plan('service_restart')
        # Another group incarnation between review and run: nothing is sent.
        self.gr_view = VIEW_B
        self.write_handler = self._restart_with_view(VIEW_B)
        res = self._run(planned)
        self.assertEqual(res['status'], 'refused')
        self.assertEqual(res['outcome'], 'review')
        self.assertEqual(self.write_cmds, [])
        # Only the monotonic part moved: the review still holds.
        self.gr_view = VIEW_A
        planned = self._plan('service_restart')
        self.gr_view = VIEW_A_LATER
        self.write_handler = self._restart_with_view(VIEW_A_LATER)
        res = self._run(planned)
        self.assertEqual(res['status'], 'done')
        self.assertEqual(res['steps'][0]['verification']['state'], 'verified')

    def test_view_id_unreadable_at_review_warns_and_compares_member_ids(self):
        self._active_gr(view=connector.ConnectorError('ERROR 1142 (42000): SELECT command denied'))
        planned = self._plan('service_restart')
        self.assertTrue(any('VIEW_ID' in w and 'member IDs' in w for w in planned['warnings']), planned['warnings'])
        # Back ONLINE with three members, none of them a member of the reviewed group.
        strangers = _members(
            [U1, 'db1', 3306, 'ONLINE', 'PRIMARY'],
            [grv.U4, 'db4', 3306, 'ONLINE', 'SECONDARY'],
            [grv.U5, 'db5', 3306, 'ONLINE', 'SECONDARY'],
        )
        self.write_handler = self._restart_with_view(VIEW_B, members_after=strangers)
        res = self._run(planned)
        self.assertEqual(res['steps'][0]['verification']['state'], 'timeout')
        # With a reviewed peer back ONLINE beside it, the restart verifies.
        self._active_gr(view=connector.ConnectorError('ERROR 1142 (42000): SELECT command denied'))
        planned = self._plan('service_restart')
        self.write_handler = self._restart_with_view(VIEW_B, members_after=MEMBERS_3)
        res = self._run(planned)
        self.assertEqual(res['steps'][0]['verification']['state'], 'verified')


def _view_cl_query_rows_factory(original):
    def query_rows(self, sql):
        if sql == getattr(remote_actions, 'SQL_GR_VIEW_ID', None):
            host = self.options.get('host')
            state = self.owner.host_sql[host]
            if not callable(state) and state.get('down'):
                raise connector.ConnectorError("ERROR 2003 (HY000): Can't connect to MySQL server")
            view = self.owner.gr_views.get(host)
            if isinstance(view, Exception):
                raise view
            return [] if view is None else [[view]]
        return original(self, sql)
    return query_rows


class Phase3IcRestartVerifyTests(cl_base.ClusterActionsHarness):
    """ic_restart_member verification: failed unit (OPUS N6) and VIEW_ID (exact rejoin)."""

    def setUp(self):
        super().setUp()
        self.gr_views = {}
        patch_qr = mock.patch.object(cl_base._FakeSqlConn, 'query_rows',
                                     _view_cl_query_rows_factory(cl_base._FakeSqlConn.query_rows))
        patch_qr.start()
        self.addCleanup(patch_qr.stop)
        members = _members(
            [cl_base.GR_UUID_1, 'db1.example', 3306, 'ONLINE', 'PRIMARY'],
            [cl_base.GR_UUID_2, 'db2.example', 3306, 'ONLINE', 'SECONDARY'],
            [cl_base.GR_UUID_3, 'db3.example', 3306, 'ONLINE', 'SECONDARY'],
        )
        for host, pid, uuid in (('db1.example', 101, cl_base.GR_UUID_1),
                                ('db2.example', 102, cl_base.GR_UUID_2),
                                ('db3.example', 103, cl_base.GR_UUID_3)):
            self.host_sql[host] = cl_base._ic_sql_state(host, pid, uuid, members)
            self.gr_views[host] = VIEW_A

    def _plan_ic(self):
        return remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n2'), self.workspace)

    def _run_ic(self, planned):
        return remote_cluster_actions.run(self._run_payload(planned, typed='galera-2'), self.workspace)

    def _default_then(self, after):
        def handler(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            self.write_handler = None
            try:
                res = self._fake_host_run(argv, record, secret, timeout_s, cancel=cancel,
                                          host_key_alias=None, on_spawn=on_spawn, remote_action=True)
            finally:
                self.write_handler = handler
            # _fake_host_run appended the command already; keep one entry.
            self.write_cmds.pop()
            after(host)
            return res
        return handler

    def test_n6_ic_restart_member_failed_unit_ends_failed(self):
        planned = self._plan_ic()

        def fail_unit(host):
            self.host_show[host] = cl_base._show_block(unit='mariadb.service', active='failed', sub='failed',
                                                       pid=0, started='@1700000200')
        self.write_handler = self._default_then(fail_unit)
        res = self._run_ic(planned)
        self.assertEqual(res['steps'][0]['verification']['state'], 'failed')
        self.assertEqual(res['outcome'], 'failed')

    def test_view_id_new_fixed_part_fails_ic_restart_member(self):
        planned = self._plan_ic()
        self.write_handler = self._default_then(lambda host: self.gr_views.__setitem__(host, VIEW_B))
        res = self._run_ic(planned)
        verification = res['steps'][0]['verification']
        self.assertEqual(verification['state'], 'failed')
        self.assertIn('group view', verification['detail'])

    def test_view_id_same_fixed_part_verifies_ic_restart_member(self):
        planned = self._plan_ic()
        self.write_handler = self._default_then(lambda host: self.gr_views.__setitem__(host, VIEW_A_LATER))
        res = self._run_ic(planned)
        self.assertEqual(res['status'], 'done')
        self.assertEqual(res['steps'][0]['verification']['state'], 'verified')

    def test_view_id_bound_in_ic_restart_member_token(self):
        planned = self._plan_ic()
        self.gr_views['db2.example'] = VIEW_B
        self.write_cmds.clear()
        res = self._run_ic(planned)
        self.assertEqual(res['status'], 'refused')
        self.assertEqual(self.write_cmds, [])


class GaleraRejoinFailedUnitTests(cl_base.ClusterActionsHarness):
    """OPUS N6 for galera_rejoin: it starts with --no-block, so a unit that was already
    failed before the start can still read failed on the first poll."""

    def _rejoin_from_failed(self, started_after_poll):
        self._stop_node('n3', seqno=90, safe=0)
        self.host_show['db3.example'] = cl_base._show_block(unit='mariadb.service', active='failed', sub='failed',
                                                            pid=0, started='@1700000000')
        self.host_sql['db1.example'] = cl_base._galera_sql_state('db1.example', 101, cl_base.GCOMM_1,
                                                                 cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = cl_base._galera_sql_state('db2.example', 102, cl_base.GCOMM_2,
                                                                 cluster_size=2, cluster_weight=2)
        planned = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)

        spawned = []

        def queued_start(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            spawned.append(host)
            # systemctl start --no-block returned before the job ran: the unit still
            # reads failed from before, with the same start time.
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        original = remote_cluster_actions._read_sql_state
        polls = []

        def read_sql_state(workspace, route, *args, **kwargs):
            if spawned and route.get('host') == 'db3.example':
                polls.append(1)
                if len(polls) == 1:
                    # The first verification poll read systemd before this point.
                    started_after_poll('db3.example')
            return original(workspace, route, *args, **kwargs)

        self.write_handler = queued_start
        # Both cases reach their verdict on the second poll, so widen the Galera
        # verification window (the harness uses 0.25 s): on a loaded CI runner the
        # first poll alone took longer than 0.25 s and the run ended 'timeout'
        # after it. The second poll returns the verdict, so a wide window costs nothing.
        with mock.patch.object(remote_cluster_actions, 'VERIFY_GALERA_TIMEOUT_S', 30.0), \
                mock.patch.object(remote_actions, 'VERIFY_GALERA_TIMEOUT_S', 30.0), \
                mock.patch.object(remote_cluster_actions, '_read_sql_state', side_effect=read_sql_state):
            return remote_cluster_actions.run(self._run_payload(planned, typed='galera-3'), self.workspace)

    def test_n6_rejoin_stale_failed_unit_is_not_a_failure(self):
        def job_runs(host):
            self.host_show[host] = cl_base._show_block(unit='mariadb.service', pid=777, started='@1700000250')
            self.host_sql[host] = cl_base._galera_sql_state(host, 777, cl_base.GCOMM_3, cluster_size=3,
                                                            cluster_weight=3, now='1700000255', uptime='5')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = b'777\n'
        res = self._rejoin_from_failed(job_runs)
        self.assertEqual(res['steps'][0]['verification']['state'], 'verified')

    def test_n6_rejoin_new_failure_is_failed(self):
        def job_fails(host):
            self.host_show[host] = cl_base._show_block(unit='mariadb.service', active='failed', sub='failed',
                                                       pid=0, started='@1700000250')
        res = self._rejoin_from_failed(job_fails)
        self.assertEqual(res['steps'][0]['verification']['state'], 'failed')
        self.assertEqual(res['status'], 'failed')


class AcknowledgeTests(cl_base.ClusterActionsHarness):
    """SEC N6 (strict wait) and OPUS N5 (cluster scope from the blocked member)."""

    def _age_row(self, audit_id, age_seconds, spawned=True):
        old_ts = (datetime.datetime.now(datetime.timezone.utc)
                  - datetime.timedelta(seconds=age_seconds)).isoformat()
        conn = self.store._transaction()
        try:
            row = conn.execute('SELECT target FROM audit WHERE id = ?', (audit_id,)).fetchone()
            import json
            target = json.loads(row[0])
            if spawned:
                target['spawned_at'] = old_ts
            conn.execute('UPDATE audit SET attempted_at = ?, target = ? WHERE id = ?',
                         (old_ts, json.dumps(target), audit_id))
            conn.execute('COMMIT')
        finally:
            conn.close()

    def _pending(self, action, cluster_kind, profile_id='n1', **target):
        operation = (remote_cluster_actions.OPERATION
                     if action.startswith('galera_') or action.startswith('ic_') else remote_actions.OPERATION)
        audit = dbops.AuditTrail(self.store, operation, 'ui', connection=self._conn_dict(profile_id),
                                 safety={'type': 'production', 'read_only': False})
        body = {'action': action, 'profile_id': profile_id, 'unit': 'mariadb.service',
                'ssh_id': self.nodes[profile_id]['ssh']['id'], 'cluster_kind': cluster_kind,
                'spawned_at': None}
        body.update(target)
        return audit.attempt(['sudo -n -- systemctl restart mariadb.service'], target=body)

    # ---- SEC N6 ----------------------------------------------------------

    @staticmethod
    def _independent_poll_bound():
        """Every bounded call one verification poll can make, counted at its own timeout."""
        ssh_call = remote_actions.SSH_READ_TIMEOUT + galera_host._CLEANUP_SECONDS
        sql_call = remote_actions.SQL_TIMEOUT + connector.PROCESS_CLEANUP_TIMEOUT
        request = 2 * remote_actions.SSH_READ_TIMEOUT  # SFTP send wait plus reply wait
        sign_in = 2 * remote_actions.SSH_READ_TIMEOUT + request  # INIT, VERSION, limits@openssh.com
        small_read = 4 * request + sftp.READ_SMALL_DEADLINE + request  # LSTAT, OPEN, FSTAT, CLOSE, READ loop
        close = 2 + 3 * 2
        return (2 * ssh_call            # systemctl show, then without --timestamp
                + sql_call              # SELECT 1
                + 9 * sql_call          # _read_sql_state on one connection
                + sql_call              # Group Replication VIEW_ID
                + sign_in + 2 * small_read + close)

    def test_sec_n6_poll_bound_counts_every_bounded_call(self):
        self.assertGreaterEqual(remote_actions._verify_poll_bound_s(), self._independent_poll_bound())
        names = [name for name, _count, _seconds in remote_actions._verify_poll_calls()]
        for expected in ('systemctl', 'SELECT 1', '_read_sql_state', 'VIEW_ID', 'SFTP'):
            self.assertTrue(any(expected in name for name in names), expected)

    def test_sec_n6_acknowledge_refuses_while_a_run_could_still_be_verifying(self):
        after_report = remote_actions.SQL_TIMEOUT + 11 * remote_service.TIMEOUT
        with mock.patch.object(remote_actions, 'VERIFY_TIMEOUT_S', 120), \
                mock.patch.object(remote_actions, 'VERIFY_GALERA_TIMEOUT_S', 300):
            for action, kind, verify in (('service_restart', None, 120),
                                         ('ic_restart_member', 'group_replication', 120),
                                         ('galera_rejoin', 'galera', 300)):
                with self.subTest(action=action):
                    # SSH may run RUN_TIMEOUT, then verification polls up to its window and one
                    # last poll that started just before the deadline, then the after-report.
                    still_running = (cluster_recovery.RUN_TIMEOUT + verify + self._independent_poll_bound()
                                     + after_report - 1)
                    aid = self._pending(action, kind)
                    self._age_row(aid, still_running)
                    with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                        remote_actions.acknowledge({'connection': self._conn_dict('n1'), 'profile_id': 'n1'},
                                                   self.workspace)
                    self.assertEqual(ctx.exception.code, 'too_soon')
                    accept_age = (cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN + verify
                                  + remote_actions._verify_poll_bound_s() + after_report + 1)
                    self._age_row(aid, accept_age)
                    ack = remote_actions.acknowledge({'connection': self._conn_dict('n1'), 'profile_id': 'n1'},
                                                     self.workspace)
                    self.assertEqual(ack, {'acknowledged': True, 'audit_id': aid})

    # ---- OPUS N5 -----------------------------------------------------------

    def _standalone_conn(self, store, pid):
        p = store.get('profile', pid)
        return {'host': p['host'], 'port': p['port'], 'user': p['user'], 'profile_id': pid}

    def _cluster_claim_on_n1(self):
        """probe_ack_scope.py shape: n1 and n2 are standalone profiles of one Galera cluster."""
        import types
        self.store.delete_connection_group(self.GROUP_NAME)
        for pid in ('n1', 'n2', 'n3'):
            self.nodes[pid]['profile'] = self.store.get('profile', pid)
        store1, store2 = WorkspaceStore(self.store.path), WorkspaceStore(self.store.path)
        ws1, ws2 = types.SimpleNamespace(store=store1), types.SimpleNamespace(store=store2)
        c1, c2 = self._standalone_conn(store1, 'n1'), self._standalone_conn(store2, 'n2')
        plan1 = remote_actions.plan({'connection': c1, 'profile_id': 'n1', 'action': 'service_restart',
                                     'options': {}}, ws1)
        audit1 = dbops.AuditTrail(store1, remote_actions.OPERATION, 'ui', connection=c1)
        remote_actions._claim_attempt(
            audit1, 'n1', self.nodes['n1']['ssh']['id'], 'mariadb.service', ws1, plan1['commands'][0]['command'],
            {'action': 'service_restart', 'profile_id': 'n1', 'unit': 'mariadb.service',
             'ssh_id': self.nodes['n1']['ssh']['id'], 'spawned_at': None, 'cluster_kind': 'galera',
             'member_uuid': cl_base.GCOMM_1, 'galera_cluster_uuid': cl_base.STATE_UUID},
            {}, gcomm_uuid=cl_base.GCOMM_1, galera_cluster_uuid=cl_base.STATE_UUID)
        remote_actions._record_spawn(audit1, remote_actions.OPERATION)
        self._clear_runs()
        return audit1.id, ws2, c2

    def test_n5_pending_audit_refusal_names_the_blocking_member_and_audit(self):
        audit_id, ws2, c2 = self._cluster_claim_on_n1()
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan({'connection': c2, 'profile_id': 'n2', 'action': 'service_restart',
                                 'options': {}}, ws2)
        self.assertEqual(ctx.exception.code, 'pending_audit')
        self.assertIn('galera-1', str(ctx.exception))
        self.assertIn(str(audit_id), str(ctx.exception))

    def test_n5_blocked_member_acknowledges_cluster_claim_under_the_same_wait(self):
        audit_id, ws2, c2 = self._cluster_claim_on_n1()
        # Fresh claim: the blocked member finds it, and the wait rule still applies.
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.acknowledge({'connection': c2, 'profile_id': 'n2'}, ws2)
        self.assertEqual(ctx.exception.code, 'too_soon')
        self._age_row(audit_id, 100000)
        ack = remote_actions.acknowledge({'connection': c2, 'profile_id': 'n2'}, ws2)
        self.assertEqual(ack, {'acknowledged': True, 'audit_id': audit_id})
        # n2 can plan again.
        planned = remote_actions.plan({'connection': c2, 'profile_id': 'n2', 'action': 'service_restart',
                                       'options': {}}, ws2)
        self.assertEqual(planned['action'], 'service_restart')

    def test_n5_unreadable_cluster_scope_is_not_a_negative(self):
        audit_id, ws2, c2 = self._cluster_claim_on_n1()
        self._age_row(audit_id, 100000)
        self.host_sql['db2.example'] = dict(self.host_sql['db2.example'], down=True)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.acknowledge({'connection': c2, 'profile_id': 'n2'}, ws2)
        self.assertEqual(ctx.exception.code, 'no_pending')
        self.assertIn('could not be read', str(ctx.exception))
        # The claim is still pending.
        rows = [r for r in self.store.audit_records(status='pending') if r['id'] == audit_id]
        self.assertEqual(len(rows), 1)

    def test_n5_other_cluster_claim_is_not_acknowledged_from_n2(self):
        audit_id, ws2, c2 = self._cluster_claim_on_n1()
        self._age_row(audit_id, 100000)
        other = '99999999-9999-9999-9999-999999999999'
        self.host_sql['db2.example'] = cl_base._galera_sql_state('db2.example', 102, cl_base.GCOMM_2,
                                                                 state_uuid=other)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.acknowledge({'connection': c2, 'profile_id': 'n2'}, ws2)
        self.assertEqual(ctx.exception.code, 'no_pending')


class RedactionTests(unittest.TestCase):
    """SEC hardening (b): galera_host escapes control characters before the action redacts."""

    def test_password_with_control_characters_is_hidden_in_escaped_host_output(self):
        ssh_secret = 'ssh-secret-1'
        for db_password in ('pa\x1bss-db', 'bell\x07pw', 'tab\tpw', 'pl4in-db-pass', 'csi\x9bpw'):
            with self.subTest(db_password=repr(db_password)):
                raw = ('line one %s\nline two %s\n' % (ssh_secret, db_password)).encode('utf-8')
                transported = galera_host._safe_output(raw, ssh_secret, False)
                shown = remote_actions._redact_text(transported, ssh_secret, db_password)
                self.assertNotIn(db_password, shown)
                self.assertNotIn(connector.terminal_text(db_password), shown)
                self.assertNotIn(ssh_secret, shown)
                self.assertEqual(shown.count('[redacted]'), 2, shown)

    def test_truncated_escaped_password_suffix_is_hidden(self):
        db_password = 'pa\x1bss-db'
        escaped = connector.terminal_text(db_password)
        cut = escaped[:len(escaped) - 2]
        shown = remote_actions._redact_text('out ' + cut, db_password, truncated=True)
        self.assertNotIn(cut, shown)
        self.assertTrue(shown.endswith('[redacted]'), shown)


if __name__ == '__main__':
    unittest.main()
