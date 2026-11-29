"""FX-2a regressions at the real evidence, execution and audit boundaries.

Server replies are derived from the recorded cluster fixtures. No server is
started and no write reaches a database; policy and identity checks stay real.
"""
import os
import subprocess
from unittest import mock

import _cluster_fixtures as F
from _reviewed_replay import guarded_packets
from myflames import cluster as m, dbops, galera_recovery, reviewed_writes
from myflames.connector import ConnectorError
from myflames.workspace_store import WorkspaceStore
from test_cluster_actions import Home, Writes, local
from test_cluster_pxc_actions import PxcConnection, catalog, comparison, connector_timeout, prepare


FOLLOWUP_UNKNOWN = "The change was sent but the follow-up read could not confirm this node."
PLUGIN_SQL = (m.CLUSTER_TAG + "SELECT PLUGIN_STATUS FROM information_schema.PLUGINS "
              "WHERE PLUGIN_NAME = 'wsrep_provider'")
PLUGIN_REASON = "The wsrep_provider plugin makes wsrep_provider_options read-only on this server."
GROUP_LIMIT = ("Only this component and the saved connections in this group were compared. "
               "A node outside this component with no saved connection here was not checked.")
MIXED_MAJOR_WARNING = ("If PXC set MAINTENANCE itself because nodes run different major versions, "
                       "the server refuses this change; it returns to DISABLED by itself once "
                       "every node runs the same major version.")
MIXED_MAJOR_ERROR = ("pxc_maint_mode cannot be changed while using of multiple major versions")


def maria_connection(plugin='ACTIVE', version='11.8.9-MariaDB'):
    changes = {'version': version}
    conn, _ = F.recorded('galera-11.8-non-primary', edit=F.editor((F.VARIABLES, F.pairs(**changes))))
    conn.answers[PLUGIN_SQL] = [plugin + '\n' if plugin else '']
    return Writes(conn)


def group_checks(**extra):
    """Server-owned group context with the fixture's active saved connection."""
    profile = {'id': 'local', 'name': 'pxc-1', 'group': 'G', 'host': 'pxc-1', 'port': 3306}
    return dict(group_name='G', current_profile=profile, group_profiles=[profile], **extra)


class TestGaleraFollowup(Home):
    def test_successful_send_with_changed_or_unreadable_node_is_unknown_and_audited(self):
        for action, options in (('desync_node', {}), ('resync_node', {'donor': True}),
                                ('bootstrap_pc', {'non_primary': True}), ('maint_on', {}),
                                ('maint_off', {'mode': 'MAINTENANCE'})):
            for failure in ('identity', 'read'):
                with self.subTest(action=action, failure=failure):
                    conn = PxcConnection(**options)
                    _, _, plan = prepare(conn, action)
                    send = conn.run_write

                    def changed_after_send(sql, extra_flags=None, timeout=None):
                        reply = send(sql, extra_flags=extra_flags, timeout=timeout)
                        if failure == 'identity':
                            conn.variables['server_uuid'] = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
                        else:
                            conn.conn.error = ConnectorError('Lost connection during follow-up')
                        return reply

                    conn.run_write = changed_after_send
                    store = WorkspaceStore(os.path.join(self.tmp.name, action + '-' + failure + '.sqlite3'))
                    audit = dbops.AuditTrail(store, 'cluster_action', 'ui')
                    progress = reviewed_writes.Progress(len(plan['statements']))
                    with mock.patch.object(progress, 'set', wraps=progress.set) as events:
                        result = m.execute_action(conn, plan, audit=audit, typed=plan.get('typed_guard'),
                                                  progress=progress)
                    self.assertEqual(result['status'], 'unknown', result)
                    self.assertEqual(result['outcome'], 'unknown')
                    self.assertEqual(result['message'], FOLLOWUP_UNKNOWN)
                    self.assertEqual(result['states'], ['unknown'])
                    self.assertIsNone(result['after'])
                    self.assertIsNone(result['effect'])
                    self.assertEqual(result['sent'], plan['statements'])
                    self.assertEqual(result['not_sent'], [])
                    self.assertEqual((progress.phase, progress.status, progress.states),
                                     ('finished', 'unknown', ['unknown']))
                    self.assertEqual(len(conn.writes), 1)
                    records = dbops.audit_report(store)['records']
                    self.assertEqual(len(records), 1)
                    self.assertEqual((records[0]['status'], records[0]['outcome']), ('unknown', 'unknown'))
                    self.assertEqual(records[0]['message'], FOLLOWUP_UNKNOWN)
                    self.assertFalse(any(len(call[0]) > 2 and call[0][2] == 'done'
                                         for call in events.call_args_list),
                                     'A concurrent progress read must never see a false success')


class TestMaintenanceFailures(Home):
    def test_words_timed_out_without_typed_timeout_cannot_confirm_success(self):
        for error in ('Transport diagnostic: upstream timed out',
                      'Query timed out after 40s; the outcome is unknown.'):
            with self.subTest(error=error):
                conn = PxcConnection(after_mode='MAINTENANCE', fail=ConnectorError(error))
                _, _, plan = prepare(conn, 'maint_on')
                result = m.execute_action(conn, plan)
                self.assertEqual(result['status'], 'unknown', result)
                self.assertIsNone(result['after'])
                self.assertEqual(conn.conn.calls[conn.read_count_at_send:], [],
                                 'Only a typed connector timeout requests the special readback')
                self.assertEqual(len(conn.writes), 1)

    def test_typed_connector_timeout_does_not_depend_on_message(self):
        timeout = connector_timeout()
        self.assertIsInstance(timeout.__context__, subprocess.TimeoutExpired)
        timeout.args = ('The connector exceeded its local deadline.',)
        conn = PxcConnection(after_mode='MAINTENANCE', fail=timeout)
        _, _, plan = prepare(conn, 'maint_on')
        result = m.execute_action(conn, plan)
        self.assertEqual(result['status'], 'done', result)
        self.assertEqual(result['after']['pxc_maint_mode'], 'MAINTENANCE')
        self.assertEqual(len(conn.writes), 1)

    def test_typed_timeout_failed_readback_finishes_unknown_audit(self):
        conn = PxcConnection(after_mode='MAINTENANCE', fail=connector_timeout())
        _, _, plan = prepare(conn, 'maint_on')
        send = conn.run_write

        def send_then_lose_node(sql, extra_flags=None, timeout=None):
            try:
                return send(sql, extra_flags=extra_flags, timeout=timeout)
            finally:
                conn.conn.error = ConnectorError('Follow-up connection was lost')

        conn.run_write = send_then_lose_node
        store = WorkspaceStore(os.path.join(self.tmp.name, 'timeout-readback.sqlite3'))
        audit = dbops.AuditTrail(store, 'cluster_action', 'ui')
        result = m.execute_action(conn, plan, audit=audit)
        self.assertEqual((result['status'], result['outcome']), ('unknown', 'unknown'))
        self.assertEqual(result['message'], FOLLOWUP_UNKNOWN)
        self.assertIsNone(result['after'])
        self.assertEqual(len(conn.writes), 1)
        records = dbops.audit_report(store)['records']
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]['status'], records[0]['outcome']), ('unknown', 'unknown'))

    def test_mixed_major_warning_is_limited_to_pxc_strict_end_maintenance(self):
        for version in ('5.7.44-31.65', '8.0.43-34.1', '8.4.11-11.1'):
            for strict in ('ENFORCING', 'MASTER', 'PERMISSIVE', 'DISABLED'):
                with self.subTest(version=version, strict=strict):
                    conn = PxcConnection(version=version, mode='MAINTENANCE')
                    conn.variables['pxc_strict_mode'] = strict
                    _, _, plan = prepare(conn, 'maint_off')
                    self.assertEqual(MIXED_MAJOR_WARNING in plan['warnings'],
                                     version.startswith('8.') and strict in ('ENFORCING', 'MASTER'))

    def test_mixed_major_refusal_has_named_outcome_and_one_audit(self):
        conn = PxcConnection(mode='MAINTENANCE')
        _, _, plan = prepare(conn, 'maint_off')
        send = conn.run_write

        def refuse(sql, extra_flags=None, timeout=None):
            line = guarded_packets(sql)[0][2]
            conn.fail = ConnectorError('ERROR 1105 (HY000) at line %d: %s' % (line, MIXED_MAJOR_ERROR))
            return send(sql, extra_flags=extra_flags, timeout=timeout)

        conn.run_write = refuse
        store = WorkspaceStore(os.path.join(self.tmp.name, 'mixed-major.sqlite3'))
        audit = dbops.AuditTrail(store, 'cluster_action', 'ui')
        result = m.execute_action(conn, plan, audit=audit)
        self.assertEqual(result['status'], 'failed', result)
        self.assertEqual(result.get('outcome'), 'pxc_mixed_major_versions')
        self.assertIn('different major versions', result['message'])
        self.assertIn('DISABLED by itself', result['message'])
        self.assertEqual(len(conn.writes), 1)
        records = dbops.audit_report(store)['records']
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]['status'], records[0]['outcome']), ('error', 'pxc_mixed_major_versions'))

    def test_mixed_major_words_without_server_refusal_stay_unknown(self):
        conn = PxcConnection(mode='MAINTENANCE', fail=ConnectorError(MIXED_MAJOR_ERROR))
        _, _, plan = prepare(conn, 'maint_off')
        result = m.execute_action(conn, plan)
        self.assertEqual(result['status'], 'unknown', result)
        self.assertNotEqual(result.get('outcome'), 'pxc_mixed_major_versions')

    def test_unrelated_server_error_with_later_mixed_major_text_is_not_renamed(self):
        for separator in ('\n', ': '):
            with self.subTest(separator=separator):
                conn = PxcConnection(mode='MAINTENANCE')
                _, _, plan = prepare(conn, 'maint_off')
                send = conn.run_write

                def refuse(sql, extra_flags=None, timeout=None):
                    line = guarded_packets(sql)[0][2]
                    conn.fail = ConnectorError('ERROR 1105 (HY000) at line %d: unrelated refusal%s%s' %
                                               (line, separator, MIXED_MAJOR_ERROR))
                    return send(sql, extra_flags=extra_flags, timeout=timeout)

                conn.run_write = refuse
                result = m.execute_action(conn, plan)
                self.assertEqual(result['status'], 'failed', result)
                self.assertNotEqual(result.get('outcome'), 'pxc_mixed_major_versions')


class TestMariaProviderPlugin(Home):
    def test_active_plugin_disables_bootstrap_from_bound_planning_read(self):
        for version in ('11.0.1-MariaDB', '11.8.9-MariaDB', '5.5.5-11.8.9-MariaDB'):
            with self.subTest(version=version):
                conn = maria_connection(version=version)
                report, checks = m.prepare_action(conn, 'bootstrap_pc')
                action = catalog(report, checks)['bootstrap_pc']
                self.assertFalse(action['enabled'])
                self.assertEqual(action['why_not'], PLUGIN_REASON)
                with self.assertRaisesRegex(ValueError, 'read-only'):
                    m.plan_action(report, 'bootstrap_pc', local(report)['key'], checks)
                reads = [(sql, flags) for sql, flags in conn.conn.calls if PLUGIN_SQL in sql]
                self.assertEqual(len(reads), 1)
                self.assertTrue(reads[0][0].startswith('DELIMITER '))
                self.assertIn('--skip-reconnect', reads[0][1])
                self.assertEqual(conn.writes, [])

    def test_plugin_query_is_only_for_bootstrap_on_supported_mariadb(self):
        conn = maria_connection()
        m.read_status(conn)
        m.prepare_action(conn, 'desync_node')
        m.prepare_action(conn, 'resync_node')
        self.assertFalse(any(PLUGIN_SQL in sql for sql, _ in conn.conn.calls))
        for conn in (maria_connection(version='10.11.9-MariaDB'), PxcConnection(non_primary=True)):
            prepare(conn, 'bootstrap_pc')
            self.assertFalse(any(PLUGIN_SQL in sql for sql, _ in conn.conn.calls))

    def test_primary_node_keeps_bootstrap_refusal_without_plugin_query(self):
        conn = Writes(F.conn('galera-11.8-healthy'))
        report, checks = m.prepare_action(conn, 'bootstrap_pc')
        self.assertFalse(any(PLUGIN_SQL in sql for sql, _ in conn.conn.calls))
        action = catalog(report, checks)['bootstrap_pc']
        self.assertFalse(action['enabled'])
        self.assertEqual(action['why_not'], 'This node is not in a non-Primary component.')

    def test_absent_or_disabled_plugin_allows_bootstrap(self):
        for plugin in ('', 'DISABLED'):
            with self.subTest(plugin=plugin):
                conn = maria_connection(plugin=plugin)
                report, checks, _ = prepare(conn, 'bootstrap_pc')
                self.assertTrue(catalog(report, checks)['bootstrap_pc']['enabled'])
                self.assertTrue(any(PLUGIN_SQL in sql for sql, _ in conn.conn.calls))

    def test_plugin_enabled_after_review_refuses_before_send(self):
        conn = maria_connection(plugin='DISABLED')
        _, _, plan = prepare(conn, 'bootstrap_pc')
        conn.conn.answers[PLUGIN_SQL] = ['ACTIVE\n']
        result = m.execute_action(conn, plan, typed=plan['typed_guard'])
        self.assertEqual(result['status'], 'refused', result)
        self.assertIn(PLUGIN_REASON, result['message'])
        self.assertEqual(conn.writes, [])

    def test_unreadable_or_malformed_plugin_rows_do_not_allow_bootstrap(self):
        for response in (F.refused('ERROR 1142 (42000) at line 1: SELECT command denied'),
                         'NULL\n', 'ACTIVE\nDISABLED\n', 'DISABLED\textra\n', 'unrecognized\n'):
            with self.subTest(response=response):
                conn = maria_connection(plugin='DISABLED')
                conn.conn.answers[PLUGIN_SQL] = [response]
                report, checks = m.prepare_action(conn, 'bootstrap_pc')
                action = catalog(report, checks)['bootstrap_pc']
                self.assertFalse(action['enabled'])
                self.assertIn('plugin status could not be read', action['why_not'])
                with self.assertRaises(ValueError):
                    m.plan_action(report, 'bootstrap_pc', local(report)['key'], checks)
                self.assertEqual(conn.writes, [])

    def test_plugin_packet_from_another_node_refuses_without_sending(self):
        conn = maria_connection(plugin='DISABLED')
        _, _, plan = prepare(conn, 'bootstrap_pc')
        other, _ = F.recorded('galera-11.8-non-primary', edit=F.editor(
            (F.VARIABLES, F.pairs(version='11.8.9-MariaDB')),
            (F.WSREP, F.pairs(wsrep_gcomm_uuid='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'))))
        other.answers[PLUGIN_SQL] = ['DISABLED\n']
        original_read = conn.run

        def rotate(sql, extra_flags=None, timeout=None, **kwargs):
            if PLUGIN_SQL in sql:
                return other.run(sql, extra_flags=extra_flags, timeout=timeout, **kwargs)
            return original_read(sql, extra_flags=extra_flags, timeout=timeout, **kwargs)

        conn.run = rotate
        result = m.execute_action(conn, plan, typed=plan['typed_guard'])
        self.assertEqual(result['status'], 'refused', result)
        self.assertEqual(conn.writes, [])


class TestGaleraReviewWording(Home):
    def test_resync_describes_flow_control_limit_and_remaining_desync(self):
        _, _, plan = prepare(PxcConnection(donor=True), 'resync_node')
        self.assertIn('receive queue falls to the flow-control lower limit, then Synced', plan['description'])
        self.assertIn('stays Donor/Desynced while a state transfer or backup still holds a desync',
                      plan['description'])

    def test_certification_text_and_caveat_both_scope_resets_to_galera_4(self):
        for text in (m.CERT_FAILURES_TEXT % '7', m.CERT_FAILURES_CAVEAT):
            self.assertIn('Galera 4', text)
            self.assertNotIn('whether this counter resets is up to the provider', text)

    def test_bootstrap_comparison_counts_include_zero_and_fall_back_when_missing(self):
        for fields, expected in (({'compared': 2, 'known': 3}, 'positions compared for 2 of 3 known nodes'),
                                 ({'compared': 0, 'known': 3}, 'positions compared for 0 of 3 known nodes'),
                                 ({}, 'peer positions compared')):
            with self.subTest(fields=fields):
                guard = dict(comparison(), **fields)
                with mock.patch.object(galera_recovery, 'bootstrap_guard', return_value=guard):
                    _, _, plan = prepare(PxcConnection(non_primary=True), 'bootstrap_pc',
                                         lambda: group_checks(bootstrap_peers=lambda: []))
                self.assertIn(expected, plan['verified'])
                self.assertIn(GROUP_LIMIT, plan['warnings'])

    def test_group_warning_is_present_even_without_comparison(self):
        _, _, plan = prepare(PxcConnection(non_primary=True), 'bootstrap_pc', group_checks)
        self.assertIn(GROUP_LIMIT, plan['warnings'])
        self.assertFalse(any('not a Group connection' in text for text in plan['warnings']))
