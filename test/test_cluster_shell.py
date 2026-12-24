"""InnoDB Cluster and InnoDB ClusterSet changes run through MySQL Shell
(myflames/cluster_shell.py and the Shell half of myflames/cluster.py's
reviewed actions), and the ClusterSet read (cluster.py _read_clusterset).

The ClusterSet servers are synthetic (test/_cluster_fixtures.py, "InnoDB
ClusterSet"); the MISSING member is the live recording ic-8.4-member-offline.
MySQL Shell itself is replaced: by a recorder of what would be sent, and,
for the command line and the option file, by a stand-in ``mysqlsh`` program.
"""
import copy
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import _cluster_fixtures as F
from myflames import cluster as m, cluster_shell, dbops, ui
from myflames.connector import ConnectorError
from myflames.reviewed_writes import Refusal
from test_cluster import install_clusterset_batch_replay

install_clusterset_batch_replay()

SHELL = {'path': '/opt/mysqlsh/bin/mysqlsh', 'realpath': '/opt/mysqlsh/bin/mysqlsh', 'version': '8.4.6',
         'version_tuple': [8, 4, 6]}
CHECKS = {'shell': SHELL}
TAG = '/*myflames:cluster_op*/ '
SHELL_TAG = m.CLUSTER_SHELL_ACTION_TAG

# Public Amazon Root CA 3, used only as deterministic test data.
SHELL_ROOT_PEM = """-----BEGIN CERTIFICATE-----
MIIBtjCCAVugAwIBAgITBmyf1XSXNmY/Owua2eiedgPySjAKBggqhkjOPQQDAjA5
MQswCQYDVQQGEwJVUzEPMA0GA1UEChMGQW1hem9uMRkwFwYDVQQDExBBbWF6b24g
Um9vdCBDQSAzMB4XDTE1MDUyNjAwMDAwMFoXDTQwMDUyNjAwMDAwMFowOTELMAkG
A1UEBhMCVVMxDzANBgNVBAoTBkFtYXpvbjEZMBcGA1UEAxMQQW1hem9uIFJvb3Qg
Q0EgMzBZMBMGByqGSM49AgEGCCqGSM49AwEHA0IABCmXp8ZBf8ANm+gBG1bG8lKl
ui2yEujSLtf6ycXYqm0fc4E7O5hrOXwzpcVOho6AF2hiRVd9RFgdszflZwjrZt6j
QjBAMA8GA1UdEwEB/wQFMAMBAf8wDgYDVR0PAQH/BAQDAgGGMB0GA1UdDgQWBBSr
ttvXBp43rDCGB5Fwx5zEGbF4wDAKBggqhkjOPQQDAgNJADBGAiEA4IWSoxe3jfkr
BqWTrBqYaGFy+uGh0PsceGCmQ5nFuMQCIQCcAu/xlJyzlvnrxir4tiz+OpAUFteM
YyRIHN8wfdVoOw==
-----END CERTIFICATE-----
"""


def member(report, name):
    return next(x for x in report['members'] if x['name'] == name)


def local(report):
    return next(x for x in report['members'] if x['local'])


def offered(report, key, checks=CHECKS):
    actions = m.available_actions(report, key, checks)
    if key == local(report)['key']:
        actions += m.overview_actions(report, checks)
    return [a['id'] for a in actions if a['enabled']]


def missing(report):
    return next(x for x in report['members'] if x['state'] == 'MISSING')


def clusterset_reads(report, primary_unreachable=False):
    """Explicit synthetic observations for planner tests, never raw read tests.

    The original fixtures open only the local connection. A metadata row is
    not evidence of a live remote cluster, so action tests supply the route,
    UUID, group, and channel that a fresh group read would have observed.
    Failover additionally supplies a failed connection probe for every old
    primary member; an unreadable SQL query alone must never enable it.
    """
    cs = report.get('clusterset')
    if not cs:
        return report
    primary_cluster = next((c for c in cs['clusters'] if c.get('role') == 'PRIMARY' and not c.get('invalidated')), None)
    primary_uuid = ((primary_cluster or {}).get('primary') or {}).get('server_uuid')
    if not primary_uuid and primary_cluster:
        primary_instances = primary_cluster.get('members') or primary_cluster.get('instances') or []
        if primary_instances:
            primary_uuid = primary_instances[0].get('server_uuid')
    for cluster in cs['clusters']:
        if cluster.get('local'):
            if cluster.get('route'):
                cluster['route'].setdefault('server_uuid', report['server']['server_uuid'])
            if cluster.get('role') == 'PRIMARY' and not cluster.get('invalidated'):
                if cluster.get('disable_super_read_only_if_primary') is None:
                    cluster['disable_super_read_only_if_primary'] = True
                # These planner fixtures explicitly supply the member-action
                # observation. Derive fencing only when raw SRO was read too.
                if isinstance(cluster.get('super_read_only'), bool):
                    cluster['fenced_writes'] = (cluster['super_read_only'] and
                                                 not cluster['disable_super_read_only_if_primary'])
                if not cluster.get('channel') or cluster['channel'].get('present') is None:
                    cluster['channel'] = {'present': False, 'workers': [], 'read_error': None, 'status': 'MISSING'}
            elif cluster.get('role') == 'REPLICA' and not cluster.get('invalidated'):
                if cluster.get('disable_super_read_only_if_primary') is None:
                    cluster['disable_super_read_only_if_primary'] = False
                if cluster.get('channel') and cluster['channel'].get('source_uuid') is None and primary_uuid:
                    cluster['channel']['source_uuid'] = primary_uuid
            continue
        if cluster.get('read') in ('route', 'this_connection'):
            continue
        instances = copy.deepcopy(cluster.get('instances') or [])
        if not instances:
            continue
        for index, instance in enumerate(instances):
            instance.update(state='ONLINE', role='PRIMARY' if index == 0 else 'SECONDARY')
        route = {'profile_id': 'route:' + cluster['name'], 'profile_name': cluster['name'],
                 'self': False, 'server_uuid': instances[0]['server_uuid']}
        channel = ({'present': False, 'workers': [], 'read_error': None, 'status': 'MISSING'}
                   if cluster.get('role') == 'PRIMARY' else {
            'present': True, 'receiver_state': 'ON', 'applier_state': 'ON',
            'last_error_number': 0, 'read_error': None, 'source': 'mf-main-1:3306',
            'source_uuid': primary_uuid, 'status': 'OK',
        })
        cluster.update(route=route, read='route', read_error=None, members=instances,
                       primary=instances[0], quorum=True, super_read_only=cluster.get('role') != 'PRIMARY',
                       disable_super_read_only_if_primary=cluster.get('role') == 'PRIMARY',
                       fenced_writes=cluster.get('role') != 'PRIMARY',
                       channel=channel, status='INVALIDATED' if cluster.get('invalidated') else 'OK')
    if primary_unreachable:
        primary = next(c for c in cs['clusters'] if c.get('role') == 'PRIMARY' and not c.get('invalidated'))
        primary.update(route=None, read='failed', read_error='Every saved member connection failed.',
                       primary=None, quorum=None, status='NOT_READ')
        report._clusterset_reachability = {primary['name']: [
            {'server_uuid': member['server_uuid'], 'reachable': False} for member in primary['members']]}
    return report


def action_report(scenario, action=None):
    return clusterset_reads(F.report(scenario), primary_unreachable=bool(
        action and action.startswith('force_primary_cluster')))


class Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.dict(os.environ, {'HOME': self.tmp.name, 'USERPROFILE': self.tmp.name,
                                               'MYFLAMES_SECRET_BACKEND': 'vault'})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)


class TestClusterSetRead(unittest.TestCase):
    def test_outside_a_clusterset_there_is_no_clusterset(self):
        for name in ('ic-8.4-healthy', 'ic-8.4-member-offline', 'ic-8.4-metadata-2.4', 'gr-8.4-multi-primary'):
            self.assertNotIn('clusterset', F.report(name), name)

    def test_metadata_before_2_1_is_not_asked(self):
        conn = F.ScenarioConn(F._ic([F._gr_member(i) for i in range(3)], [F._gr_stats(i) for i in range(3)],
                                    version=(2, 0, 0)))
        report = m.read_status(conn)
        self.assertNotIn('clusterset', report)
        self.assertFalse(any('v2_cs_members' in sql for sql, _ in conn.calls))

    def test_primary_cluster(self):
        report = F.report('ic-8.4-clusterset-primary')
        cs = report['clusterset']
        self.assertEqual((cs['name'], cs['local_cluster'], cs['local_role'], cs['primary_cluster']),
                         ('mfcs', 'mfcluster', 'PRIMARY', 'mfcluster'))
        self.assertEqual([(c['name'], c['role'], c['invalidated'], c['local']) for c in cs['clusters']],
                         [('mfcluster', 'PRIMARY', False, True), ('drcluster', 'REPLICA', False, False)])
        # The other cluster's instances come from the shared metadata; this
        # cluster's members are the report's members.
        self.assertEqual(cs['clusters'][0]['instances'], [])
        self.assertEqual([i['address'] for i in cs['clusters'][1]['instances']],
                         ['mf-dr-1:3306', 'mf-dr-2:3306', 'mf-dr-3:3306'])
        self.assertEqual(len(report['members']), 3, 'other clusters are never drawn as members')
        self.assertFalse(cs['from_local_copy'])
        self.assertIsNone(cs['channel'], 'the primary cluster has no clusterset_replication channel')
        self.assertEqual(report['status'], 'ok')
        text = m.format_text(report)
        self.assertNotIn('\nClusterSet ', text)
        self.assertNotIn('drcluster  REPLICA', text)
        self.assertEqual(json.loads(json.dumps(report))['clusterset'], cs)

    def test_clusterset_group_identity_is_from_metadata_and_not_public_json(self):
        conn = F.conn('ic-8.4-clusterset-primary')
        report = m.read_status(conn)
        rows = conn.scenario['tables']['mysql_innodb_cluster_metadata.v2_gr_clusters']
        self.assertEqual(report._clusterset_groups, {row[1]: row[3] for row in rows})
        self.assertEqual(set(report._clusterset_groups), {'mfcluster', 'drcluster'})
        self.assertNotIn('_clusterset_groups', json.dumps(report))
        self.assertNotIn('_clusterset_guideline_hashes', json.dumps(report))
        plan = m.plan_action(clusterset_reads(report), 'set_primary_cluster:drcluster', local(report)['key'], CHECKS)
        self.assertEqual(plan['expect']['server_identity']['adminapi'],
                         {'kind': 'clusterset', 'name': 'mfcs', 'groups': report._clusterset_groups,
                          'view_id': str(report['clusterset']['view_id']),
                          'roles': {'mfcluster': 'PRIMARY', 'drcluster': 'REPLICA'},
                          'invalidated': {'mfcluster': False, 'drcluster': False},
                          'primary_cluster': 'mfcluster',
                          'metadata_addresses': ['mf-dr-1:3306', 'mf-dr-2:3306', 'mf-dr-3:3306',
                                                 'mf-ic-1:3306', 'mf-ic-2:3306', 'mf-ic-3:3306'],
                          'routing': {'clusterset_id': 'cs-1', 'cluster_ids': ['cid-1', 'cid-2'],
                                      'defaults': {}, 'clusters': {'cid-1': {}, 'cid-2': {}},
                                      'routers': [], 'guidelines': {}, 'guideline_attributes': None}})

    def test_replica_cluster_reads_its_channel_on_its_primary(self):
        report = F.report('ic-8.4-clusterset-replica')
        cs = report['clusterset']
        self.assertEqual((cs['local_role'], cs['primary_cluster'], cs['from_local_copy']),
                         ('REPLICA', 'maincluster', True))
        self.assertEqual((cs['channel']['receiver_state'], cs['channel']['applier_state'], cs['channel']['source']),
                         ('ON', 'ON', 'mf-main-1:3306'))
        main = cs['clusters'][0]
        self.assertEqual([i['address'] for i in main['instances'] if i['source']], ['mf-main-1:3306'])
        self.assertNotIn('(clusterset_replication source)', m.format_text(report))
        self.assertEqual(report['status'], 'ok')
        self.assertTrue(any('replicated copy' in n for n in report['notes']))
        self.assertNotIn('clusterset_replication from mf-main-1:3306: receiver ON, applier ON', m.format_text(report))

    def test_channel_off_is_a_problem(self):
        report = F.report('ic-8.4-clusterset-replica-channel-off')
        (finding,) = [f for f in report['findings'] if f['id'] == 'clusterset_channel']
        self.assertEqual(finding['status'], 'problem')
        self.assertIn('2003', finding['text'])
        self.assertEqual(finding['member'], local(report)['key'])
        self.assertEqual(report['status'], 'problem')

    def test_channel_is_read_only_on_the_primary(self):
        scenario = F.SCENARIOS['ic-8.4-clusterset-replica']
        conn = F.ScenarioConn(dict(scenario, variables=F._mysql_vars(server_uuid=F.SERVER_UUIDS[1])))
        report = m.read_status(conn)
        self.assertIsNone(report['clusterset']['channel'])
        self.assertFalse(any('clusterset_replication' in sql for sql, _ in conn.calls))

    def test_invalidated_clusters(self):
        seen = F.report('ic-8.4-clusterset-invalidated')
        (finding,) = [f for f in seen['findings'] if f['id'] == 'clusterset_invalidated']
        self.assertEqual(finding['status'], 'watch')
        self.assertIn('drcluster', finding['text'])
        self.assertTrue(next(c for c in seen['clusterset']['clusters'] if c['name'] == 'drcluster')['invalidated'])
        self.assertNotIn('\nClusterSet ', m.format_text(seen))
        mine = F.report('ic-8.4-clusterset-local-invalidated')
        (finding,) = [f for f in mine['findings'] if f['id'] == 'clusterset_invalidated']
        self.assertEqual((finding['status'], mine['clusterset']['invalidated']), ('problem', True))
        self.assertIn('ClusterSet.rejoin_cluster', finding['text'])

    def test_read_is_read_only(self):
        from test_cluster import assert_cluster_read_only
        for name in ('ic-8.4-clusterset-primary', 'ic-8.4-clusterset-replica-channel-off'):
            conn = F.conn(name)
            m.read_status(conn)
            assert_cluster_read_only(self, conn, m.CLUSTER_TAG)

    def test_denied_metadata_view_is_a_note(self):
        scenario = dict(F.SCENARIOS['ic-8.4-clusterset-primary'])
        scenario['tables'] = dict(scenario['tables'])
        scenario['tables']['mysql_innodb_cluster_metadata.v2_cs_members'] = ConnectorError(
            "mysql client exited 1: ERROR 1142 (42000) at line 1: SELECT command denied to user 'app'@'%' for "
            "table 'v2_cs_members'")
        report = m.read_status(F.ScenarioConn(scenario))
        self.assertNotIn('clusterset', report)
        self.assertTrue(any('v2_cs_members' in n for n in report['notes']))

    def test_read_replica_reads_the_clusterset_from_its_local_copy(self):
        """Connected to a read replica of the ClusterSet's primary cluster:
        the band comes from its replicated copy of the metadata."""
        report = F.report('ic-8.4-read-replica-clusterset')
        cs = report['clusterset']
        self.assertEqual((cs['name'], cs['local_cluster'], cs['local_role'], cs['primary_cluster']),
                         ('mfcs', 'mfcluster', 'PRIMARY', 'mfcluster'))
        self.assertTrue(cs['from_local_copy'])
        self.assertEqual([(c['name'], c['role'], c['local']) for c in cs['clusters']],
                         [('mfcluster', 'PRIMARY', True), ('drcluster', 'REPLICA', False)])
        self.assertEqual(cs['clusters'][0]['instances'], [])
        self.assertEqual([i['address'] for i in cs['clusters'][1]['instances']],
                         ['mf-dr-1:3306', 'mf-dr-2:3306', 'mf-dr-3:3306'])
        self.assertEqual(local(report)['instance_type'], 'read-replica')
        self.assertEqual(report['metadata']['local_copy'], 'read_replica')
        notes = [n for n in report['notes'] if 'ClusterSet' in n]
        self.assertEqual(len(notes), 1, notes)
        self.assertIn('read replica', notes[0])
        self.assertIn('replicated copy', notes[0])
        self.assertEqual(json.loads(json.dumps(report))['clusterset'], cs)

    def test_read_replica_clusterset_metadata_2_2_on_8_0_and_8_4(self):
        for version in ('8.0.44', '8.4.11'):
            with self.subTest(version=version):
                scenario = F.SCENARIOS['ic-8.4-read-replica-clusterset']
                conn = F.ScenarioConn(dict(scenario, variables=dict(scenario['variables'], version=version)))
                report = m.read_status(conn)
                self.assertEqual(report['server_version'], version)
                cs = report['clusterset']
                self.assertTrue(cs['from_local_copy'])
                self.assertEqual((cs['local_cluster'], cs['primary_cluster']), ('mfcluster', 'mfcluster'))

    def test_read_replica_outside_a_clusterset_is_unchanged(self):
        conn = F.conn('ic-8.4-read-replica-local')
        report = m.read_status(conn)
        self.assertNotIn('clusterset', report)
        self.assertFalse(any('ClusterSet' in n for n in report['notes']))
        self.assertEqual(local(report)['state'], 'Replicating')


class TestOffered(unittest.TestCase):
    def test_discovery_keeps_an_old_shell_for_the_versioned_refusal(self):
        old = dict(SHELL, version='8.0.31', version_tuple=[8, 0, 31])
        with mock.patch('myflames.client_tools.discover', return_value={'shells': [old]}):
            found = cluster_shell.find_shell()
        self.assertEqual(found, old)
        report = action_report('ic-8.4-healthy')
        action = next(a for a in m.overview_actions(report, {'shell': found})
                      if a['id'] == 'switch_to_multi_primary')
        self.assertFalse(action['enabled'])
        self.assertIn('found 8.0.31', action['why_not'])
        self.assertIn('Get MySQL Shell', action['fix'])

    def test_shell_action_version_thresholds(self):
        cases = (
            ('ic-8.4-healthy', 'switch_to_multi_primary', 'local', (8, 0, 32), (8, 0, 31)),
            ('ic-8.4-healthy', 'switch_to_single_primary', 'multi', (8, 0, 32), (8, 0, 31)),
            ('ic-8.4-member-offline', 'rejoin_instance', 'missing', (8, 1, 0), (8, 0, 34)),
            ('ic-8.4-clusterset-primary', 'set_primary_cluster:drcluster', 'local', (8, 0, 32), (8, 0, 31)),
            ('ic-8.4-clusterset-replica', 'force_primary_cluster:mfcluster', 'local', (8, 0, 32), (8, 0, 31)),
            ('ic-8.4-clusterset-invalidated', 'rejoin_cluster:drcluster', 'local', (8, 0, 32), (8, 0, 31)),
            ('ic-8.4-clusterset-replica', 'switchover', 'secondary', (8, 0, 32), (8, 0, 31)),
        )
        for scenario, action, who, threshold, below in cases:
            report = action_report(scenario, action)
            if who == 'multi':
                report['cluster']['topology'] = 'multi_primary'
            target = (missing(report) if who == 'missing' else
                      next(x for x in report['members'] if x['role'] == 'SECONDARY') if who == 'secondary' else
                      local(report))
            for version, present in ((threshold, True), (below, False)):
                with self.subTest(action=action, version=version):
                    checks = {'shell': dict(SHELL, version_tuple=list(version))}
                    self.assertEqual(action in offered(report, target['key'], checks), present)
                    if present:
                        self.assertEqual(m.plan_action(report, action, target['key'], checks)['via'], 'mysqlsh')
                    else:
                        with self.assertRaises(ValueError):
                            m.plan_action(report, action, target['key'], checks)

    def test_shell_without_a_version_offers_no_shell_actions(self):
        for version in (None, []):
            for scenario in ('ic-8.4-healthy', 'ic-8.4-member-offline', 'ic-8.4-clusterset-replica'):
                report = action_report(scenario)
                checks = {'shell': dict(SHELL, version_tuple=version)}
                for target in report['members']:
                    self.assertFalse(any(m._via_shell(report, a) for a in offered(report, target['key'], checks)))

    def test_nothing_from_mysql_shell_without_mysql_shell(self):
        for name in ('ic-8.4-healthy', 'ic-8.4-member-offline', 'ic-8.4-clusterset-primary',
                     'ic-8.4-clusterset-replica'):
            report = action_report(name)
            for x in report['members']:
                ids = offered(report, x['key'], None)
                for action in ids:
                    self.assertFalse(m._via_shell(report, action), (name, action))

    def test_ssh_offers_and_plans_no_shell_action_on_any_member(self):
        checks = dict(CHECKS, ssh=True)
        for scenario in ('ic-8.4-healthy', 'ic-8.4-member-offline', 'ic-8.4-clusterset-primary',
                         'ic-8.4-clusterset-replica', 'ic-8.4-clusterset-invalidated'):
            for topology in ('single_primary', 'multi_primary'):
                report = action_report(scenario)
                report['cluster']['topology'] = topology
                direct_shell_actions = set()
                for target in report['members']:
                    direct_shell_actions.update(a for a in offered(report, target['key']) if m._via_shell(report, a))
                self.assertTrue(direct_shell_actions, (scenario, topology))
                for target in report['members']:
                    with self.subTest(scenario=scenario, topology=topology, member=target['key']):
                        self.assertFalse(any(m._via_shell(report, a)
                                             for a in offered(report, target['key'], checks)))
                        for action in direct_shell_actions:
                            with self.assertRaises(ValueError):
                                m.plan_action(report, action, target['key'], checks)

    def test_ssh_keeps_sql_cluster_actions(self):
        for scenario in ('ic-8.4-healthy', 'ic-8.4-clusterset-primary', 'gr-8.4-two-members'):
            report = action_report(scenario)
            secondary = next(x for x in report['members'] if x['role'] == 'SECONDARY')
            for action, target in (('stop_member', local(report)), ('switchover', secondary)):
                with self.subTest(scenario=scenario, action=action):
                    checks = dict(CHECKS, ssh=True)
                    self.assertIn(action, offered(report, target['key'], checks))
                    self.assertNotIn('via', m.plan_action(report, action, target['key'], checks))

    def test_ssh_report_note_appears_once_only_with_shell_on_innodb_cluster(self):
        note = ("MySQL Shell changes are not offered over an SSH connection: MySQL Shell connects to the other "
                "members directly, outside the tunnel, with this connection's user and password. Run them in "
                "MySQL Shell from a host that reaches the members.")
        report = action_report('ic-8.4-healthy')
        for _ in range(2):
            m.with_actions(report, shell=SHELL, ssh=True)
            self.assertEqual(report['notes'].count(note), 1)
            self.assertFalse(any(m._via_shell(report, a['id']) for x in report['members'] for a in x['actions'] if a['enabled']))
        for shell, ssh, scenario in ((SHELL, False, 'ic-8.4-healthy'),
                                     (None, True, 'ic-8.4-healthy'),
                                     (SHELL, True, 'gr-8.4-two-members')):
            with self.subTest(shell=shell, ssh=ssh, scenario=scenario):
                with mock.patch.object(cluster_shell, 'find_shell', return_value=None):
                    report = m.with_actions(action_report(scenario), shell=shell, ssh=ssh)
                self.assertNotIn(note, report['notes'])

    def test_invalid_shell_addresses_are_not_offered_or_planned(self):
        for address in ('mf-a:3306\n', 'mf-a:٣٣٠٦', 'mf-a:３３０６'):
            for scenario, action in (('ic-8.4-member-offline', 'rejoin_instance'),
                                     ('ic-8.4-clusterset-replica', 'switchover')):
                with self.subTest(address=address, action=action):
                    report = action_report(scenario)
                    target = (missing(report) if action == 'rejoin_instance' else
                              next(x for x in report['members'] if x['role'] == 'SECONDARY'))
                    self.assertIn(action, offered(report, target['key']))
                    target['address'] = address
                    self.assertNotIn(action, offered(report, target['key']))
                    with self.assertRaises(ValueError):
                        m.plan_action(report, action, target['key'], CHECKS)

    def test_server_clusterset_names_are_json_encoded_without_code_interpolation(self):
        for scenario, action in (('ic-8.4-clusterset-primary', 'set_primary_cluster:drcluster'),
                                 ('ic-8.4-clusterset-invalidated', 'rejoin_cluster:drcluster'),
                                 ('ic-8.4-clusterset-replica', 'force_primary_cluster:mfcluster')):
            with self.subTest(action=action):
                report = action_report(scenario, action)
                key = local(report)['key']
                self.assertIn(action, offered(report, key))
                base, old_name = action.split(':', 1)
                name = old_name + '\n"\\</script>\u2028'
                next(c for c in report['clusterset']['clusters'] if c['name'] == old_name)['name'] = name
                if report['clusterset']['local_cluster'] == old_name:
                    report['clusterset']['local_cluster'] = name
                report._clusterset_groups[name] = report._clusterset_groups.pop(old_name)
                action = base + ':' + name
                self.assertIn(action, offered(report, key))
                plan = m.plan_action(report, action, key, CHECKS)
                self.assertEqual(len(plan['statements'][0].splitlines()), 1)
                self.assertIn(m._py(name), plan['statements'][0])
                self.assertNotIn('</script>', plan['statements'][0])

    def test_innodb_cluster_mode_switch(self):
        report = action_report('ic-8.4-healthy')
        self.assertIn('switch_to_multi_primary', offered(report, local(report)['key']))
        for x in report['members']:
            if not x['local']:
                self.assertNotIn('switch_to_multi_primary', offered(report, x['key']))
        multi = action_report('ic-8.4-healthy')
        multi['cluster']['topology'] = 'multi_primary'
        self.assertIn('switch_to_single_primary', offered(multi, local(multi)['key']))

    def test_no_mode_switch_unless_every_member_is_online(self):
        report = action_report('ic-8.4-member-offline')
        self.assertNotIn('switch_to_multi_primary', offered(report, local(report)['key']),
                         'MySQL Shell refuses unless every member is ONLINE')
        degraded = action_report('ic-8.4-degraded')
        self.assertFalse(any(a.startswith('switch_to') for x in degraded['members']
                             for a in offered(degraded, x['key'])))

    def test_no_mode_switch_with_an_error_or_offline_group_member(self):
        healthy = action_report('ic-8.4-healthy')
        for state in ('ERROR', 'OFFLINE'):
            for topology in ('single_primary', 'multi_primary'):
                with self.subTest(state=state, topology=topology):
                    report = json.loads(json.dumps(healthy))
                    report['cluster']['topology'] = topology
                    next(x for x in report['members'] if not x['local'])['state'] = state
                    target = local(report)
                    self.assertEqual(target['state'], 'ONLINE')
                    ids = offered(report, target['key'])
                    for action in ('switch_to_multi_primary', 'switch_to_single_primary'):
                        self.assertNotIn(action, ids)
                        with self.assertRaises(ValueError):
                            m.plan_action(report, action, target['key'], CHECKS)

    def test_no_mode_switch_in_a_clusterset(self):
        for name in ('ic-8.4-clusterset-primary', 'ic-8.4-clusterset-replica'):
            report = action_report(name)
            self.assertFalse([a for a in offered(report, local(report)['key']) if a.startswith('switch_to')], name)

    def test_rejoin_on_a_missing_member_only(self):
        report = action_report('ic-8.4-member-offline')
        target = missing(report)
        self.assertEqual(offered(report, target['key']), ['rejoin_instance'])
        self.assertEqual(offered(report, target['key'], None), [], 'needs MySQL Shell')
        for x in report['members']:
            if x is not target:
                self.assertNotIn('rejoin_instance', offered(report, x['key']))

    def test_rejoin_needs_metadata_2_and_exact_clusterset_ok(self):
        for version in (None, '0.0.0', '1.0.1', '2.0.0', '2.2.0'):
            with self.subTest(metadata=version):
                report = action_report('ic-8.4-member-offline')
                report['metadata']['schema_version'] = version
                action = next(a for a in m.available_actions(report, missing(report)['key'], CHECKS)
                              if a['id'] == 'rejoin_instance')
                self.assertEqual(action['enabled'], version in ('2.0.0', '2.2.0'))
                if not action['enabled']:
                    self.assertIn('metadata 2.0.0', action['why_not'])
                    with self.assertRaisesRegex(m.ActionUnavailable, 'metadata 2.0.0'):
                        m.plan_action(report, 'rejoin_instance', missing(report)['key'], CHECKS)
        for status in ('OK', 'OK_NOT_REPLICATING', 'OK_NOT_CONSISTENT', 'OK_MISCONFIGURED', 'NOT_OK',
                       'UNKNOWN', 'INVALIDATED', None):
            with self.subTest(status=status):
                report = action_report('ic-8.4-member-offline')
                report['clusterset'] = {'global_status': status, 'invalidated': False}
                action = next(a for a in m.available_actions(report, missing(report)['key'], CHECKS)
                              if a['id'] == 'rejoin_instance')
                self.assertEqual(action['enabled'], status == 'OK')
                if status != 'OK':
                    self.assertIn(status or 'could not be verified', action['why_not'])
                    with self.assertRaisesRegex(m.ActionUnavailable, 'ClusterSet status'):
                        m.plan_action(report, 'rejoin_instance', missing(report)['key'], CHECKS)

    def test_no_rejoin_from_a_member_that_is_not_online_or_has_no_address(self):
        report = action_report('ic-8.4-member-offline')
        local(report)['state'] = 'RECOVERING'
        self.assertEqual(offered(report, missing(report)['key']), [])
        report = action_report('ic-8.4-member-offline')
        missing(report)['address'] = "mf-ic-3'); dba.dropMetadataSchema(); ('"
        self.assertEqual(offered(report, missing(report)['key']), [])

    def test_clusterset_actions(self):
        primary = action_report('ic-8.4-clusterset-primary')
        self.assertIn('set_primary_cluster:drcluster', offered(primary, local(primary)['key']))
        self.assertNotIn('force_primary_cluster', offered(primary, local(primary)['key']))
        replica = action_report('ic-8.4-clusterset-replica')
        ids = offered(replica, local(replica)['key'])
        self.assertIn('set_primary_cluster:mfcluster', ids)
        self.assertNotIn('force_primary_cluster:mfcluster', ids, 'a reachable primary prevents failover')
        clusterset_reads(replica, primary_unreachable=True)
        self.assertIn('force_primary_cluster:mfcluster', offered(replica, local(replica)['key']))
        self.assertNotIn('set_primary_cluster:maincluster', ids, 'already the primary cluster')
        invalidated = action_report('ic-8.4-clusterset-invalidated')
        ids = offered(invalidated, local(invalidated)['key'])
        self.assertIn('rejoin_cluster:drcluster', ids)
        self.assertNotIn('set_primary_cluster:drcluster', ids, 'an invalidated cluster is rejoined first')
        mine = action_report('ic-8.4-clusterset-local-invalidated')
        ids = offered(mine, local(mine)['key'])
        self.assertEqual([a for a in ids if a.startswith(('set_primary', 'force'))], [])
        self.assertIn('rejoin_cluster:mfcluster', ids)

    def test_clusterset_actions_only_on_the_connected_member(self):
        report = action_report('ic-8.4-clusterset-primary')
        for x in report['members']:
            if not x['local']:
                self.assertFalse([a for a in offered(report, x['key']) if ':' in a])

    def test_switchover_in_a_replica_cluster_needs_mysql_shell(self):
        report = action_report('ic-8.4-clusterset-replica')
        secondary = next(x for x in report['members'] if x['role'] == 'SECONDARY')
        self.assertNotIn('switchover', offered(report, secondary['key'], None),
                         'the UDF refuses while the clusterset_replication channel runs')
        self.assertIn('switchover', offered(report, secondary['key']))
        primary = action_report('ic-8.4-clusterset-primary')
        secondary = next(x for x in primary['members'] if x['role'] == 'SECONDARY')
        self.assertIn('switchover', offered(primary, secondary['key'], None), 'the primary cluster has no channel')

    def test_workspace_reports_match_the_schema(self):
        from test_chart_data import validate
        schema = json.loads((Path(__file__).resolve().parent.parent / 'docs' / 'schemas' / 'cluster-1.0.json')
                            .read_text(encoding='utf-8'))
        for name in F.ALL:
            validate(m.with_actions(action_report(name), shell=SHELL), schema)


class TestPlans(unittest.TestCase):
    def test_mode_switch_runs_mysql_shell(self):
        report = action_report('ic-8.4-healthy')
        plan = m.plan_action(report, 'switch_to_multi_primary', local(report)['key'], CHECKS)
        self.assertEqual(plan['statements'], ['myflames_cluster.switch_to_multi_primary_mode()' + SHELL_TAG])
        self.assertEqual((plan['via'], plan['typed_guard'], plan['timeout_s']), ('mysqlsh', 'mfcluster',
                                                                                 m.SHELL_TIMEOUT))
        self.assertEqual(plan['expect']['shell'], SHELL['path'])
        self.assertIn('auto_increment', plan['description'])
        self.assertEqual(plan['undo'],
                         'In MySQL Shell Python mode (\\py): dba.get_cluster().switch_to_single_primary_mode()')
        self.assertIn('MySQL Shell 8.4.6', dict(plan['facts'])['Runs with'])
        multi = action_report('ic-8.4-healthy')
        multi['cluster']['topology'] = 'multi_primary'
        single_plan = m.plan_action(multi, 'switch_to_single_primary', local(multi)['key'], CHECKS)
        self.assertEqual(single_plan['undo'],
                         'In MySQL Shell Python mode (\\py): dba.get_cluster().switch_to_multi_primary_mode()')
        with self.assertRaises(ValueError):
            m.plan_action(report, 'switch_to_multi_primary', local(report)['key'])

    def test_rejoin_names_the_instance(self):
        report = action_report('ic-8.4-member-offline')
        target = missing(report)
        plan = m.plan_action(report, 'rejoin_instance', target['key'], CHECKS)
        self.assertEqual(plan['statements'],
                         ['myflames_cluster.rejoin_instance("%s", {"recoveryMethod": "incremental"})'
                          % target['address'] + SHELL_TAG])
        self.assertEqual(plan['typed_guard'], target['name'])
        self.assertEqual(plan['expect']['missing'], [target['key']])
        self.assertIn('incremental recovery from a donor', plan['description'])
        self.assertNotIn('clone', plan['description'])
        warnings = ' '.join(plan['warnings'])
        self.assertIn("no longer in any member's binary logs", warnings)
        self.assertIn('MySQL Shell refuses and nothing changes', warnings)
        self.assertIn(
            'Run dba.get_cluster().rejoin_instance("%s", {"recoveryMethod": "clone"}) '
            'in MySQL Shell Python mode (\\py)' % target['address'],
            warnings)
        self.assertEqual(
            plan['undo'],
            'In MySQL Shell Python mode (\\py): dba.get_cluster().remove_instance("%s"), '
            'or STOP GROUP_REPLICATION on it.' % target['address'])
        self.assertNotIn('clone', ' '.join(plan['checks']))
        self.assertNotIn('clone', next(a for a in m.available_actions(report, target['key'], CHECKS)
                                        if a['id'] == 'rejoin_instance')['description'])

    def test_action_checks_records_ssh_only_for_shell_actions(self):
        report = action_report('ic-8.4-healthy')
        grants = {'checked': True, 'account': 'mf_admin@localhost', 'grants': F.ADMIN_GRANTS}
        expected_grants = m._grant_model(report, grants)
        with mock.patch.object(cluster_shell, 'find_shell', return_value=SHELL):
            for host in (None, '', 'bastion.example'):
                conn = type('Conn', (), {'ssh_host': host})()
                with mock.patch.object(dbops, 'read_grants', return_value=grants) as read_grants:
                    self.assertEqual(m.action_checks(conn, report, 'switch_to_multi_primary'),
                                     dict(CHECKS, ssh=bool(host), grants=expected_grants))
                    read_grants.assert_called_once_with(conn, m.CLUSTER_TAG)
                    read_grants.reset_mock()
                    self.assertEqual(m.action_checks(conn, report, 'switchover'), {'grants': expected_grants})
                    read_grants.assert_called_once_with(conn, m.CLUSTER_TAG)
            with mock.patch.object(dbops, 'read_grants', return_value=grants):
                self.assertEqual(m.action_checks(object(), report, 'switch_to_multi_primary'),
                                 dict(CHECKS, ssh=False, grants=expected_grants))
            replica = action_report('ic-8.4-clusterset-replica')
            conn = type('Conn', (), {'ssh_host': 'bastion.example'})()
            with mock.patch.object(dbops, 'read_grants', return_value=grants):
                self.assertEqual(m.action_checks(conn, replica, 'switchover'),
                                 dict(CHECKS, ssh=True, grants=expected_grants))

    def test_action_checks_reads_fresh_grants_on_the_sending_connection(self):
        from test_cluster_privileges import GrantsClient, statement
        source = GrantsClient(grants=[statement(['GROUP_REPLICATION_ADMIN'])])
        report = m.with_actions(m.read_status(source))
        self.assertTrue(next(a for a in report['actions'] if a['id'] == 'switch_to_multi_primary')['enabled'])
        sender = GrantsClient(account='sender@%')
        checks = m.action_checks(sender, report, 'switch_to_multi_primary')
        with self.assertRaises(m.ActionUnavailable) as raised:
            m.plan_action(report, 'switch_to_multi_primary', checks=checks)
        self.assertEqual(str(raised.exception),
                         'Needs GROUP_REPLICATION_ADMIN or SUPER. '
                         'Run the statement below as an administrator, then Refresh. '
                         'GRANT GROUP_REPLICATION_ADMIN ON *.* TO `sender`@`%`;')
        sender.grants = [statement(['GROUP_REPLICATION_ADMIN'])]
        checks = m.action_checks(sender, report, 'switch_to_multi_primary')
        self.assertEqual(m.plan_action(report, 'switch_to_multi_primary', checks=checks)['statements'],
                         [TAG + 'SELECT group_replication_switch_to_multi_primary_mode();'])
        self.assertEqual(sum('SHOW GRANTS' in sql for sql in source.reads), 1)
        self.assertEqual(sum('SHOW GRANTS' in sql for sql in sender.reads), 2)

    def test_runtime_only_shell_actions_do_not_read_grants(self):
        cases = (('ic-8.4-member-offline', 'rejoin_instance'),
                 ('ic-8.4-clusterset-primary', 'set_primary_cluster:drcluster'),
                 ('ic-8.4-clusterset-replica', 'force_primary_cluster'),
                 ('ic-8.4-clusterset-invalidated', 'rejoin_cluster:drcluster'))
        for scenario, aid in cases:
            with self.subTest(action=aid):
                conn = F.conn(scenario)
                report = clusterset_reads(m.read_status(conn), primary_unreachable=aid.startswith('force_primary_cluster'))
                target = missing(report)['key'] if aid == 'rejoin_instance' else None
                with mock.patch.object(dbops, 'read_grants', side_effect=AssertionError('no grants read needed')), \
                        mock.patch.object(cluster_shell, 'find_shell', return_value=SHELL):
                    checks = m.action_checks(conn, report, aid)
                    self.assertEqual(checks, dict(CHECKS, ssh=False, grants=None))
                    plan = m.plan_action(report, aid, target, checks)
                    self.assertEqual(plan['via'], 'mysqlsh')
                    self.assertIn('MySQL Shell checks the privileges it needs when it runs.', plan['warnings'])
                    self.assertFalse(any('Privileges could not be read' in warning for warning in plan['warnings']))

    def test_clusterset_plans(self):
        primary = action_report('ic-8.4-clusterset-primary')
        key = local(primary)['key']
        plan = m.plan_action(primary, 'set_primary_cluster:drcluster', key, CHECKS)
        self.assertEqual(plan['statements'], ['myflames_cluster_set.set_primary_cluster("drcluster")' + SHELL_TAG])
        self.assertIsNone(plan['typed_guard'])
        self.assertEqual(plan['undo'],
                         'In MySQL Shell Python mode (\\py): dba.get_cluster_set().set_primary_cluster("mfcluster")')
        self.assertEqual(plan['expect']['clusterset'], [['mfcluster', 'PRIMARY', False],
                                                        ['drcluster', 'REPLICA', False]])
        replica = action_report('ic-8.4-clusterset-replica', 'force_primary_cluster')
        force = m.plan_action(replica, 'force_primary_cluster', local(replica)['key'], CHECKS)
        self.assertEqual(force['statements'], ['myflames_cluster_set.force_primary_cluster("mfcluster")' + SHELL_TAG])
        self.assertIn('Cannot be undone', force['undo'])
        self.assertTrue(any('replicated copy' in w for w in force['warnings']))
        invalidated = action_report('ic-8.4-clusterset-invalidated')
        rejoin = m.plan_action(invalidated, 'rejoin_cluster:drcluster', local(invalidated)['key'], CHECKS)
        self.assertEqual(rejoin['statements'], ['myflames_cluster_set.rejoin_cluster("drcluster")' + SHELL_TAG])
        with self.assertRaises(ValueError):
            m.plan_action(primary, 'set_primary_cluster:mfcluster', key, CHECKS)
        with self.assertRaises(ValueError):
            m.plan_action(primary, 'rejoin_cluster:drcluster', key, CHECKS)

    def test_replica_cluster_switchover_uses_set_primary_instance(self):
        report = action_report('ic-8.4-clusterset-replica')
        secondary = next(x for x in report['members'] if x['role'] == 'SECONDARY')
        primary = next(x for x in report['members'] if x['role'] == 'PRIMARY')
        plan = m.plan_action(report, 'switchover', secondary['key'], CHECKS)
        self.assertEqual(plan['statements'],
                         ['myflames_cluster.set_primary_instance("%s")' % secondary['address'] + SHELL_TAG])
        self.assertEqual(plan['via'], 'mysqlsh')
        self.assertEqual(
            plan['undo'],
            'In MySQL Shell Python mode (\\py), dba.get_cluster().set_primary_instance("%s") '
            'makes %s the primary again.' % (primary['address'], primary['name']))
        plain = action_report('ic-8.4-healthy')
        target = next(x for x in plain['members'] if x['role'] == 'SECONDARY' and x['state'] == 'ONLINE')
        self.assertNotIn('via', m.plan_action(plain, 'switchover', target['key'], CHECKS),
                         'outside a replica cluster the UDF still does it')

    def test_every_shell_statement_is_one_line_and_risky(self):
        from myflames import reviewed_writes
        cases = (('ic-8.4-healthy', 'switch_to_multi_primary', None), ('ic-8.4-member-offline', 'rejoin_instance',
                                                                      'missing'),
                 ('ic-8.4-clusterset-primary', 'set_primary_cluster:drcluster', None),
                 ('ic-8.4-clusterset-replica', 'force_primary_cluster', None))
        for name, action, who in cases:
            report = action_report(name, action)
            key = missing(report)['key'] if who else local(report)['key']
            plan = m.plan_action(report, action, key, CHECKS)
            reviewed_writes.check_reviewed(plan)
            self.assertEqual(dbops.decide(reviewed_writes.worst_kind(plan['statements']), 'development')['action'],
                             'confirm', name)


class TestClusterSetBuilders(unittest.TestCase):
    """Run generated Python scripts, including names supplied by server metadata."""

    def calls(self, name):
        old, current = (8, 0, 27), (9, 7, 0)
        tags = {'label': name, '__proto__': {'owned': True}, 'nested': {'line': name}}
        return [
            (m._shell_set_primary_cluster(name, {}, old), 'set_primary_cluster', [name]),
            (m._shell_set_primary_cluster(name, {'timeout': 17, 'invalidateReplicaClusters': [name]}, old),
             'set_primary_cluster', [name, {'timeout': 17, 'invalidateReplicaClusters': [name]}]),
            (m._shell_force_primary_cluster(name, {'timeout': 19}, (8, 0, 32)),
             'force_primary_cluster', [name, {'timeout': 19}]),
            (m._shell_rejoin_cluster(name, old), 'rejoin_cluster', [name]),
            (m._shell_repair_cluster(name, old), 'rejoin_cluster', [name]),
            (m._shell_remove_cluster(name, {}, old), 'remove_cluster', [name]),
            (m._shell_remove_cluster(name, {'dissolve': False, 'timeout': 23}, current),
             'remove_cluster', [name, {'dissolve': False, 'timeout': 23}]),
            (m._shell_set_routing_option(None, 'target_cluster', name, old),
             'set_routing_option', ['target_cluster', name]),
            (m._shell_set_routing_option(name, 'invalidated_cluster_policy', 'accept_ro', old),
             'set_routing_option', [name, 'invalidated_cluster_policy', 'accept_ro']),
            (m._shell_set_routing_option(name, 'tags', tags, current),
             'set_routing_option', [name, 'tags', tags]),
            (m._shell_create_replica_cluster('db-4:3306', 'new_replica',
                                            {'recoveryMethod': 'incremental', 'recoveryProgress': 1}, old),
             'create_replica_cluster', ['db-4:3306', 'new_replica',
                                        {'recoveryMethod': 'incremental', 'recoveryProgress': 1}]),
            (m._shell_dissolve_clusterset({'timeout': 29}, current), 'dissolve', [{'timeout': 29}]),
            (m._shell_check_clusterset(old), 'status', [{'extended': 1}]),
        ]

    def test_every_call_is_one_line_json_escaped_and_never_a_dry_run(self):
        hostile = 'cluster "quote"\'\\path\n</script>\u2028\x00${1+1}%s%(x)s"""\'\'\') # injected'
        calls = self.calls(hostile)
        for statement, method, _ in calls:
            if method == 'status':
                self.assertTrue(statement.startswith('print(__import__("json").dumps(myflames_cluster_set.status('), statement)
            else:
                self.assertTrue(statement.startswith('myflames_cluster_set.' + method + '('), statement)
            self.assertTrue(statement.endswith(')'), statement)
            self.assertNotIn('\n', statement)
            self.assertNotIn('\r', statement)
            self.assertNotIn('\x00', statement)
            self.assertNotIn('\u2028', statement)
            self.assertNotIn('</script>', statement)
            self.assertNotIn('dryRun', statement)
            compile(statement, '<string>', 'exec')
        # Exercise a Shell 8.0.32-style mapping wrapper (not a dict subclass) as well.
        harness = '''
import json, sys
calls, printed = [], []
class LegacyDict(object):
    def __init__(self, data): self._d = data
    def items(self): return self._d.items()
class Proxy(object):
    def __getattr__(self, method):
        def fn(*args):
            calls.append([method, list(args)])
            return LegacyDict({"status": "HEALTHY", "nested": LegacyDict({"ok": True})}) if method == "status" else None
        return fn
env = {"myflames_cluster_set": Proxy(), "print": lambda value: printed.append(value)}
exec(compile(sys.stdin.read(), "<string>", "exec"), env)
sys.stdout.write(json.dumps({"calls": calls, "printed": printed}))
'''
        result = subprocess.run([sys.executable, '-c', harness], input='\n'.join(s for s, _, _ in calls).encode('utf-8'),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8'))
        observed = json.loads(result.stdout.decode('utf-8'))
        self.assertEqual(observed['calls'], [[method, args] for _, method, args in calls])
        self.assertEqual([json.loads(item) for item in observed['printed']],
                         [{'status': 'HEALTHY', 'nested': {'ok': True}}])

    def test_hostile_names_produce_valid_python_and_reach_calls_byte_exact(self):
        import warnings
        hostile_names = [
            'plain"double\'single\\backslash',
            'sep\u2028and\u2029and\x00nul\nnewline\rcr',
            '${1+1} `1+1` %s %(x)s {__import__("os").getcwd()}',
            'triple"""quotes\'\'\'end</script>__proto__',
            'emoji-\U0001f525-and-unicode-\u00e9',
        ]
        for hostile in hostile_names:
            with self.subTest(hostile=hostile):
                calls = self.calls(hostile)
                identity = {
                    'server_uuid': '11111111-2222-3333-4444-555555555555',
                    'adminapi': {
                        'kind': 'clusterset', 'name': hostile, 'view_id': '18446744073709551615',
                        'groups': {hostile: 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
                                   'replica': 'bbbbbbbb-cccc-dddd-eeee-ffffffffffff'},
                        'roles': {hostile: 'PRIMARY', 'replica': 'REPLICA'},
                        'invalidated': {hostile: False, 'replica': False},
                        'primary_cluster': hostile, 'metadata_addresses': ['primary:3306'],
                    },
                }
                guard = cluster_shell.target_session_guard(identity)
                self.assertEqual(len(guard), 1)
                self.assertNotIn('\n', guard[0])
                self.assertNotIn('\r', guard[0])
                self.assertNotIn('\x00', guard[0])
                self.assertNotIn('\u2028', guard[0])
                self.assertEqual(cluster_shell._clusterset_identity(guard[0], full=True)['adminapi']['name'], hostile)
                with warnings.catch_warnings():
                    warnings.simplefilter('error', SyntaxWarning)
                    compile(guard[0], '<string>', 'exec')
                    for statement, _, _ in calls:
                        compile(statement, '<string>', 'exec')
                received = []

                class Recorder(object):
                    def __getattr__(self, method):
                        def fn(*args):
                            received.append((method, list(args)))
                            return {'status': 'HEALTHY'} if method == 'status' else None
                        return fn

                env = {'myflames_cluster_set': Recorder(), 'print': lambda _v: None}
                for statement, _, _ in calls:
                    exec(compile(statement, '<string>', 'exec'), env)
                for (got_method, got_args), (_, want_method, want_args) in zip(received, calls):
                    self.assertEqual(got_method, want_method)
                    self.assertEqual(got_args, want_args)

    def test_method_and_option_gates_are_distinct_from_credential_floor(self):
        for builder in (lambda version: m._shell_set_primary_cluster('replica', {}, version),
                        lambda version: m._shell_force_primary_cluster('replica', {}, version),
                        lambda version: m._shell_rejoin_cluster('replica', version),
                        lambda version: m._shell_repair_cluster('replica', version),
                        lambda version: m._shell_remove_cluster('replica', {}, version),
                        lambda version: m._shell_create_replica_cluster('db:3306', 'replica',
                                                                        {'recoveryMethod': 'clone'}, version),
                        lambda version: m._shell_check_clusterset(version)):
            with self.assertRaises(ValueError):
                builder((8, 0, 26))
            self.assertTrue(builder((8, 0, 27)).endswith(')'))
        with self.assertRaises(ValueError):
            m._shell_force_primary_cluster('replica', {'timeout': 5}, (8, 0, 31))
        self.assertIn('timeout', m._shell_force_primary_cluster('replica', {'timeout': 5}, (8, 0, 32)))
        with self.assertRaises(ValueError):
            m._shell_remove_cluster('replica', {'dissolve': False}, (8, 4, 99))
        self.assertIn('False', m._shell_remove_cluster('replica', {'dissolve': False}, (9, 0, 0)))
        with self.assertRaises(ValueError):
            m._shell_dissolve_clusterset({}, (8, 4, 99))
        self.assertTrue(m._shell_dissolve_clusterset({}, (9, 0, 0)).startswith('myflames_cluster_set.dissolve('))

    def test_every_routing_option_version_boundary_and_clear(self):
        for option, value, below, at in (
                ('target_cluster', 'primary', (8, 0, 26), (8, 0, 27)),
                ('invalidated_cluster_policy', 'drop_all', (8, 0, 26), (8, 0, 27)),
                ('stats_updates_frequency', 7, (8, 0, 30), (8, 0, 31)),
                ('use_replica_primary_as_rw', True, (8, 0, 31), (8, 0, 32)),
                ('tags', {'department': 'sales'}, (8, 0, 34), (8, 1, 0)),
                ('read_only_targets', 'secondaries', (8, 0, 34), (8, 1, 0)),
                ('guideline', 'existing_guideline', (9, 1, 0), (9, 2, 0))):
            with self.subTest(option=option):
                with self.assertRaises(ValueError):
                    m._shell_set_routing_option('host::router', option, value, below)
                self.assertIn(m._py(option), m._shell_set_routing_option('host::router', option, value, at))
                self.assertIn('None', m._shell_set_routing_option('host::router', option, None, at))

    def test_no_dry_run_unknown_option_or_automatic_recovery_can_enter_a_call(self):
        for builder in (
                lambda opts: m._shell_set_primary_cluster('replica', opts, (9, 7, 0)),
                lambda opts: m._shell_force_primary_cluster('replica', opts, (9, 7, 0)),
                lambda opts: m._shell_remove_cluster('replica', opts, (9, 7, 0)),
                lambda opts: m._shell_dissolve_clusterset(opts, (9, 7, 0)),
                lambda opts: m._shell_create_replica_cluster('db:3306', 'new_replica',
                                                            dict({'recoveryMethod': 'clone'}, **opts), (9, 7, 0))):
            for option in ({'dryRun': True}, {'dryRun': False}, {'unknownOption': 1}):
                with self.subTest(option=option):
                    with self.assertRaises(ValueError):
                        builder(option)
        for method in ('auto', '', None):
            with self.assertRaises(ValueError):
                m._shell_create_replica_cluster('db:3306', 'new_replica', {'recoveryMethod': method}, (9, 7, 0))
        for method in ('clone', 'incremental'):
            statement = m._shell_create_replica_cluster('db:3306', 'new_replica',
                                                       {'recoveryMethod': method}, (8, 0, 27))
            self.assertIn('recoveryProgress', statement)


class TestEffects(unittest.TestCase):
    def test_clusterset_channel_is_copied_from_the_local_read(self):
        report = F.report('ic-8.4-clusterset-replica')
        after = m._after(report, {})
        self.assertEqual(after['cs_channel'], {'source': 'mf-main-1:3306', 'receiver_state': 'ON',
                                              'applier_state': 'ON'})
        report['clusterset']['channel']['receiver_state'] = 'OFF'
        report['clusterset']['channel']['applier_state'] = 'OFF'
        self.assertEqual(after['cs_channel']['receiver_state'], 'ON', 'the before read stays unchanged')
        self.assertEqual(after['cs_channel']['applier_state'], 'ON', 'the before read stays unchanged')

    def test_channel_row_appears_only_when_either_read_has_a_channel(self):
        report = F.report('ic-8.4-clusterset-primary')
        before = m._after(report, {})
        report['clusterset']['channel'] = {'source': 'mf-a:3306', 'receiver_state': 'ON'}
        after = m._after(report, {})
        for action in ('set_primary_cluster:drcluster', 'force_primary_cluster', 'rejoin_cluster:drcluster',
                       'switchover'):
            with self.subTest(action=action):
                plan = {'action': action}
                expected = ([['Primary', 'mf-ic-1:3306', 'mf-ic-1:3306']] if action == 'switchover' else
                            [['Primary cluster', 'mfcluster', 'mfcluster'], ['Invalidated', 'none', 'none']])
                self.assertEqual(m._effect(plan, before, before), expected)
                self.assertEqual(m._effect(plan, before, after),
                                 expected + [['ClusterSet channel', 'No channel in the view read here',
                                              'mf-a:3306 receiver ON']])
                self.assertEqual(m._effect(plan, after, before),
                                 expected + [['ClusterSet channel', 'mf-a:3306 receiver ON',
                                              'No channel in the view read here']])

    def test_channel_does_not_change_other_actions_effects(self):
        report = F.report('ic-8.4-clusterset-replica')
        with_channel = m._after(report, {})
        report['clusterset']['channel'] = None
        without_channel = m._after(report, {})
        for action in ('rejoin_instance', 'switch_to_multi_primary', 'stop_member'):
            with self.subTest(action=action):
                self.assertEqual(m._effect({'action': action}, with_channel, with_channel),
                                 m._effect({'action': action}, without_channel, without_channel))

    def test_missing_values_say_why_never_not_readable(self):
        """Every _effect path with missing before and after values names the
        cause; "Not readable" never appears."""
        no_primary = 'No member reported the PRIMARY role in the view read here'
        cases = [
            ({'action': 'switchover'}, {}, {},
             [['Primary', no_primary, no_primary]]),
            ({'action': 'set_primary_cluster:drcluster'}, {}, {},
             [['Primary cluster', 'No primary cluster in the view read here',
               'No primary cluster in the view read here'],
              ['Invalidated', 'none', 'none']]),
            ({'action': 'rejoin_instance'}, {}, {},
             [['The instance', 'Not in the view read before the action', 'Not in the view read after the action']]),
            ({'action': 'stop_member'}, {}, {},
             [['This member', 'Not in the view read before the action', 'The read after the action failed']]),
            ({'action': 'start_member'}, {'local': {'name': 'mf-ic-1:3306', 'state': 'OFFLINE'}}, {},
             [['mf-ic-1:3306', 'OFFLINE', 'The read after the action failed']]),
            ({'action': 'desync_node'}, {}, {},
             [['wsrep_desync', 'No value reported before the action', 'No value reported after the action'],
              ['State', 'No value reported before the action', 'No value reported after the action']]),
            ({'action': 'resync_node'}, {'desync': 'ON', 'local_state': 'Donor/Desynced'}, {},
             [['wsrep_desync', 'ON', 'No value reported after the action'],
              ['State', 'Donor/Desynced', 'No value reported after the action']]),
            ({'action': 'bootstrap_pc'}, {}, {},
             [['Component', 'Component status not reported', 'Component status not reported']]),
            ({'action': 'switch_to_single_primary'}, {}, {},
             [['Group mode', 'Mode not reported by the server', 'Mode not reported by the server']]),
            ({'action': 'switch_to_multi_primary'}, {'topology': 'single_primary'}, {},
             [['Group mode', 'single-primary', 'Mode not reported by the server']]),
        ]
        for plan, before, after, expected in cases:
            with self.subTest(action=plan['action']):
                rows = m._effect(plan, before, after)
                self.assertEqual(rows, expected)
                self.assertNotIn('Not readable', json.dumps(rows))


class TestErrorText(unittest.TestCase):
    @staticmethod
    def _tb(line, exc_line, extra_frames=()):
        parts = ['Traceback (most recent call last):', '  File "<string>", line %d, in <module>' % line]
        parts.extend(extra_frames)
        if exc_line is not None:
            parts.append(exc_line)
        return '\n'.join(parts) + '\n'

    def test_provenance_distinguishes_same_number_from_shell_and_server(self):
        for exc_line, source in (
                ('mysqlsh.Error: Shell Error (51317): ClusterSet.set_primary_cluster: refused', 'mysqlsh'),
                ('mysqlsh.DBError: MySQL Error (51317): ClusterSet.set_primary_cluster: refused', 'mysql')):
            with self.subTest(source=source):
                text = cluster_shell.error_text(self._tb(2, exc_line).replace('\n', '\r\n'))
                self.assertEqual(text.error_info, {'source': source, 'code': 51317,
                                                    'line': 2, 'stage': 'unknown'})
                self.assertTrue(text.startswith('ERROR 51317 at line 2:'))

    def test_embedded_shell_number_does_not_supply_error_provenance(self):
        for exception, source, code in (
                ('RuntimeError: ClusterSet.set_primary_cluster: server text Shell Error (51317)', 'unknown', None),
                ('mysqlsh.DBError: MySQL Error (1644): ClusterSet.set_primary_cluster: server text Shell Error (51317)',
                 'mysql', 1644),
                ('RuntimeError: ClusterSet.set_primary_cluster: MySQL Error 51317: server text', 'unknown', None),
                ('RuntimeError: ClusterSet.set_primary_cluster: unnumbered', 'unknown', None)):
            with self.subTest(exception=exception):
                text = cluster_shell.error_text(self._tb(2, exception))
                self.assertEqual(text.error_info, {'source': source, 'code': code,
                                                    'line': 2, 'stage': 'unknown'})

    def test_provenance_does_not_promote_embedded_or_nonadjacent_locations(self):
        for stderr, source, code, line in (
                ('mysqlsh.Error: Shell Error (51317): Failure File "<string>", line 1, in <module>',
                 'mysqlsh', 51317, None),
                ('mysqlsh.Error: Shell Error (51317): Earlier\nTraceback (most recent call last):\n'
                 '  File "<string>", line 2, in <module>\n\n', 'unknown', None, 2),
                ('mysqlsh.Error: Shell Error (51317): Earlier\n' +
                 self._tb(3, 'mysqlsh.DBError: MySQL Error (1644): Real failure'), 'mysql', 1644, 3),
                (self._tb(2, 'RuntimeError: Failure') +
                 'INFO: echo Shell Error (51317) File "<string>", line 1, in <module>', 'unknown', None, 2)):
            with self.subTest(stderr=stderr):
                text = cluster_shell.error_text(
                    stderr, self._tb(1, 'mysqlsh.Error: Shell Error (51317): Fake stdout'))
                self.assertEqual(text.error_info, {'source': source, 'code': code,
                                                    'line': line, 'stage': 'unknown'})

    def test_initial_server_connection_failure_keeps_its_provenance_and_stage(self):
        for raw in ("MySQL Error 1045 (28000): Access denied for user 'admin'\n",
                    "ERROR: MySQL Error 2003 (HY000): Can't connect to MySQL server on '127.0.0.1:1' (61)\n"):
            with self.subTest(raw=raw):
                text = cluster_shell.error_text(raw)
                expected_code = 1045 if '1045' in raw else 2003
                self.assertEqual(text.error_info, {'source': 'mysql', 'code': expected_code,
                                                    'line': None, 'stage': 'connection'})

    def test_live_force_primary_exception_takes_priority_over_noise(self):
        stderr = ("Cannot set LC_ALL to locale en_US.UTF-8: No such file or directory\n"
                  "Failing-over primary cluster of the clusterset to 'csb'\n"
                  "* Verifying primary cluster status\n"
                  "\x1b[31mERROR: \x1b[0mThe PRIMARY cluster 'csa' is still available and has quorum.\n"
                  "Traceback (most recent call last):\n"
                  '  File "<string>", line 2, in <module>\n'
                  "mysqlsh.Error: Shell Error (51615): ClusterSet.force_primary_cluster: "
                  "PRIMARY cluster 'csa' is still available\n")
        expected = ("ERROR 51615 at line 2: mysqlsh.Error: Shell Error (51615): "
                    "ClusterSet.force_primary_cluster: PRIMARY cluster 'csa' is still available")
        for locale_warning in (True, False):
            with self.subTest(locale_warning=locale_warning):
                output = stderr if locale_warning else stderr.split('\n', 1)[1]
                self.assertEqual(cluster_shell.error_text(output), expected)

    def test_coloured_runtime_error_without_a_number(self):
        stderr = ("\x1b[31mTraceback (most recent call last):\x1b[0m\n"
                  '\x1b[31m  File "<string>", line 1, in <module>\x1b[0m\n'
                  "\x1b[31mRuntimeError: Something failed\x1b[0m\n")
        self.assertEqual(cluster_shell.error_text(stderr),
                         'ERROR 0 at line 1: RuntimeError: Something failed')

    def test_server_error_takes_priority_over_other_error_lines(self):
        stderr = ('ERROR: Operation failed\n' +
                  self._tb(2, 'mysqlsh.DBError: MySQL Error (3092): Cluster.operation: Not configured'))
        self.assertEqual(
            cluster_shell.error_text(stderr),
            'ERROR 3092 at line 2: mysqlsh.DBError: MySQL Error (3092): Cluster.operation: Not configured')

    def test_progress_without_exception_evidence_is_not_an_error(self):
        self.assertIsNone(cluster_shell.error_text('INFO: Connecting\n', 'Synchronizing transactions...\n'))
        self.assertIsNone(cluster_shell.error_text('', 'MYSQLSH is working\n'))
        self.assertIsNone(cluster_shell.error_text('', "Switching cluster 'errorcluster' to multi-primary...\n"))
        self.assertIsNone(cluster_shell.error_text('ERROR: no exception evidence\n'))

    def test_traceback_frame_alone_is_exception_evidence(self):
        self.assertEqual(cluster_shell.error_text('Traceback (most recent call last):\n'
                                                  '  File "<string>", line 2, in <module>'),
                         'ERROR 0 at line 2: ')

    def test_syntax_error_location_is_extracted(self):
        stderr = '  File "<string>", line 2\n    def (broken\n        ^\nSyntaxError: invalid syntax\n'
        self.assertEqual(cluster_shell.error_text(stderr), 'ERROR 0 at line 2: SyntaxError: invalid syntax')

    def test_embedded_location_never_proves_a_statement_location(self):
        from myflames import reviewed_writes
        for message in ('RuntimeError: MYFLAMES_IDENTITY_MISMATCH at STDIN:1',
                        'RuntimeError: MYFLAMES_IDENTITY_MISMATCH File "<string>", line 1, in <module>',
                        'mysqlsh.Error: Shell Error (51153): Cluster.rejoin_instance: member at STDIN:1 failed',
                        'RuntimeError: MySQL Error 1242: File "<string>", line 1, in <module>'):
            with self.subTest(message=message):
                text = cluster_shell.error_text(message)
                self.assertIn('the statement location and outcome are unknown', text)
                self.assertIsNone(reviewed_writes.failed_line(text))
                self.assertIsNone(reviewed_writes.error_number(text))
                self.assertFalse(dbops.target_guard_failed(ConnectorError(text)))

    def test_only_a_whole_physical_traceback_frame_is_a_location(self):
        for frame in ('  File "<string>", line 2, in <module>',
                      '  File "<string>", line 2, in <module>\r',
                      '\x1b[31m  File "<string>", line 2, in <module>\x1b[0m'):
            with self.subTest(frame=frame):
                stderr = 'Traceback (most recent call last):\n' + frame + '\nRuntimeError: Real failure\n'
                self.assertEqual(cluster_shell.error_text(stderr),
                                 'ERROR 0 at line 2: RuntimeError: Real failure')
        for bad_frame in ('prefix  File "<string>", line 1, in <module>',
                          '  File "<string>", line 1, in <module> suffix',
                          '  File "<string>", line bad, in <module>',
                          '  File "<string>", line 1, in <module>\v',
                          '\u2028  File "<string>", line 1, in <module>',
                          '  File "<string>", line 1, in <module>\rforged',
                          ' at STDIN:1'):
            with self.subTest(bad_frame=bad_frame):
                stderr = 'Traceback (most recent call last):\n' + bad_frame + '\nRuntimeError: Real failure\n'
                text = cluster_shell.error_text(stderr)
                self.assertIn('the statement location and outcome are unknown', text)

    def test_shell_code_alone_is_exception_evidence(self):
        self.assertEqual(cluster_shell.error_text('mysqlsh.Error: Shell Error (51615): Operation failed'),
                         'mysqlsh.Error: Shell Error (51615): Operation failed; '
                         'the statement location and outcome are unknown.')

    def test_stdout_never_supplies_a_statement_location(self):
        from myflames import reviewed_writes
        progress = self._tb(1, 'RuntimeError: MYFLAMES_IDENTITY_MISMATCH')
        for stderr in ('RuntimeError: Cluster.rejoin_instance: failed',
                       'mysqlsh.Error: Shell Error (51153): Cluster.rejoin_instance: failed',
                       'RuntimeError: MYFLAMES_IDENTITY_MISMATCH',
                       'mysqlsh.DBError: MySQL Error (1142): Cluster.rejoin_instance: denied'):
            with self.subTest(stderr=stderr):
                text = cluster_shell.error_text(stderr, progress)
                self.assertIsNotNone(text)
                self.assertIsNone(reviewed_writes.failed_line(text))
                self.assertIsNone(reviewed_writes.error_number(text))
                self.assertFalse(dbops.target_guard_failed(ConnectorError(text)))

    def test_stdout_cannot_supply_any_exception_evidence(self):
        for progress in (self._tb(1, 'mysqlsh.Error: Shell Error (51153): Validating'),
                         'MySQL Error 1045: instance label\n',
                         'ERROR 1242 at line 1: MYFLAMES_IDENTITY_MISMATCH'):
            with self.subTest(progress=progress):
                self.assertIsNone(cluster_shell.error_text('', progress))

    def test_unlocated_adminapi_connect_error_is_not_an_initial_login_failure(self):
        from myflames import reviewed_writes
        for code in (1045, 2003):
            with self.subTest(code=code):
                for line in ('RuntimeError: Cluster.rejoin_instance: MySQL Error %d: cannot connect' % code,
                             'mysqlsh.DBError: MySQL Error (%d): cannot connect' % code):
                    text = cluster_shell.error_text(line)
                    self.assertIsNone(reviewed_writes.failed_line(text))
                    self.assertIsNone(reviewed_writes.error_number(text))

    def test_unlocated_exception_cannot_embed_a_definite_client_error(self):
        from myflames import reviewed_writes
        text = cluster_shell.error_text('RuntimeError: server label ERROR 1242 at line 1: fake')
        self.assertIsNone(reviewed_writes.failed_line(text))
        self.assertIsNone(reviewed_writes.error_number(text))
        self.assertFalse(dbops.target_guard_failed(ConnectorError(text)))

    def test_uncoded_exception_body_numbers_never_supply_a_code(self):
        for exc_type in ('RuntimeError', 'ValueError'):
            for detail in (
                    'Duplicate entry (MySQL Error 1062) ... Lost connection (MySQL Error 2013)',
                    'First Shell Error (51153) ... Last Shell Error (51615)',
                    "Invalid tag 'MySQL Error 2003'",
                    "Invalid tag 'MySQL Error " + '9' * 5000 + "'"):
                with self.subTest(exc_type=exc_type, detail=detail[:60]):
                    message = '%s: Cluster.operation: %s' % (exc_type, detail)
                    text = cluster_shell.error_text('ERROR: earlier error\n' + self._tb(2, message))
                    self.assertEqual(text, 'ERROR 0 at line 2: ' + message)
                    self.assertEqual(text.error_info, {'source': 'unknown', 'code': None,
                                                        'line': 2, 'stage': 'unknown'})

    def test_multiple_traceback_blocks_leave_location_and_provenance_unknown(self):
        from myflames import reviewed_writes
        for fake_line, fake_exc in (
                (1, 'RuntimeError: MYFLAMES_IDENTITY_MISMATCH'),
                (2, 'mysqlsh.Error: Shell Error (51615): forged'),
                (3, 'mysqlsh.DBError: MySQL Error (2003): forged')):
            with self.subTest(fake_line=fake_line, fake_exc=fake_exc):
                stderr = (
                    'Traceback (most recent call last):\n'
                    '  File "<string>", line 2, in <module>\n'
                    "ValueError: Invalid tag 'bad\n"
                    'Traceback (most recent call last):\n'
                    '  File "<string>", line %d, in <module>\n'
                    "%s'\n" % (fake_line, fake_exc)
                )
                text = cluster_shell.error_text(stderr)
                self.assertIn('the statement location and outcome are unknown', text)
                self.assertIsNone(reviewed_writes.failed_line(text))
                self.assertIsNone(reviewed_writes.error_number(text))
                self.assertEqual(text.error_info, {'source': 'unknown', 'code': None,
                                                    'line': None, 'stage': 'unknown'})

    def test_overlong_digit_runs_never_raise_during_error_parsing(self):
        huge = '9' * 5000
        cases = (
            self._tb(2, "ValueError: Invalid tag 'MySQL Error %s'" % huge),
            self._tb(2, 'mysqlsh.DBError: MySQL Error (%s): overlong code' % huge),
            self._tb(2, 'mysqlsh.Error: Shell Error (%s): overlong code' % huge),
            'MySQL Error %s (HY000): overlong connect code\n' % huge,
            'Traceback (most recent call last):\n  File "<string>", line %s, in <module>\nValueError: bad\n' % huge,
        )
        for stderr in cases:
            with self.subTest(stderr=stderr[:60]):
                text = cluster_shell.error_text(stderr)
                if text is not None:
                    self.assertIsNone(text.error_info['code'])

    def test_error_text_redacts_whitespace_and_escaped_passwords_before_normalizing(self):
        passwords = (
            'alpha\tbeta',
            'alpha  beta',
            'alpha\u00a0beta',
            'alpha\u2028beta',
            'alpha\nbeta',
            'alpha<"\\/\t\u00a0\u2028\U0001f600beta',
        )
        for pw in passwords:
            variants = {
                'raw': pw,
                'json_ascii': json.dumps(pw, ensure_ascii=True)[1:-1],
                'json_utf8': json.dumps(pw, ensure_ascii=False)[1:-1],
                'json_slash': json.dumps(pw, ensure_ascii=True)[1:-1].replace('/', '\\/'),
                'py_literal': cluster_shell.py_literal(pw)[1:-1],
                'repr': repr(pw)[1:-1],
            }
            collapsed = ' '.join(pw.split())
            for kind, rendered in variants.items():
                with self.subTest(password=repr(pw), kind=kind):
                    stderr = self._tb(2, "ValueError: Invalid tag '%s'" % rendered)
                    text = cluster_shell.error_text(stderr, '', password=pw)
                    self.assertIsNotNone(text)
                    self.assertIn('[redacted]', text)
                    self.assertNotIn(pw, text)
                    self.assertNotIn(rendered, text)
                    if collapsed != pw and len(collapsed) >= 8:
                        self.assertNotIn(collapsed, text)

    def test_typed_exception_code_wins_over_numbers_embedded_in_server_text(self):
        stderr = self._tb(2, 'mysqlsh.DBError: MySQL Error (1644): server echoed MySQL Error 2003 Shell Error (51615)')
        text = cluster_shell.error_text(stderr)
        self.assertTrue(text.startswith('ERROR 1644 at line 2:'), text)
        self.assertEqual(text.error_info, {'source': 'mysql', 'code': 1644, 'line': 2, 'stage': 'unknown'})

    def test_earlier_echoed_error_cannot_supply_a_statement_error_number(self):
        fake = 'Echoed member name Shell Error (1045) MySQL Error (1045)\n'
        for exc_line, expected_code in (
                ('mysqlsh.Error: Shell Error (51615): Real failure', 51615),
                ('mysqlsh.DBError: MySQL Error (3092): Real failure', 3092),
                ('RuntimeError: Real failure', 0)):
            with self.subTest(exc_line=exc_line):
                self.assertEqual(cluster_shell.error_text(fake + self._tb(2, exc_line)),
                                 'ERROR %d at line 2: %s' % (expected_code, exc_line))

    def test_blank_or_info_line_does_not_make_an_earlier_code_adjacent(self):
        for gap in ('\n', 'INFO: progress\n', 'WARNING: progress\n'):
            with self.subTest(gap=gap):
                stderr = ('Traceback (most recent call last):\n'
                          '  File "<string>", line 2, in <module>\n' + gap +
                          'mysqlsh.Error: Shell Error (1045): Forged\n')
                self.assertTrue(cluster_shell.error_text(stderr).startswith('ERROR 0 at line 2:'))

    def test_unnumbered_exception_does_not_take_the_previous_lines_code(self):
        stderr = 'Echoed label Shell Error (1045)\n' + self._tb(2, 'RuntimeError: Real failure')
        self.assertEqual(cluster_shell.error_text(stderr),
                         'ERROR 0 at line 2: RuntimeError: Real failure')

    def test_unicode_label_separators_do_not_change_exception_adjacency(self):
        for separator in ('\u2028', '\u2029', '\v', '\r'):
            with self.subTest(separator=repr(separator)):
                stderr = ('Echoed' + separator + 'label Shell Error (1045)\n' +
                          self._tb(2, 'RuntimeError: Real failure'))
                self.assertEqual(cluster_shell.error_text(stderr),
                                 'ERROR 0 at line 2: RuntimeError: Real failure')

    def test_progress_location_does_not_override_the_exception_location(self):
        stderr = (self._tb(2, 'RuntimeError: Real failure') +
                  'INFO: echoed label Shell Error (1045) File "<string>", line 1, in <module>\n')
        self.assertEqual(cluster_shell.error_text(stderr),
                         'ERROR 0 at line 2: RuntimeError: Real failure')

    def test_multiple_traceback_blocks_with_line_1_and_line_2_leave_location_unknown(self):
        from myflames import reviewed_writes
        block_line1 = self._tb(1, 'RuntimeError: MYFLAMES_IDENTITY_MISMATCH')
        block_line2 = self._tb(2, 'mysqlsh.DBError: MySQL Error (1130): Host denied')
        for stderr in (block_line1 + block_line2, block_line2 + block_line1):
            with self.subTest(order='line1-first' if stderr.startswith(block_line1) else 'line2-first'):
                text = cluster_shell.error_text(stderr)
                self.assertIn('the statement location and outcome are unknown', text)
                self.assertIsNone(reviewed_writes.failed_line(text))
                self.assertIsNone(reviewed_writes.error_number(text))
                self.assertEqual(text.error_info, {'source': 'unknown', 'code': None,
                                                    'line': None, 'stage': 'unknown'})
                self.assertFalse(cluster_shell._is_guard_mismatch(stderr))

    def test_statement_exception_with_a_shell_number(self):
        text = cluster_shell.error_text(
            "Traceback (most recent call last):\n"
            '  File "<string>", line 1, in <module>\n'
            "\x1b[31mmysqlsh.Error: Shell Error (51153): Cluster.rejoin_instance: "
            "The instance 'mf-ic-3:3306' has errant transactions\x1b[0m\n")
        self.assertEqual(
            text,
            "ERROR 51153 at line 1: mysqlsh.Error: Shell Error (51153): "
            "Cluster.rejoin_instance: The instance 'mf-ic-3:3306' has errant transactions")

    def test_statement_exception_without_a_number(self):
        text = cluster_shell.error_text(
            "WARNING: something\n" +
            self._tb(1, "RuntimeError: ClusterSet.set_primary_cluster: Cluster 'x' is not available"))
        self.assertTrue(text.startswith('ERROR 0 at line 1: RuntimeError: ClusterSet.set_primary_cluster'), text)

    def test_server_error_inside_a_statement(self):
        coded = cluster_shell.error_text(
            self._tb(1, "mysqlsh.DBError: MySQL Error (3092): Cluster.switch_to_multi_primary_mode: "
                        "The server is not configured properly"))
        self.assertTrue(coded.startswith('ERROR 3092 at line 1:'), coded)
        self.assertEqual(coded.error_info, {'source': 'mysql', 'code': 3092, 'line': 1, 'stage': 'unknown'})
        uncoded = cluster_shell.error_text(
            self._tb(1, "RuntimeError: Cluster.switch_to_multi_primary_mode: "
                        "MySQL Error 3092 (HY000): The server is not configured properly"))
        self.assertTrue(uncoded.startswith('ERROR 0 at line 1:'), uncoded)
        self.assertEqual(uncoded.error_info, {'source': 'unknown', 'code': None, 'line': 1, 'stage': 'unknown'})

    def test_no_session_means_nothing_ran(self):
        text = cluster_shell.error_text("MySQL Error 1045 (28000): Access denied for user 'x'@'10.0.0.1' (using "
                                        "password: YES)\n")
        self.assertTrue(text.startswith('ERROR 1045: '), text)
        from myflames import reviewed_writes
        self.assertIsNone(reviewed_writes.failed_line(text))

    def test_empty_output(self):
        self.assertIsNone(cluster_shell.error_text('', ''))


class FakeShell(object):
    """Records what ShellWriter.run_write would send to MySQL Shell."""

    def __init__(self, fail=None):
        self.fail = fail
        self.scripts = []

    def __call__(self, writer, script, extra_flags=None, timeout=None):
        self.scripts.append((script, timeout))
        if self.fail is not None:
            # These are AdminAPI failures; the guard is now input line 1.
            text = re.sub(r'at line (\d+)', lambda match: 'at line %d' % (int(match.group(1)) + 1), str(self.fail))
            err = ConnectorError(text)
            if getattr(self.fail, 'shell_not_connected', False):
                err.shell_not_connected = True
            raise err
        return ''


class Writes(object):
    """A fixture connection that must not see a write through the mysql client."""

    def __init__(self, conn):
        self.conn = conn
        self.host, self.port, self.user, self.password = '127.0.0.1', 34101, 'mf_admin', 'pw-secret'

    def run(self, sql, extra_flags=None, timeout=None, **kwargs):
        return self.conn.run(sql, extra_flags, timeout=timeout, **kwargs)

    def run_write(self, sql, extra_flags=None, timeout=None):
        raise AssertionError('sent through the mysql client: ' + sql)

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


class Endpoints(Home):
    def setUp(self):
        super().setUp()
        from myflames.workspace_store import WorkspaceStore
        self.workspace = type('Workspace', (), {'store': WorkspaceStore(os.path.join(self.tmp.name, 'ws.sqlite3'))})()
        self.connection = {'host': '127.0.0.1', 'port': 34101, 'user': 'mf_admin', 'password': 'pw-secret'}
        patcher = mock.patch.object(cluster_shell, 'find_shell', return_value=SHELL)
        patcher.start()
        self.addCleanup(patcher.stop)

    def failover_group(self):
        """Saved, consented old-primary endpoints for the UI failover tests."""
        store = self.workspace.store
        active = store.get('profile', 'failover-local')
        if active is None:
            active = store.save('profile', dict(self.connection, name='Failover replica',
                                               group='failover-tests', type='development'),
                                'failover-local', password='pw-secret', remember=True)
            for index, row in enumerate(F._cs_instances('cid-0', 'mf-main', 20)):
                host, port = m._split_address(row[5])
                store.save('profile', {'name': 'Old primary %d' % index, 'host': host, 'port': port,
                                       'user': 'mf_admin', 'group': 'failover-tests', 'type': 'development'},
                           'failover-old-%d' % index, password='pw-secret', remember=True)
        return dict(self.connection, profile_id=active['id'], group_name='failover-tests')

    def failover_group_checks(self, report):
        """Actual preflight opens, with failures from the saved endpoints."""
        from myflames.connection_groups import GroupScope
        current = {'id': 'current', 'name': 'Current', 'group': 'failover-tests'}
        primary = next(c for c in report['clusterset']['clusters'] if c['role'] == 'PRIMARY')
        cid = report._clusterset_ids[primary['name']]
        profiles = []
        for index, instance in enumerate(report._clusterset_instances[cid]):
            host, port = m._split_address(instance['endpoint'] or instance['address'])
            profiles.append({'id': 'old-%d' % index, 'name': 'Old primary %d' % index,
                             'host': host, 'port': port, 'group': 'failover-tests',
                             'topology_identity': {'server_uuid': instance['server_uuid']}})
        scope = GroupScope([current] + profiles, current)

        def offline(profile):
            raise ConnectorError('mysql client exited 1: ERROR 2003 (HY000): connection refused')

        return lambda: {'group_name': 'failover-tests', 'group_profiles': [current] + profiles,
                        'current_profile': current, 'read_options': {
                            'profiles': scope.profiles, 'open_profile': scope.opener(offline),
                            'current_profile': current, 'current_profile_id': current['id']}}

    def api(self, path, body, conn, shell=None):
        reader = m.read_status
        action = body.get('action') or (body.get('plan') or {}).get('action') or ''

        class Offline(object):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def run(self, sql, extra_flags=None, timeout=None, **kwargs):
                guard = getattr(self, '_login_guard', None)
                if guard:
                    guard()
                raise ConnectorError('mysql client exited 1: ERROR 2003 (HY000): connection refused')

        def factory(**options):
            if action.startswith('force_primary_cluster') and options.get('host', '').startswith('mf-main-'):
                return Offline()
            return conn

        if action.startswith('force_primary_cluster'):
            body = dict(body, connection=self.failover_group())

        def read_with_routes(*args, **kwargs):
            return clusterset_reads(reader(*args, **kwargs),
                                    primary_unreachable=action.startswith('force_primary_cluster'))

        with mock.patch('myflames.connector.MySQLConnection', factory), \
                mock.patch.object(m, 'read_status', side_effect=read_with_routes), \
                mock.patch.object(cluster_shell.ShellWriter, 'run_write', autospec=True,
                                  side_effect=shell or FakeShell()):
            return ui.api_response(path, body, self.workspace)

    def plan(self, conn, action, member_key):
        return self.api('/api/live/cluster/plan', {'connection': self.connection, 'action': action,
                                                    'member_key': member_key}, conn)

    def send(self, conn, plan, typed=None, shell=None):
        plan = dict(plan)
        token = plan.pop('review_token', None)
        return self.api('/api/live/cluster/action', {'connection': self.connection, 'plan': plan,
                                                      'review_token': token, 'typed': typed, 'confirmed': True},
                        conn, shell)

    def test_read_endpoint_offers_the_shell_actions(self):
        report = self.api('/api/live/cluster', {'connection': self.connection}, F.conn('ic-8.4-member-offline'))
        self.assertEqual([a['id'] for a in missing(report)['actions'] if a['enabled']], ['rejoin_instance'])
        self.assertEqual(len(missing(report)['actions']), 4)

    def test_ssh_read_endpoint_offers_no_shell_actions_and_explains_why(self):
        conn = F.conn('ic-8.4-member-offline')
        conn.ssh_host = 'bastion.example'
        report = self.api('/api/live/cluster', {'connection': self.connection}, conn)
        self.assertFalse(any(a['enabled'] for a in missing(report)['actions']))
        self.assertFalse(any(m._via_shell(report, a['id']) for x in report['members'] for a in x['actions'] if a['enabled']))
        self.assertEqual(sum('MySQL Shell changes are not offered over an SSH connection:' in n
                             for n in report['notes']), 1)
        self.assertIn('stop_member', [a['id'] for a in local(report)['actions']])

    def test_direct_shell_plan_sent_over_ssh_is_refused_without_running_shell(self):
        for scenario in ('ic-8.4-healthy', 'ic-8.4-member-offline', 'ic-8.4-clusterset-primary',
                         'ic-8.4-clusterset-replica', 'ic-8.4-clusterset-invalidated'):
            report = action_report(scenario)
            for target in report['members']:
                for action in offered(report, target['key']):
                    if not m._via_shell(report, action):
                        continue
                    if action.split(':', 1)[0] not in ('switchover', 'rejoin_instance', 'set_primary_cluster',
                                                       'force_primary_cluster', 'rejoin_cluster',
                                                       'switch_to_single_primary', 'switch_to_multi_primary'):
                        # New parameterized actions have a separate execution
                        # lane; retain this legacy sender regression coverage.
                        continue
                    with self.subTest(scenario=scenario, action=action, member=target['key']):
                        conn = Writes(F.conn(scenario))
                        plan = self.plan(conn, action, target['key'])
                        conn.ssh_host = 'bastion.example'
                        shell = FakeShell()
                        result = self.send(conn, plan, typed=plan['typed_guard'], shell=shell)
                        self.assertEqual(result['status'], 'refused', result)
                        self.assertEqual(shell.scripts, [])
                        with self.assertRaisesRegex(ValueError, 'not offered'):
                            self.plan(conn, action, target['key'])

    def test_rejoin_is_sent_through_mysql_shell(self):
        report = action_report('ic-8.4-member-offline')
        target = missing(report)
        conn = Writes(F.conn('ic-8.4-member-offline'))
        plan = self.plan(conn, 'rejoin_instance', target['key'])
        shell = FakeShell()
        result = self.send(conn, plan, typed=target['name'], shell=shell)
        self.assertEqual(result['status'], 'done', result)
        self.assertEqual(shell.scripts, [('\n'.join(plan['session_guard'] + plan['statements']), m.SHELL_TIMEOUT)])
        self.assertEqual(plan['statements'], ['myflames_cluster.rejoin_instance("%s", '
                                            '{"recoveryMethod": "incremental"})' % target['address'] + SHELL_TAG])
        (record,) = dbops.audit_report(self.workspace.store)['records']
        self.assertEqual((record['operation'], record['status']), ('cluster_action', 'ok'))
        self.assertNotIn('pw-secret', json.dumps(record))

    def test_changing_incremental_recovery_to_clone_sends_nothing(self):
        report = action_report('ic-8.4-member-offline')
        conn = Writes(F.conn('ic-8.4-member-offline'))
        target = missing(report)
        plan = self.plan(conn, 'rejoin_instance', target['key'])
        plan['statements'] = [s.replace('"incremental"', '"clone"') for s in plan['statements']]
        shell = FakeShell()
        self.assertEqual(self.send(conn, plan, typed=target['name'], shell=shell)['status'], 'refused')
        self.assertEqual(shell.scripts, [])

    def test_shell_downgraded_after_review_sends_nothing(self):
        report = action_report('ic-8.4-member-offline')
        conn = Writes(F.conn('ic-8.4-member-offline'))
        target = missing(report)
        plan = self.plan(conn, 'rejoin_instance', target['key'])
        shell = FakeShell()
        with mock.patch.object(cluster_shell, 'find_shell', return_value=dict(SHELL, version_tuple=[8, 0, 34])):
            self.assertEqual(self.send(conn, plan, typed=target['name'], shell=shell)['status'], 'refused')
        self.assertEqual(shell.scripts, [])

    def test_without_the_typed_name_nothing_is_sent(self):
        report = action_report('ic-8.4-member-offline')
        conn = Writes(F.conn('ic-8.4-member-offline'))
        plan = self.plan(conn, 'rejoin_instance', missing(report)['key'])
        shell = FakeShell()
        self.assertEqual(self.send(conn, plan, typed='nope', shell=shell)['status'], 'refused')
        self.assertEqual(shell.scripts, [])

    def test_mysql_shell_gone_at_send_time_sends_nothing(self):
        report = action_report('ic-8.4-member-offline')
        conn = Writes(F.conn('ic-8.4-member-offline'))
        plan = self.plan(conn, 'rejoin_instance', missing(report)['key'])
        shell = FakeShell()
        with mock.patch.object(cluster_shell, 'find_shell', return_value=None):
            result = self.send(conn, plan, typed=missing(report)['name'], shell=shell)
        self.assertEqual(result['status'], 'refused')
        self.assertEqual(shell.scripts, [])

    def test_shell_error_with_no_visible_change_stays_unknown(self):
        report = action_report('ic-8.4-member-offline')
        target = missing(report)
        conn = Writes(F.conn('ic-8.4-member-offline'))
        plan = self.plan(conn, 'rejoin_instance', target['key'])
        shell = FakeShell(ConnectorError("mysqlsh exited 1: ERROR 51153 at line 1: Cluster.rejoinInstance: The "
                                         "instance has errant transactions (MYSQLSH 51153)"))
        result = self.send(conn, plan, typed=target['name'], shell=shell)
        self.assertEqual(result['status'], 'unknown', result)
        self.assertEqual(result['states'], ['unknown'])
        self.assertEqual(result['not_sent'], [])
        self.assertIn(result['error'], result['message'])
        self.assertIn('unknown', result['message'])
        (record,) = dbops.audit_report(self.workspace.store)['records']
        self.assertEqual(record['message'], result['message'])
        self.assertEqual((record['status'], record['outcome']), ('unknown', 'error'))

    def test_shell_numeric_errors_do_not_certify_internal_preconditions(self):
        cases = (('ic-8.4-clusterset-primary', 'set_primary_cluster:drcluster', 'local'),
                 ('ic-8.4-clusterset-replica', 'force_primary_cluster', 'local'),
                 ('ic-8.4-clusterset-invalidated', 'rejoin_cluster:drcluster', 'local'),
                 ('ic-8.4-clusterset-replica', 'switchover', 'secondary'),
                 ('ic-8.4-healthy', 'switch_to_multi_primary', 'local'))
        for scenario, action, who in cases:
            with self.subTest(action=action):
                report = action_report(scenario)
                target = (local(report) if who == 'local' else
                          next(x for x in report['members'] if x['role'] == 'SECONDARY'))
                conn = Writes(F.conn(scenario))
                plan = self.plan(conn, action, target['key'])
                shell = FakeShell(ConnectorError('mysqlsh exited 1: ERROR 51615 at line 1: operation refused'))
                result = self.send(conn, plan, typed=plan['typed_guard'], shell=shell)
                self.assertEqual((result['status'], result['effect']), ('unknown', None), result)
                if action.startswith(('set_primary_cluster', 'rejoin_cluster', 'force_primary_cluster')):
                    # A numeric error does not establish either provenance
                    # or the internal mutation stage, even on failover.
                    self.assertEqual(result['outcome_class'], 'unknown or partial')
                    self.assertIn('MySQL Shell reported an error', result['message'])
                    self.assertTrue(result['verification']['facts'])
                else:
                    self.assertEqual(result['states'], ['unknown'])
                    self.assertEqual(result['not_sent'], [])
                    self.assertIn('operation refused', result['message'])
                    self.assertIn('unknown', result['message'])
                record = next(r for r in dbops.audit_report(self.workspace.store)['records']
                              if r['id'] == result['audit_id'])
                self.assertEqual(record['message'], result['message'])

    def test_shell_error_after_a_channel_only_change_is_partial(self):
        for action in ('set_primary_cluster:mfcluster', 'force_primary_cluster', 'rejoin_cluster:mfcluster',
                       'switchover'):
            for change in ('receiver_state', 'source', 'removed'):
                with self.subTest(action=action, change=change):
                    report = action_report('ic-8.4-clusterset-local-invalidated' if action.startswith('rejoin_cluster')
                                      else 'ic-8.4-clusterset-replica', action)
                    target = (next(x for x in report['members'] if x['role'] == 'SECONDARY')
                              if action == 'switchover' else local(report))
                    plan = m.plan_action(report, action, target['key'], CHECKS)
                    after = json.loads(json.dumps(report))
                    if change == 'removed':
                        after['clusterset']['channel'] = None
                    else:
                        after['clusterset']['channel'][change] = ('OFF' if change == 'receiver_state' else
                                                                 'mf-a:3306')
                    before_channel = report['clusterset']['channel']
                    conn = Writes(F.conn('ic-8.4-clusterset-replica'))
                    shell = FakeShell(ConnectorError('mysqlsh exited 1: ERROR 51615 at line 1: operation refused'))
                    audit = mock.Mock(password=None)
                    with mock.patch.object(m, 'read_status', side_effect=[report, after]), \
                            mock.patch.object(cluster_shell.ShellWriter, 'run_write', autospec=True,
                                              side_effect=shell):
                        result = m.execute_action(conn, plan, audit=audit, typed=plan['typed_guard'],
                            group_checks=self.failover_group_checks(report) if action == 'force_primary_cluster' else None)
                    self.assertEqual(result['status'], 'partial', result)
                    now = ('No channel in the view read here' if change == 'removed' else
                           '%s receiver %s, applier %s' % (after['clusterset']['channel']['source'],
                                                          after['clusterset']['channel']['receiver_state'],
                                                          after['clusterset']['channel']['applier_state']))
                    self.assertEqual(result['effect'], [['ClusterSet channel', '%s receiver %s, applier %s' % (
                        before_channel['source'], before_channel['receiver_state'], before_channel['applier_state']),
                        now]])
                    self.assertEqual(audit.complete.call_args[1]['message'], result['message'])

    def test_shell_error_after_an_applier_only_change_is_partial(self):
        for action in ('set_primary_cluster:mfcluster', 'force_primary_cluster', 'rejoin_cluster:mfcluster',
                       'switchover'):
            with self.subTest(action=action):
                report = action_report('ic-8.4-clusterset-local-invalidated' if action.startswith('rejoin_cluster')
                                  else 'ic-8.4-clusterset-replica', action)
                target = (next(x for x in report['members'] if x['role'] == 'SECONDARY')
                          if action == 'switchover' else local(report))
                plan = m.plan_action(report, action, target['key'], CHECKS)
                after = json.loads(json.dumps(report))
                self.assertEqual(report['clusterset']['channel']['applier_state'], 'ON')
                after['clusterset']['channel']['applier_state'] = 'OFF'
                conn = Writes(F.conn('ic-8.4-clusterset-replica'))
                shell = FakeShell(ConnectorError('mysqlsh exited 1: ERROR 51615 at line 1: operation refused'))
                audit = mock.Mock(password=None)
                with mock.patch.object(m, 'read_status', side_effect=[report, after]), \
                        mock.patch.object(cluster_shell.ShellWriter, 'run_write', autospec=True,
                                          side_effect=shell):
                    result = m.execute_action(conn, plan, audit=audit, typed=plan['typed_guard'],
                        group_checks=self.failover_group_checks(report) if action == 'force_primary_cluster' else None)
                self.assertEqual(result['status'], 'partial', result)
                self.assertEqual(result['effect'], [['ClusterSet channel',
                                                    'mf-main-1:3306 receiver ON, applier ON',
                                                    'mf-main-1:3306 receiver ON, applier OFF']])
                self.assertEqual(audit.complete.call_args[1]['message'], result['message'])

    def test_sql_refusal_keeps_the_default_message(self):
        report = action_report('ic-8.4-healthy')
        target = next(x for x in report['members'] if x['role'] == 'SECONDARY' and x['state'] == 'ONLINE')
        conn = F.conn('ic-8.4-healthy')
        plan = self.plan(conn, 'switchover', target['key'])
        from _reviewed_replay import acknowledged_error
        def refuse(sql, **kwargs):
            raise acknowledged_error(ConnectorError('ERROR 3910 at line 2: replica channel running'), sql)
        with mock.patch.object(conn, 'run_write', create=True, side_effect=refuse):
            result = self.send(conn, plan)
        self.assertEqual((result['status'], result['message']),
                         ('failed', 'The server refused %s: replica channel running. Nothing changed.'
                          % plan['statements'][0]))
        (record,) = dbops.audit_report(self.workspace.store)['records']
        self.assertEqual(record['message'], result['message'])

    def test_shell_error_after_a_visible_change_is_partial(self):
        report = action_report('ic-8.4-member-offline')
        target = missing(report)
        conn = Writes(F.conn('ic-8.4-member-offline'))
        plan = self.plan(conn, 'rejoin_instance', target['key'])
        shell = FakeShell(ConnectorError("mysqlsh exited 1: ERROR 0 at line 1: Cluster.rejoinInstance: Timeout "
                                         "waiting for recovery (RuntimeError)"))
        rejoined = action_report('ic-8.4-healthy')
        with mock.patch.object(m, 'read_status', side_effect=[report, rejoined]):
            result = self.send(conn, plan, typed=target['name'], shell=shell)
        self.assertEqual(result['status'], 'partial', result)
        self.assertTrue(result['effect'])

    def test_no_session_is_failed_nothing_sent(self):
        report = action_report('ic-8.4-healthy')
        conn = Writes(F.conn('ic-8.4-healthy'))
        plan = self.plan(conn, 'switch_to_multi_primary', local(report)['key'])
        connect_error = ConnectorError("mysqlsh exited 1: ERROR 1045: Access denied for user 'mf_admin'")
        connect_error.shell_not_connected = True
        shell = FakeShell(connect_error)
        result = self.send(conn, plan, typed='mfcluster', shell=shell)
        self.assertEqual(result['status'], 'failed', result)
        self.assertIn('could not connect', result['message'])

    def test_time_limit_is_unknown(self):
        report = action_report('ic-8.4-clusterset-primary')
        conn = Writes(F.conn('ic-8.4-clusterset-primary'))
        plan = self.plan(conn, 'set_primary_cluster:drcluster', local(report)['key'])
        shell = FakeShell(ConnectorError('MySQL Shell timed out after 600s; the outcome is unknown.'))
        result = self.send(conn, plan, typed='drcluster', shell=shell)
        self.assertEqual(result['status'], 'unknown', result)
        checks_text = ' '.join(result['checks'])
        self.assertIn('dba.get_cluster_set().status()', checks_text)
        self.assertIn('\\py', checks_text)

    def test_a_changed_clusterset_sends_nothing(self):
        report = action_report('ic-8.4-clusterset-primary')
        conn = Writes(F.conn('ic-8.4-clusterset-primary'))
        plan = self.plan(conn, 'set_primary_cluster:drcluster', local(report)['key'])
        shell = FakeShell()
        changed = action_report('ic-8.4-clusterset-invalidated')
        with mock.patch.object(m, 'read_status', return_value=changed):
            result = self.send(conn, plan, typed='drcluster', shell=shell)
        self.assertEqual(result['status'], 'refused')
        self.assertEqual(shell.scripts, [])


    def test_a_changed_clusterset_group_uuid_invalidates_the_review(self):
        report = action_report('ic-8.4-clusterset-primary')
        conn = Writes(F.conn('ic-8.4-clusterset-primary'))
        plan = self.plan(conn, 'set_primary_cluster:drcluster', local(report)['key'])
        report._clusterset_groups['drcluster'] = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        shell = FakeShell()
        with mock.patch.object(m, 'read_status', return_value=report):
            result = self.send(conn, plan, typed='drcluster', shell=shell)
        self.assertEqual(result['status'], 'refused', result)
        self.assertEqual(shell.scripts, [])


class TestShellWriter(unittest.TestCase):
    """The command line, option file and environment MySQL Shell gets, with a
    stand-in mysqlsh that reports them."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.chmod(self.tmp, 0o700)
        self.addCleanup(lambda: __import__('shutil').rmtree(self.tmp, ignore_errors=True))
        self.out = os.path.join(self.tmp, 'seen.json')
        self.program = os.path.join(self.tmp, 'mysqlsh')
        with open(self.program, 'w') as handle:
            handle.write(textwrap.dedent('''\
                #!%s
                import json, os, signal, sys
                defaults = [a for a in sys.argv if a.startswith('--defaults-file=')][0].split('=', 1)[1]
                script = sys.stdin.read()
                seen = {'argv': sys.argv[1:], 'script': script, 'option_file': open(defaults).read(),
                        'mode': oct(os.stat(defaults).st_mode & 0o777),
                        'env': sorted(os.environ), 'home': os.environ.get('MYSQLSH_USER_CONFIG_HOME'),
                        'openssl_conf': os.environ.get('OPENSSL_CONF')}
                json.dump(seen, open(%r, 'w'))
                if 'STOP' in script:
                    print('Synchronizing transactions...', flush=True)
                    if 'EVIDENCE' in script:
                        print('Traceback (most recent call last):\\n  File "<string>", line 2, in <module>\\n'
                              'mysqlsh.Error: Shell Error (51615): Operation refused', file=sys.stderr, flush=True)
                    os.kill(os.getpid(), signal.SIGTERM)
                if 'NOCONNECT' in script:
                    sys.stderr.write("MySQL Error 2003 (HY000): Can't connect to MySQL server on 'x:3306' (111)\\n")
                    sys.exit(1)
                print(os.environ.get('MYFLAMES_SHELL_GUARD_OK', ''), flush=True)
                if 'PROGRESS' in script:
                    print('Synchronizing transactions...', flush=True)
                    sys.exit(1)
                if 'FAIL' in script:
                    sys.stderr.write('Traceback (most recent call last):\\n'
                                     '  File "<string>", line 2, in <module>\\n'
                                     'mysqlsh.Error: Shell Error (51153): Cluster.rejoin_instance: '
                                     'errant transactions\\n')
                    sys.exit(1)
                print('ok')
            ''' % (sys.executable, self.out)))
        os.chmod(self.program, stat.S_IRWXU)
        from myflames import connector
        patch = mock.patch.object(connector, 'MYSQLSH_SYSTEM_CONFIG_DIR', os.path.join(self.tmp, 'etc-mysql'))
        patch.start()
        self.addCleanup(patch.stop)

    @staticmethod
    def guarded(body):
        return cluster_shell._GUARD_ACK_EXPR + '\n' + body

    def writer(self, password='s3cr"et', **options):
        attrs = {'host': 'mf-ic-1', 'port': 3306, 'user': 'mf_admin', 'password': password,
                 'ssl_mode': None, 'ssh_host': None}
        attrs.update(options)
        conn = type('Conn', (), attrs)()
        return cluster_shell.ShellWriter(conn, {'path': self.program, 'realpath': self.program})

    def seen(self):
        with open(self.out) as handle:
            return json.load(handle)

    def test_argv_always_uses_python_mode_and_never_javascript(self):
        for version in ((8, 0, 32), (8, 4, 6), (9, 0, 0), (9, 6, 0), None):
            with self.subTest(version=version):
                writer = self.writer()
                writer._shell['version_tuple'] = version
                argv = writer.argv(['/opt/mysqlsh/bin/mysqlsh', '--defaults-file=/tmp/c.cnf'])
                self.assertIn('--py', argv)
                self.assertNotIn('--js', argv)

    def test_account_only_in_a_private_option_file(self):
        if os.name != 'posix':
            self.skipTest('POSIX permissions')
        script = self.guarded('dba.get_cluster().switch_to_multi_primary_mode()' + SHELL_TAG)
        self.writer().run_write(script, timeout=30)
        seen = self.seen()
        self.assertEqual(seen['openssl_conf'], os.devnull)
        self.assertEqual(seen['argv'][1:], ['--py', '--no-wizard', '--quiet-start=2'])
        self.assertNotIn('--js', seen['argv'])
        self.assertTrue(seen['argv'][0].startswith('--defaults-file='))
        self.assertNotIn('s3cr', ' '.join(seen['argv']))
        self.assertIn('password="s3cr\\"et"', seen['option_file'])
        self.assertIn('user="mf_admin"', seen['option_file'])
        self.assertIn('host="mf-ic-1"', seen['option_file'])
        self.assertIn('port="3306"', seen['option_file'])
        self.assertNotIn('socket=', seen['option_file'])
        self.assertNotIn('protocol', seen['option_file'], 'MySQL Shell has no protocol option')
        self.assertEqual(seen['mode'], '0o600')
        self.assertEqual(seen['script'], script)
        self.assertTrue(seen['home'])
        self.assertNotIn('MYSQL_PWD', seen['env'])

    def test_socket_option_file_has_no_tcp_port(self):
        if os.name != 'posix':
            self.skipTest('POSIX program')
        socket = os.path.join(self.tmp, 'mysql "local".sock')
        script = self.guarded('dba.get_cluster().switch_to_multi_primary_mode()' + SHELL_TAG)
        self.writer(socket=socket, port=3307).run_write(script, timeout=30)
        seen = self.seen()
        self.assertIn('socket="%s"' % socket.replace('"', '\\"'), seen['option_file'])
        self.assertIn('host="localhost"', seen['option_file'])
        self.assertNotIn('port=', seen['option_file'])
        self.assertNotIn('protocol=', seen['option_file'])
        self.assertEqual(seen['mode'], '0o600')
        self.assertEqual(seen['script'], script)
        self.assertFalse(os.path.exists(seen['argv'][0].split('=', 1)[1]), 'credentials removed after sending')

    def test_invalid_socket_sends_nothing(self):
        for socket in ('/tmp/mysql.sock\nport=3307', '/tmp/mysql.sock\x00', 123):
            with self.subTest(socket=socket), self.assertRaises(Refusal) as caught:
                self.writer(socket=socket).run_write(self.guarded('NEVER SEND'), timeout=30)
            self.assertEqual(caught.exception.outcome, 'shell_unavailable')
            self.assertFalse(os.path.exists(self.out))

    def test_adminapi_refuses_tls_modes_it_cannot_preserve_before_credentials_or_send(self):
        from myflames import connector, lifecycle
        messages = {
            'VERIFY_IDENTITY': 'MySQL Shell changes are not offered when TLS mode is VERIFY_IDENTITY: '
                               'MySQL Shell checks the certificate authority on its sessions to other members, '
                               'not their host names. Use VERIFY_CA, or run the change in MySQL Shell.',
            'REQUIRED': 'MySQL Shell changes are not offered when TLS mode is REQUIRED without CA verification: '
                        'MySQL Shell falls back to PREFERRED on its sessions to other members. Use VERIFY_CA, '
                        'or run the change in MySQL Shell.'}
        for mode, message in messages.items():
            for ca in (None, '/saved/ca.pem'):
                with self.subTest(mode=mode, ca=ca), \
                        mock.patch.object(lifecycle, '_credentials') as credentials, \
                        mock.patch.object(connector, '_run_bounded') as send:
                    with self.assertRaises(Refusal) as caught:
                        self.writer(ssl_mode=mode.lower(), ssl_ca=ca).run_write(self.guarded('NEVER SEND'))
                    self.assertIn(message, str(caught.exception))
                    self.assertIn('nothing was sent', str(caught.exception).lower())
                    self.assertEqual(caught.exception.outcome, 'shell_unavailable')
                    credentials.assert_not_called()
                    send.assert_not_called()
                    self.assertFalse(os.path.exists(self.out))

    @unittest.skipUnless(os.name == 'posix', 'POSIX stand-in mysqlsh')
    def test_plugin_flags_match_the_discovered_shell_version(self):
        for version, flags in (
                ((8, 0, 40), []), ((8, 4, 6), []), ((9, 0, 0), ['--disable-plugins']),
                ((9, 5, 0), ['--disable-plugins']),
                ((9, 6, 0), ['--disable-plugins', '--disable-builtin-plugins']),
                ((9, 7, 0), ['--disable-plugins', '--disable-builtin-plugins']), (None, [])):
            with self.subTest(version=version):
                writer = self.writer()
                writer._shell['version_tuple'] = version
                writer.run_write(self.guarded('SAFE SCRIPT'), timeout=30)
                self.assertEqual(self.seen()['argv'][1:], flags + ['--py', '--no-wizard', '--quiet-start=2'])
                self.assertNotIn('--js', self.seen()['argv'])

    @unittest.skipUnless(os.name == 'posix', 'POSIX stand-in mysqlsh')
    def test_shellwriter_uses_shell_tls_rules_and_materializes_system_cas(self):
        from myflames import lifecycle
        ca = Path(self.tmp) / 'root-ca.pem'
        ca.write_text(SHELL_ROOT_PEM, encoding='ascii')
        for mode in ('DISABLED', 'PREFERRED', 'VERIFY_CA'):
            with self.subTest(mode=mode), mock.patch.object(lifecycle.ssl, 'get_default_verify_paths',
                                                          return_value=type('Paths', (), {'cafile': str(ca)})()):
                self.writer(ssl_mode=mode, ssl_ca=None if mode == 'VERIFY_CA' else '/stale/ca.pem',
                            ssl_cert='cert.pem', ssl_key='key.pem', ssl_cipher='cipher').run_write(
                    self.guarded('SAFE SCRIPT'))
                content = self.seen()['option_file']
                self.assertIn('ssl-mode="%s"' % mode, content)
                if mode == 'VERIFY_CA':
                    self.assertIn('/ca-bundle.pem"', content)
                else:
                    self.assertNotIn('ssl-ca=', content)
                if mode == 'DISABLED':
                    self.assertNotIn('ssl-cert=', content)
                    self.assertNotIn('ssl-key=', content)
                    self.assertNotIn('ssl-cipher=', content)

    @unittest.skipUnless(os.name == 'posix', 'POSIX installation permissions')
    def test_loosened_shell_startup_permissions_between_plan_and_send_refuse(self):
        from myflames import connector
        from _client_tools_fixture import private_client_dir
        bin_dir = private_client_dir(Path(self.tmp) / 'shell/bin')
        program = bin_dir / 'mysqlsh'
        program.write_bytes(Path(self.program).read_bytes())
        program.chmod(0o755)
        code = private_client_dir(bin_dir.parent / 'lib/mysqlsh/plugins/p') / 'init.py'
        code.write_text('# trusted plugin\n')
        code.chmod(0o600)
        writer = self.writer()
        writer._shell.update(path=str(program), realpath=str(program))
        connector.checked_shell_program(str(program))  # The installation was trusted at review.
        code.chmod(0o777)
        with mock.patch.object(connector, '_run_bounded') as send:
            with self.assertRaisesRegex(Refusal, 'changed by other users') as caught:
                writer.run_write(self.guarded('NEVER SEND'))
        self.assertEqual(caught.exception.outcome, 'shell_unavailable')
        send.assert_not_called()
        self.assertFalse(os.path.exists(self.out))

    def test_ssh_connection_sends_nothing(self):
        from myflames import lifecycle, reviewed_writes
        password = 'ssh-connection-secret'
        with mock.patch.object(lifecycle, '_credentials', wraps=lifecycle._credentials) as credentials:
            with self.assertRaises(Refusal) as caught:
                self.writer(password=password, ssh_host='bastion.example').run_write(
                    self.guarded('NEVER SEND'), timeout=30)
        text = str(caught.exception)
        self.assertEqual(text, "MySQL Shell changes are not run over an SSH connection: MySQL Shell would "
                         "connect to the other members directly, outside the tunnel, with this connection's "
                         "user and password; nothing was sent.")
        self.assertNotIn(password, text)
        self.assertEqual(caught.exception.outcome, 'shell_unavailable')
        self.assertIsNone(reviewed_writes.error_number(text))
        credentials.assert_not_called()
        self.assertFalse(os.path.exists(self.out))

    def test_login_consent_precedes_password_and_credential_file_access(self):
        from myflames import lifecycle, reviewed_writes
        guard = mock.Mock(side_effect=reviewed_writes.Refusal('Group consent changed.', 'changed'))
        writer = self.writer(_login_guard=guard)
        with mock.patch.object(type(writer._conn), 'password', new_callable=mock.PropertyMock,
                               side_effect=AssertionError('read password before consent')) as password, \
                mock.patch.object(lifecycle, '_credentials') as credentials, \
                mock.patch('myflames.connector._run_bounded') as spawn:
            with self.assertRaises(reviewed_writes.Refusal):
                writer.run_write(self.guarded('NEVER SEND'))
        guard.assert_called_once_with()
        password.assert_not_called()
        credentials.assert_not_called()
        spawn.assert_not_called()
        self.assertFalse(os.path.exists(self.out))

    def test_login_consent_is_rechecked_at_shell_spawn(self):
        from myflames import reviewed_writes
        guard = mock.Mock(side_effect=[None, reviewed_writes.Refusal('Group consent changed.', 'changed')])
        writer = self.writer(_login_guard=guard)
        with mock.patch('myflames.connector._run_bounded') as spawn:
            with self.assertRaises(reviewed_writes.Refusal):
                writer.run_write(self.guarded('NEVER SEND'))
        self.assertEqual(guard.call_count, 2)
        spawn.assert_not_called()
        self.assertFalse(os.path.exists(self.out))

    def test_errors_in_the_reviewed_writes_shape(self):
        if os.name != 'posix':
            self.skipTest('POSIX program')
        from myflames import reviewed_writes
        with self.assertRaises(ConnectorError) as caught:
            self.writer().run_write(self.guarded('FAIL'), timeout=30)
        self.assertEqual((reviewed_writes.error_number(str(caught.exception)),
                          reviewed_writes.failed_line(str(caught.exception))), (51153, 2))
        self.assertTrue(getattr(caught.exception, 'guarded_unknown', False))
        with self.assertRaises(ConnectorError) as caught:
            self.writer().run_write(self.guarded('NOCONNECT'), timeout=30)
        self.assertEqual((reviewed_writes.error_number(str(caught.exception)),
                          reviewed_writes.failed_line(str(caught.exception))), (2003, None))
        self.assertTrue(getattr(caught.exception, 'shell_not_connected', False))

    def test_actual_python_guard_blocks_a_different_shell_session_before_adminapi(self):
        from myflames import reviewed_writes
        uuid = '11111111-2222-3333-4444-555555555555'
        statement = 'dba.get_cluster().switch_to_multi_primary_mode()'
        plan = {'action': 'switch_to_multi_primary', 'via': 'mysqlsh', 'statements': [statement],
                'expect': {'engine': 'mysql', 'server': {'server_uuid': uuid}}}
        for actual, expected in [(uuid, 'done'), ('aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee', 'refused')]:
            with self.subTest(actual=actual):
                observed = []
                trace_file = os.path.join(self.tmp, 'trace-uuid.json')
                # Execute the generated Python script with the real child env.
                harness = '''
import json, sys, traceback
calls, queries = [], []
class Result(object):
    def fetch_one(self): return [ACTUAL]
class Session(object):
    def run_sql(self, sql):
        queries.append(sql)
        if sql != "SELECT @@global.server_uuid":
            raise RuntimeError("wrong identity SQL")
        return Result()
class ClusterObj(object):
    def switch_to_multi_primary_mode(self): calls.append("switch_to_multi_primary_mode")
class Dba(object):
    def get_cluster(self):
        calls.append("get_cluster")
        return ClusterObj()
code = sys.stdin.read()
exit_code = 0
try:
    exec(compile(code, "<string>", "exec"), {"session": Session(), "dba": Dba()})
except Exception as err:
    traceback.print_exception(type(err), err, err.__traceback__.tb_next, file=sys.stderr)
    exit_code = 1
with open(TRACE_FILE, "w") as handle:
    json.dump({"calls": calls, "queries": queries}, handle)
sys.exit(exit_code)
'''.replace('ACTUAL', repr(actual)).replace('TRACE_FILE', repr(trace_file))

                def run_python(argv, timeout, **options):
                    result = subprocess.run([sys.executable, '-c', harness], input=options['input'],
                                            env=options['env'], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            timeout=timeout)
                    with open(trace_file) as handle:
                        observed.append(json.load(handle))
                    return result

                writer = self.writer()
                with mock.patch('myflames.connector._run_bounded', side_effect=run_python):
                    result = reviewed_writes.execute(writer, plan, lambda: dict(plan), 'test')
                self.assertEqual(result['status'], expected, result)
                self.assertEqual(observed[0]['queries'], ['SELECT @@global.server_uuid'])
                self.assertNotIn(cluster_shell._GUARD_OK_PREFIX, writer.stdout)
                if expected == 'refused':
                    self.assertEqual(result['outcome'], 'identity_mismatch')
                    self.assertEqual((result['sent'], result['not_sent']), ([], [statement]))
                    self.assertEqual(observed[0]['calls'], [])
                    self.assertEqual(result['message'], dbops.TARGET_IDENTITY_MISMATCH)
                else:
                    self.assertEqual(observed[0]['calls'], ['get_cluster', 'switch_to_multi_primary_mode'])

    def test_actual_python_checks_and_reuses_the_cluster_object(self):
        from myflames import reviewed_writes
        report = action_report('ic-8.4-healthy')
        plan = m.plan_action(report, 'switch_to_multi_primary', local(report)['key'], CHECKS)
        identity = plan['expect']['server_identity']
        good_status = {'defaultReplicaSet': {'groupName': identity['adminapi']['group_name']}}
        variants = [('match', good_status),
                    ('group', {'defaultReplicaSet': {'groupName': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'}}),
                    ('missing_group', {'defaultReplicaSet': {}}), ('unreadable', {})]
        for variant, status in variants:
            with self.subTest(identity=variant):
                trace_file = os.path.join(self.tmp, 'trace-cluster-%s.json' % variant)
                harness = '''
import json, sys, traceback
calls, queries = [], []
class LegacyDict(object):
    def __init__(self, data):
        self._d = {k: LegacyDict(v) if isinstance(v, dict) else v for k, v in data.items()}
    def get(self, k, default=None): return self._d.get(k, default)
    def __getitem__(self, k): return self._d[k]
class Result(object):
    def fetch_one(self): return [UUID]
class Session(object):
    def run_sql(self, sql):
        queries.append(sql)
        if sql != "SELECT @@global.server_uuid":
            raise RuntimeError("unexpected SQL")
        return Result()
class ClusterObj(object):
    def status(self, options=None):
        calls.append(["status", options["extended"]])
        return LegacyDict(json.loads(STATUS))
    def switch_to_multi_primary_mode(self): calls.append(["action"])
class Dba(object):
    def get_cluster(self):
        calls.append(["get_cluster"])
        return ClusterObj()
code = sys.stdin.read()
exit_code = 0
try:
    exec(compile(code, "<string>", "exec"), {"session": Session(), "dba": Dba()})
except Exception as err:
    traceback.print_exception(type(err), err, err.__traceback__.tb_next, file=sys.stderr)
    exit_code = 1
with open(TRACE_FILE, "w") as handle:
    json.dump({"calls": calls, "queries": queries}, handle)
sys.exit(exit_code)
'''.replace('UUID', repr(identity['server_uuid'])).replace('STATUS', repr(json.dumps(status))).replace(
                    'TRACE_FILE', repr(trace_file))
                observed = []

                def run_python(argv, timeout, **options):
                    result = subprocess.run([sys.executable, '-c', harness], input=options['input'],
                                            env=options['env'], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            timeout=timeout)
                    with open(trace_file) as handle:
                        observed.append(json.load(handle))
                    return result

                after = mock.Mock()
                with mock.patch('myflames.connector._run_bounded', side_effect=run_python):
                    result = reviewed_writes.execute(self.writer(), plan, lambda: dict(plan), 'test',
                                                      typed=plan['typed_guard'], read_after=after)
                expected_calls = [['get_cluster'], ['status', 1]]
                if variant == 'match':
                    expected_calls.append(['action'])
                    self.assertEqual(result['status'], 'done', result)
                else:
                    self.assertEqual((result['status'], result['outcome']), ('refused', 'identity_mismatch'), result)
                    self.assertEqual(result['not_sent'], plan['statements'])
                    self.assertEqual(result['sent'], [])
                    after.assert_not_called()
                self.assertEqual(observed[0]['queries'], ['SELECT @@global.server_uuid'])
                self.assertEqual(observed[0]['calls'], expected_calls)

    @staticmethod
    def _clusterset_guard_fixture(primary='__proto__', invalidated=False):
        # Both quote delimiters and prototype-sensitive names stay data.
        # The view exceeds 53-bit integer precision and stays a decimal string.
        domain = "hostile'\\'); DROP TABLE mysql.user; '; injected() # \u2028"
        identity = {'server_uuid': '11111111-2222-3333-4444-555555555555', 'adminapi': {
            'kind': 'clusterset', 'name': domain, 'view_id': '18446744073709551615',
            'groups': {primary: 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
                       'replica': 'bbbbbbbb-cccc-dddd-eeee-ffffffffffff'},
            'roles': {primary: 'PRIMARY', 'replica': 'REPLICA'},
            'invalidated': {primary: False, 'replica': invalidated},
            'primary_cluster': primary, 'metadata_addresses': ['primary:3306', 'replica:3306']}}
        status = {'domainName': domain, 'primaryCluster': primary, 'status': 'AVAILABLE',
                  'metadataServer': 'primary:3306', 'clusters': {
                      primary: {'groupName': identity['adminapi']['groups'][primary],
                                'clusterRole': 'PRIMARY', 'globalStatus': 'OK'},
                      'replica': {'groupName': identity['adminapi']['groups']['replica'],
                                  'clusterRole': 'REPLICA',
                                  'globalStatus': 'INVALIDATED' if invalidated else 'OK'}}}
        return identity, status

    def _execute_clusterset_guard(self, identity, status, statement, action='clusterset_mutation',
                                  actual_uuid=None, rows=None):
        from myflames import reviewed_writes
        view_sql = ('SELECT domain_name, CAST(view_id AS CHAR) FROM '
                    'mysql_innodb_cluster_metadata.v2_cs_clustersets')
        config = {'uuid': identity['server_uuid'] if actual_uuid is None else actual_uuid,
                  'rows': [[identity['adminapi']['name'], identity['adminapi']['view_id']]]
                  if rows is None else rows, 'status': status, 'viewSql': view_sql}
        harness = r"""
import json, sys, traceback
fixture = json.loads(CONFIG)
calls, queries, printed, events = [], [], [], []
class LegacyDict(object):
    def __init__(self, data):
        self._d = {k: LegacyDict(v) if isinstance(v, dict) else v for k, v in data.items()}
    def items(self): return self._d.items()
    def keys(self): return self._d.keys()
    def get(self, k, default=None): return self._d.get(k, default)
    def __contains__(self, k): return k in self._d
    def __getitem__(self, k): return self._d[k]
class Result(object):
    def __init__(self, one=None, rows=None): self._one, self._rows = one, rows
    def fetch_one(self): return self._one
    def fetch_all(self): return self._rows
class Session(object):
    def run_sql(self, sql, *params):
        queries.append([sql, list(params)])
        events.append("sql")
        if params:
            raise RuntimeError("unexpected SQL parameters")
        if sql == "SELECT @@global.server_uuid":
            return Result(one=[fixture["uuid"]])
        if sql == fixture["viewSql"]:
            return Result(rows=fixture["rows"])
        raise RuntimeError("unexpected SQL")
class ClusterSetObj(object):
    def status(self, options=None):
        calls.append(["status", options["extended"]])
        events.append("status")
        return LegacyDict(fixture["status"]) if isinstance(fixture["status"], dict) else fixture["status"]
    def __getattr__(self, method):
        if method in ("set_primary_cluster", "force_primary_cluster", "rejoin_cluster",
                      "remove_cluster", "set_routing_option", "create_replica_cluster", "dissolve"):
            def fn(*args):
                calls.append(["action", method, list(args)])
                events.append("action")
            return fn
        raise AttributeError(method)
class Dba(object):
    def get_cluster_set(self):
        calls.append(["get_cluster_set"])
        events.append("object")
        return ClusterSetObj()
failure = None
code = sys.stdin.read()
exit_code = 0
try:
    exec(compile(code, "<string>", "exec"),
         {"session": Session(), "dba": Dba(), "print": lambda value, **kw: printed.append(value)})
except Exception as err:
    failure = "%s: %s" % (type(err).__name__, err)
    traceback.print_exception(type(err), err, err.__traceback__.tb_next, file=sys.stderr)
    exit_code = 1
sys.stdout.write(json.dumps({"calls": calls, "queries": queries, "printed": printed,
                             "events": events, "failure": failure}))
sys.exit(exit_code)
""".replace('CONFIG', repr(json.dumps(config)))
        observed = []

        def run_python(argv, timeout, **options):
            proc = subprocess.run([sys.executable, '-c', harness], input=options['input'],
                                  env=options['env'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
            trace = json.loads(proc.stdout.decode('utf-8'))
            observed.append(trace)
            return subprocess.CompletedProcess(argv, proc.returncode,
                                               '\n'.join(trace['printed']).encode('utf-8'), proc.stderr)

        plan = {'action': action, 'via': 'mysqlsh', 'read_only': action == 'check_clusterset',
                'statements': [statement], 'expect': {'engine': 'mysql', 'server_identity': identity}}
        writer = self.writer()
        writer._shell.update(version_tuple=[9, 7, 1])
        after = mock.Mock()
        with mock.patch('myflames.connector._run_bounded', side_effect=run_python):
            result = reviewed_writes.execute(writer, plan, lambda: copy.deepcopy(plan), 'test', read_after=after)
        self.assertEqual(len(observed), 1, result)
        trace = observed[0]
        self.assertTrue(all(not params for _, params in trace['queries']))
        self.assertTrue(all(identity['adminapi']['name'] not in sql for sql, _ in trace['queries']))
        if result['status'] == 'refused':
            self.assertEqual(result['outcome'], 'identity_mismatch', result)
            self.assertIn(cluster_shell.IDENTITY_MISMATCH_MARKER, trace['failure'])
            self.assertEqual((result['sent'], result['not_sent']), ([], [statement]))
            self.assertFalse(any(call[0] == 'action' for call in trace['calls']))
            after.assert_not_called()
        script = '\n'.join(result['session_guard'] + [statement])
        self.assertEqual(cluster_shell._clusterset_identity(script), identity['adminapi'])
        return result, trace, writer

    def test_every_clusterset_mutation_checks_the_complete_identity_before_sending(self):
        version = [9, 7, 1]
        calls = (
            ('switchover', m._shell_set_primary_cluster('replica', {}, version)),
            ('failover', m._shell_force_primary_cluster('replica', {}, version)),
            ('rejoin', m._shell_rejoin_cluster('replica', version)),
            ('repair', m._shell_repair_cluster('replica', version)),
            ('remove', m._shell_remove_cluster('replica', {}, version)),
            ('remove_keep', m._shell_remove_cluster('replica', {'dissolve': False}, version)),
            ('routing', m._shell_set_routing_option(None, 'stats_updates_frequency', None, version)),
            ('create', m._shell_create_replica_cluster('spare:3306', 'newcluster',
                                                       {'recoveryMethod': 'clone'}, version)),
            ('dissolve', m._shell_dissolve_clusterset({}, version)))
        variants = ('match', 'domain', 'group', 'role', 'invalidation', 'primary_cluster', 'view_id', 'uuid',
                    'metadata_address', 'null_metadata_address', 'empty_metadata_address',
                    'missing_group', 'missing_role', 'missing_global_status',
                    'missing_cluster', 'extra_cluster', 'missing_primary', 'missing_domain',
                    'missing_view', 'duplicate_view', 'numeric_view', 'null_status', 'no_metadata_address')
        for action, call in calls:
            for variant in variants:
                with self.subTest(action=action, identity=variant):
                    identity, status = self._clusterset_guard_fixture(invalidated=action == 'rejoin')
                    if action == 'failover':
                        # Shell still exposes the old primary's metadata
                        # identity when that cluster cannot be reached.
                        status['clusters']['__proto__']['globalStatus'] = 'UNKNOWN'
                        status['status'] = 'UNAVAILABLE'
                        status['metadataServer'] = 'replica:3306'
                    elif action == 'repair':
                        status['clusters']['replica']['globalStatus'] = 'OK_MISCONFIGURED'
                    rows = [[identity['adminapi']['name'], identity['adminapi']['view_id']]]
                    actual_uuid = identity['server_uuid']
                    if variant == 'domain':
                        status['domainName'] = 'another-set'
                    elif variant == 'group':
                        status['clusters']['replica']['groupName'] = identity['adminapi']['groups']['__proto__']
                    elif variant == 'role':
                        status['clusters']['replica']['clusterRole'] = 'PRIMARY'
                    elif variant == 'invalidation':
                        status['clusters']['replica']['globalStatus'] = 'OK' if action == 'rejoin' else 'INVALIDATED'
                    elif variant == 'primary_cluster':
                        status['primaryCluster'] = 'replica'
                    elif variant == 'view_id':
                        rows[0][1] = '18446744073709551614'
                    elif variant == 'uuid':
                        actual_uuid = '99999999-2222-3333-4444-555555555555'
                    elif variant == 'metadata_address':
                        status['metadataServer'] = 'unreviewed:3306'
                    elif variant == 'null_metadata_address':
                        status['metadataServer'] = None
                    elif variant == 'empty_metadata_address':
                        status['metadataServer'] = ''
                    elif variant in ('missing_group', 'missing_role', 'missing_global_status'):
                        key = {'missing_group': 'groupName', 'missing_role': 'clusterRole',
                               'missing_global_status': 'globalStatus'}[variant]
                        status['clusters']['replica'].pop(key)
                    elif variant == 'missing_cluster':
                        status['clusters'].pop('replica')
                    elif variant == 'extra_cluster':
                        status['clusters']['extra'] = dict(status['clusters']['replica'])
                    elif variant in ('missing_primary', 'missing_domain'):
                        status.pop('primaryCluster' if variant == 'missing_primary' else 'domainName')
                    elif variant == 'missing_view':
                        rows = [['some-other-set', identity['adminapi']['view_id']]]
                    elif variant == 'duplicate_view':
                        rows.append(list(rows[0]))
                    elif variant == 'numeric_view':
                        rows[0][1] = int(rows[0][1])
                    elif variant == 'null_status':
                        status = None
                    elif variant == 'no_metadata_address':
                        status.pop('metadataServer')
                    result, trace, _ = self._execute_clusterset_guard(
                        identity, status, call + SHELL_TAG, actual_uuid=actual_uuid, rows=rows)
                    if variant in ('match', 'no_metadata_address'):
                        self.assertEqual(result['status'], 'done', result)
                        self.assertIsNone(trace['failure'])
                        self.assertEqual(trace['events'], ['sql', 'object', 'status', 'sql', 'action'])
                        self.assertEqual(trace['calls'][:2], [['get_cluster_set'], ['status', 2]])
                        self.assertEqual(len([c for c in trace['calls'] if c[0] == 'action']), 1)
                    else:
                        self.assertEqual(result['status'], 'refused', result)
                        if variant == 'uuid':
                            self.assertEqual(trace['calls'], [])
                            self.assertEqual(trace['events'], ['sql'])

    def test_clusterset_check_keeps_unhealthy_status_diagnostic_and_uses_the_guarded_object(self):
        for primary in ('primary', '__proto__'):
            for health in ('HEALTHY', 'AVAILABLE', 'UNAVAILABLE'):
                with self.subTest(primary=primary, health=health):
                    identity, status = self._clusterset_guard_fixture(primary=primary)
                    status['status'] = health
                    status['clusters'][primary]['globalStatus'] = 'OK' if health == 'HEALTHY' else 'NOT_OK'
                    result, trace, writer = self._execute_clusterset_guard(
                        identity, status, m._shell_check_clusterset([9, 7, 1]), action='check_clusterset')
                    self.assertEqual(result['status'], 'done', result)
                    self.assertEqual(trace['calls'], [['get_cluster_set'], ['status', 2], ['status', 1]])
                    self.assertEqual(trace['events'], ['sql', 'object', 'status', 'sql', 'status'])
                    self.assertTrue(writer.stdout.diagnostic['valid'])
                    self.assertTrue(any(f['actual'] == health for f in writer.stdout.diagnostic['facts']))

    def test_rejoin_guard_normalizes_only_invalidated_metadata_null_roles_for_shell(self):
        cases = (('ic-8.4-clusterset-invalidated', 'drcluster'),
                 ('ic-8.4-clusterset-local-invalidated', 'mfcluster'))
        for scenario, target in cases:
            with self.subTest(scenario=scenario):
                report = action_report(scenario)
                invalidated = next(c for c in report['clusterset']['clusters'] if c['name'] == target)
                self.assertIsNone(invalidated['role'], 'v2_cs_members exposes NULL on invalidated rows')
                self.assertIs(invalidated['invalidated'], True)
                action = 'rejoin_cluster:' + target
                plan = m.plan_action(report, action, local(report)['key'], CHECKS)
                identity = plan['expect']['server_identity']
                adminapi = identity['adminapi']
                self.assertEqual(adminapi['roles'][target], 'REPLICA')
                self.assertIs(adminapi['invalidated'][target], True)
                self.assertIsNone(invalidated['role'], 'the public SQL metadata is not rewritten')
                status = {'domainName': adminapi['name'], 'primaryCluster': adminapi['primary_cluster'],
                          'status': 'AVAILABLE', 'metadataServer': adminapi['metadata_addresses'][0],
                          'clusters': {name: {'groupName': group, 'clusterRole': adminapi['roles'][name],
                                             'globalStatus': 'INVALIDATED' if adminapi['invalidated'][name] else 'OK'}
                                       for name, group in adminapi['groups'].items()}}
                result, trace, _ = self._execute_clusterset_guard(
                    identity, status, plan['statements'][0], action=action)
                self.assertEqual(result['status'], 'done', result)
                self.assertEqual(trace['calls'][-1], ['action', 'rejoin_cluster', [target]])
                self.assertEqual(trace['events'], ['sql', 'object', 'status', 'sql', 'action'])

    def test_incomplete_reviewed_clusterset_identity_refuses_before_password_credentials_or_spawn(self):
        from myflames import lifecycle, reviewed_writes
        variants = ('missing_roles', 'role_keys', 'unknown_role', 'missing_invalidated',
                    'invalidated_keys', 'invalidated_non_bool', 'missing_primary', 'unknown_primary',
                    'replica_primary', 'invalidated_primary', 'empty_addresses', 'invalid_address',
                    'missing_view', 'numeric_view', 'empty_view')
        for variant in variants:
            with self.subTest(identity=variant):
                identity, _ = self._clusterset_guard_fixture()
                adminapi = identity['adminapi']
                if variant == 'missing_roles':
                    adminapi.pop('roles')
                elif variant == 'role_keys':
                    adminapi['roles'].pop('replica')
                elif variant == 'unknown_role':
                    adminapi['roles']['replica'] = 'UNKNOWN'
                elif variant == 'missing_invalidated':
                    adminapi.pop('invalidated')
                elif variant == 'invalidated_keys':
                    adminapi['invalidated'].pop('replica')
                elif variant == 'invalidated_non_bool':
                    adminapi['invalidated']['replica'] = 'false'
                elif variant == 'missing_primary':
                    adminapi.pop('primary_cluster')
                elif variant == 'unknown_primary':
                    adminapi['primary_cluster'] = 'another-cluster'
                elif variant == 'replica_primary':
                    adminapi['primary_cluster'] = 'replica'
                elif variant == 'invalidated_primary':
                    adminapi['invalidated']['__proto__'] = True
                elif variant == 'empty_addresses':
                    adminapi['metadata_addresses'] = []
                elif variant == 'invalid_address':
                    adminapi['metadata_addresses'] = [None]
                elif variant == 'missing_view':
                    adminapi.pop('view_id')
                elif variant == 'numeric_view':
                    adminapi['view_id'] = 4294967297
                elif variant == 'empty_view':
                    adminapi['view_id'] = ''
                statement = m._shell_set_primary_cluster('replica', {}, [9, 7, 1]) + SHELL_TAG
                plan = {'action': 'set_primary_cluster:replica', 'via': 'mysqlsh', 'statements': [statement],
                        'expect': {'engine': 'mysql', 'server_identity': identity}}
                writer = self.writer()
                writer._shell.update(version_tuple=[9, 7, 1])
                after = mock.Mock()
                with mock.patch.object(type(writer._conn), 'password', new_callable=mock.PropertyMock,
                                       side_effect=AssertionError('password read for an unbound write')) as password, \
                        mock.patch.object(lifecycle, '_credentials') as credentials, \
                        mock.patch('myflames.connector._run_bounded') as spawn:
                    result = reviewed_writes.execute(writer, plan, lambda: copy.deepcopy(plan), 'test', read_after=after)
                self.assertEqual((result['status'], result['outcome']), ('refused', 'identity_unavailable'), result)
                self.assertEqual((result['sent'], result['not_sent']), ([], [statement]))
                password.assert_not_called()
                credentials.assert_not_called()
                spawn.assert_not_called()
                after.assert_not_called()
                self.assertFalse(os.path.exists(self.out))

    def _execute_clusterset_routing_guard(self, identity, status, statement, cs_rows, router_rows,
                                          cluster_rows=(), guideline_rows=(), guideline_error=None,
                                          guideline_instance_rows=(), guideline_router_rows=()):
        from myflames import reviewed_writes
        config = {
            'uuid': identity['server_uuid'],
            'status': status,
            'view_rows': [[identity['adminapi']['name'], identity['adminapi']['view_id']]],
            'cs_rows': cs_rows,
            'router_rows': router_rows,
            'cluster_rows': list(cluster_rows),
            'guideline_rows': list(guideline_rows),
            'guideline_error': guideline_error,
            'guideline_instance_rows': list(guideline_instance_rows),
            'guideline_router_rows': list(guideline_router_rows),
        }
        harness = r"""
import json, sys, traceback
fixture = json.loads(CONFIG)
calls, queries, printed, events = [], [], [], []
class LegacyDict(object):
    def __init__(self, data):
        self._d = {k: LegacyDict(v) if isinstance(v, dict) else v for k, v in data.items()}
    def items(self): return self._d.items()
    def keys(self): return self._d.keys()
    def get(self, k, default=None): return self._d.get(k, default)
    def __contains__(self, k): return k in self._d
    def __getitem__(self, k): return self._d[k]
class Result(object):
    def __init__(self, one=None, rows=None): self._one, self._rows = one, rows
    def fetch_one(self): return self._one
    def fetch_all(self): return self._rows
class Session(object):
    def run_sql(self, sql, *params):
        queries.append([sql, list(params)])
        if params:
            raise RuntimeError("unexpected SQL parameters")
        if sql == "SELECT @@global.server_uuid":
            events.append("uuid")
            return Result(one=[fixture["uuid"]])
        if sql == "SELECT domain_name, CAST(view_id AS CHAR) FROM mysql_innodb_cluster_metadata.v2_cs_clustersets":
            events.append("view")
            return Result(rows=fixture["view_rows"])
        if sql == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ":
            events.append("iso")
            return Result(rows=[])
        if sql == "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY":
            events.append("begin")
            return Result(rows=[])
        if sql == "COMMIT":
            events.append("commit")
            return Result(rows=[])
        if sql == ("SELECT clusterset_id, domain_name, CAST(view_id AS CHAR), router_options "
                   "FROM mysql_innodb_cluster_metadata.v2_cs_clustersets"):
            events.append("cs")
            return Result(rows=fixture["cs_rows"])
        if sql == ("SELECT r.router_id, r.clusterset_id, r.cluster_id, r.router_name, r.address, r.options "
                   "FROM mysql_innodb_cluster_metadata.v2_routers AS r"):
            events.append("routers")
            return Result(rows=fixture["router_rows"])
        if sql == "SELECT cluster_id, router_options FROM mysql_innodb_cluster_metadata.v2_clusters":
            events.append("clusters")
            return Result(rows=fixture["cluster_rows"])
        if sql == "SELECT guideline_id, guideline FROM mysql_innodb_cluster_metadata.routing_guidelines":
            events.append("guidelines")
            if fixture["guideline_error"]:
                raise RuntimeError(fixture["guideline_error"])
            return Result(rows=fixture["guideline_rows"])
        if sql == ("SELECT instance_id, cluster_id, mysql_server_uuid, label, endpoint, "
                   "attributes->'$.tags', attributes->'$.instance_type' "
                   "FROM mysql_innodb_cluster_metadata.v2_instances"):
            events.append("guideline_instances")
            return Result(rows=fixture["guideline_instance_rows"])
        if sql == ("SELECT r.router_id, r.clusterset_id, r.cluster_id, "
                   "r.attributes->'$.ROEndpoint', r.attributes->'$.RWEndpoint', "
                   "r.attributes->'$.RWSplitEndpoint', r.attributes->'$.ROXEndpoint', "
                   "r.attributes->'$.RWXEndpoint', r.attributes->'$.LocalCluster' "
                   "FROM mysql_innodb_cluster_metadata.v2_routers AS r"):
            events.append("guideline_routers")
            return Result(rows=fixture["guideline_router_rows"])
        raise RuntimeError("unexpected SQL: " + sql)
class ClusterSetObj(object):
    def status(self, options=None):
        events.append("status")
        return LegacyDict(fixture["status"])
    def set_primary_cluster(self, *args):
        events.append("action")
        calls.append(["set_primary_cluster", list(args)])
class Dba(object):
    def get_cluster_set(self):
        events.append("object")
        return ClusterSetObj()
code = sys.stdin.read()
exit_code = 0
try:
    exec(compile(code, "<string>", "exec"),
         {"session": Session(), "dba": Dba(), "print": lambda value, **kw: printed.append(value)})
except Exception as err:
    traceback.print_exception(type(err), err, err.__traceback__.tb_next, file=sys.stderr)
    exit_code = 1
sys.stdout.write(json.dumps({"calls": calls, "queries": queries, "printed": printed, "events": events}))
sys.exit(exit_code)
""".replace('CONFIG', repr(json.dumps(config)))
        observed = []

        def run_python(argv, timeout, **options):
            proc = subprocess.run([sys.executable, '-c', harness], input=options['input'],
                                  env=options['env'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
            trace = json.loads(proc.stdout.decode('utf-8'))
            observed.append(trace)
            return subprocess.CompletedProcess(argv, proc.returncode,
                                               '\n'.join(trace['printed']).encode('utf-8'), proc.stderr)

        plan = {'action': 'set_primary_cluster:replica', 'via': 'mysqlsh', 'statements': [statement],
                'expect': {'engine': 'mysql', 'server_identity': identity}}
        writer = self.writer()
        writer._shell.update(version_tuple=[9, 7, 1])
        after = mock.Mock()
        with mock.patch('myflames.connector._run_bounded', side_effect=run_python):
            result = reviewed_writes.execute(writer, plan, lambda: copy.deepcopy(plan), 'test', read_after=after)
        return result, observed[0], after

    def test_clusterset_guard_rechecks_routing_options_and_guideline_hash_in_session(self):
        doc_a = '{"version":"1.0","name":"rg-1","destinations":[{"name":"p","match":"true"}],"routes":[{"name":"r","match":"true","enabled":true,"destinations":[{"classes":["p"],"strategy":"first-available","priority":0}]}]}'
        doc_a_reordered = '{ "routes" : [ { "destinations" : [ { "priority" : 0, "strategy" : "first-available", "classes" : ["p"] } ], "enabled" : true, "match" : "true", "name" : "r" } ], "destinations" : [ { "match" : "true", "name" : "p" } ], "name" : "rg-1", "version" : "1.0" }'
        doc_b = doc_a.replace('"match":"true"', '"match":"false"', 1)
        doc_type_drift = doc_a.replace('"enabled":true', '"enabled":1')
        hash_a = m._guideline_content_hash(doc_a)

        def base_case():
            identity, status = self._clusterset_guard_fixture()
            identity['adminapi']['routing'] = {
                'clusterset_id': 'cs-1',
                'cluster_ids': ['cid-1', 'cid-2'],
                'defaults': {'target_cluster': 'primary', 'tags': {'active': False}, 'guideline': 'guid-1'},
                'clusters': {
                    'cid-1': {'unreachable_quorum_allowed_traffic': 'none'},
                    'cid-2': {},
                },
                'routers': [
                    {'id': 1, 'name': 'r1::rw', 'clusterset_id': 'cs-1', 'cluster_id': 'cid-1',
                     'options': {'read_only_targets': 'all', 'tags': {'x': True}}},
                    {'id': 2, 'name': 'r2::', 'clusterset_id': 'cs-1', 'cluster_id': None, 'options': {}},
                ],
                'guidelines': {'guid-1': hash_a},
                'guideline_attributes': {
                    'instances': [
                        {'id': 10, 'cluster_id': 'cid-1', 'server_uuid': '11111111-1111-4111-8111-111111111111',
                         'label': 'n1:3306', 'endpoint': 'n1:3306',
                         'tags': '{"_hidden":false,"region":"us"}', 'instance_type': '"group-member"'},
                    ],
                    'routers': [
                        {'id': 1, 'clusterset_id': 'cs-1', 'cluster_id': 'cid-1',
                         'attributes': {'ROEndpoint': '"6447"', 'RWEndpoint': '"6446"', 'RWSplitEndpoint': None,
                                        'ROXEndpoint': None, 'RWXEndpoint': None, 'LocalCluster': '"main"'}},
                        {'id': 2, 'clusterset_id': 'cs-1', 'cluster_id': None,
                         'attributes': {'ROEndpoint': None, 'RWEndpoint': None, 'RWSplitEndpoint': None,
                                        'ROXEndpoint': None, 'RWXEndpoint': None, 'LocalCluster': None}},
                    ],
                },
            }
            cs_rows = [['cs-1', identity['adminapi']['name'], identity['adminapi']['view_id'],
                        json.dumps({'guideline': 'guid-1', 'tags': {'active': False},
                                    'target_cluster': 'primary', 'Configuration': {'ignored': True}})]]
            cluster_rows = [
                ['cid-1', json.dumps({'unreachable_quorum_allowed_traffic': 'none'})],
                ['cid-2', None],
                ['other-cid', json.dumps({'guideline': 'other-guid'})],
            ]
            router_rows = [
                [2, 'cs-1', None, '', 'r2', None],
                [1, 'cs-1', 'cid-1', 'rw', 'r1', json.dumps({'tags': {'x': True}, 'read_only_targets': 'all'})],
                [99, 'other-cs', 'other-cid', 'ignored', 'other', '{"target_cluster":"other"}'],
            ]
            guideline_rows = [['guid-1', doc_a_reordered], ['other-guid', '{}']]
            guideline_instance_rows = [
                [10, 'cid-1', '11111111-1111-4111-8111-111111111111', 'n1:3306', 'n1:3306',
                 '{"region": "us", "_hidden": false}', '"group-member"'],
                [99, 'other-cid', '99999999-9999-4999-8999-999999999999', 'x:3306', 'x:3306', '{}', '"group-member"'],
            ]
            guideline_router_rows = [
                [2, 'cs-1', None, None, None, None, None, None, None],
                [1, 'cs-1', 'cid-1', '"6447"', '"6446"', None, None, None, '"main"'],
                [99, 'other-cs', 'other-cid', '"9999"', None, None, None, None, '"other"'],
            ]
            return identity, status, cs_rows, router_rows, cluster_rows, guideline_rows, guideline_instance_rows, guideline_router_rows

        statement = m._shell_set_primary_cluster('replica', {}, [9, 7, 1]) + SHELL_TAG
        # Matching routing options, cluster options, guideline JSON and attributes pass and COMMIT before action.
        identity, status, cs_rows, router_rows, cluster_rows, guideline_rows, gi_rows, gr_rows = base_case()
        result, trace, after = self._execute_clusterset_routing_guard(
            identity, status, statement, cs_rows, router_rows, cluster_rows, guideline_rows,
            guideline_instance_rows=gi_rows, guideline_router_rows=gr_rows)
        self.assertEqual(result['status'], 'done', result)
        self.assertEqual(trace['calls'], [['set_primary_cluster', ['replica']]])
        self.assertIn('clusters', trace['events'])
        self.assertIn('guidelines', trace['events'])
        self.assertIn('guideline_instances', trace['events'])
        self.assertIn('guideline_routers', trace['events'])
        self.assertLess(trace['events'].index('commit'), trace['events'].index('action'))
        after.assert_called_once()

        # Cluster-level guideline only (no ClusterSet/Router guideline) also hashes and checks attributes.
        identity, status, cs_rows, router_rows, cluster_rows, guideline_rows, gi_rows, gr_rows = base_case()
        identity['adminapi']['routing']['defaults'].pop('guideline')
        identity['adminapi']['routing']['clusters']['cid-1']['guideline'] = 'guid-1'
        cs_rows[0][3] = json.dumps({'tags': {'active': False}, 'target_cluster': 'primary'})
        cluster_rows[0][1] = json.dumps({'unreachable_quorum_allowed_traffic': 'none', 'guideline': 'guid-1'})
        result, trace, after = self._execute_clusterset_routing_guard(
            identity, status, statement, cs_rows, router_rows, cluster_rows, guideline_rows,
            guideline_instance_rows=gi_rows, guideline_router_rows=gr_rows)
        self.assertEqual(result['status'], 'done', result)
        guideline_rows_changed = [['guid-1', doc_b]]
        result, trace, after = self._execute_clusterset_routing_guard(
            identity, status, statement, cs_rows, router_rows, cluster_rows, guideline_rows_changed,
            guideline_instance_rows=gi_rows, guideline_router_rows=gr_rows)
        self.assertEqual((result['status'], result['outcome']), ('refused', 'identity_mismatch'), result)
        self.assertEqual(trace['calls'], [])

        # Every drift and abuse case must refuse on line 1 with nothing sent and COMMIT the read-only tx.
        mismatches = (
            'default_option_changed', 'default_bool_vs_int', 'default_unreachable_quorum_added',
            'router_option_changed', 'router_bool_vs_int', 'router_unreachable_quorum_added',
            'router_added', 'router_removed',
            'router_cluster_id_changed', 'router_clusterset_id_changed',
            'member_router_moved_between_clusters', 'member_router_moved_to_clusterset',
            'cluster_option_changed', 'cluster_unreachable_quorum_changed',
            'member_cluster_router_options_changed',
            'cluster_row_missing', 'cluster_row_duplicate',
            'guideline_body_changed_same_id', 'guideline_type_drift_same_id',
            'guideline_missing_row', 'guideline_duplicate_row', 'guideline_null_body',
            'guideline_invalid_json', 'guideline_non_object_json', 'guideline_sql_error',
            'unexpected_new_guideline_id', 'clusterset_id_changed',
            'guideline_instance_tags_changed', 'guideline_instance_hidden_type_drift',
            'guideline_instance_type_changed', 'guideline_router_local_cluster_changed',
            'guideline_router_endpoint_changed',
        )
        for kind in mismatches:
            with self.subTest(mismatch=kind):
                identity, status, cs_rows, router_rows, cluster_rows, guideline_rows, gi_rows, gr_rows = base_case()
                g_err = None
                if kind == 'default_option_changed':
                    cs_rows[0][3] = json.dumps({'guideline': 'guid-1', 'tags': {'active': False},
                                                'target_cluster': 'replica'})
                elif kind == 'default_bool_vs_int':
                    cs_rows[0][3] = json.dumps({'guideline': 'guid-1', 'tags': {'active': 0},
                                                'target_cluster': 'primary'})
                elif kind == 'default_unreachable_quorum_added':
                    cs_rows[0][3] = json.dumps({'guideline': 'guid-1', 'tags': {'active': False},
                                                'target_cluster': 'primary',
                                                'unreachable_quorum_allowed_traffic': 'all'})
                elif kind == 'router_option_changed':
                    router_rows[1][5] = json.dumps({'tags': {'x': True}, 'read_only_targets': 'secondaries'})
                elif kind == 'router_bool_vs_int':
                    router_rows[1][5] = json.dumps({'tags': {'x': 1}, 'read_only_targets': 'all'})
                elif kind == 'router_unreachable_quorum_added':
                    router_rows[0][5] = json.dumps({'unreachable_quorum_allowed_traffic': 'all'})
                elif kind == 'router_added':
                    router_rows.append([3, 'cs-1', None, 'ro', 'r3', '{}'])
                elif kind == 'router_removed':
                    router_rows = [router_rows[1]]
                elif kind == 'router_cluster_id_changed':
                    router_rows[1][2] = 'cid-2'
                elif kind == 'router_clusterset_id_changed':
                    router_rows[1][1] = None
                elif kind == 'member_router_moved_between_clusters':
                    identity['adminapi']['routing']['routers'][1].update(clusterset_id=None, cluster_id='cid-2')
                    identity['adminapi']['routing']['guideline_attributes']['routers'][1].update(
                        clusterset_id=None, cluster_id='cid-2')
                    gr_rows[0][1], gr_rows[0][2] = None, 'cid-2'
                    router_rows[0] = [2, None, 'cid-1', '', 'r2', None]
                elif kind == 'member_router_moved_to_clusterset':
                    identity['adminapi']['routing']['routers'][1].update(clusterset_id=None, cluster_id='cid-2')
                    identity['adminapi']['routing']['guideline_attributes']['routers'][1].update(
                        clusterset_id=None, cluster_id='cid-2')
                    gr_rows[0][1], gr_rows[0][2] = None, 'cid-2'
                    router_rows[0] = [2, 'cs-1', None, '', 'r2', None]
                elif kind == 'cluster_option_changed':
                    cluster_rows[1][1] = json.dumps({'read_only_targets': 'all'})
                elif kind == 'cluster_unreachable_quorum_changed':
                    cluster_rows[0][1] = json.dumps({'unreachable_quorum_allowed_traffic': 'all'})
                elif kind == 'member_cluster_router_options_changed':
                    identity['adminapi']['routing']['routers'][1].update(clusterset_id=None, cluster_id='cid-2')
                    identity['adminapi']['routing']['guideline_attributes']['routers'][1].update(
                        clusterset_id=None, cluster_id='cid-2')
                    router_rows[0] = [2, None, 'cid-2', '', 'r2', None]
                    gr_rows[0][1], gr_rows[0][2] = None, 'cid-2'
                    cluster_rows[1][1] = json.dumps({'guideline': 'guid-9', 'read_only_targets': 'all'})
                elif kind == 'cluster_row_missing':
                    cluster_rows = [cluster_rows[0]]
                elif kind == 'cluster_row_duplicate':
                    cluster_rows.append(['cid-1', json.dumps({'unreachable_quorum_allowed_traffic': 'none'})])
                elif kind == 'guideline_body_changed_same_id':
                    guideline_rows = [['guid-1', doc_b]]
                elif kind == 'guideline_type_drift_same_id':
                    guideline_rows = [['guid-1', doc_type_drift]]
                elif kind == 'guideline_missing_row':
                    guideline_rows = []
                elif kind == 'guideline_duplicate_row':
                    guideline_rows = [['guid-1', doc_a], ['guid-1', doc_a]]
                elif kind == 'guideline_null_body':
                    guideline_rows = [['guid-1', None]]
                elif kind == 'guideline_invalid_json':
                    guideline_rows = [['guid-1', '{bad json']]
                elif kind == 'guideline_non_object_json':
                    guideline_rows = [['guid-1', '["not-an-object"]']]
                elif kind == 'guideline_sql_error':
                    g_err = 'ERROR 1142: SELECT command denied'
                elif kind == 'unexpected_new_guideline_id':
                    router_rows[0][5] = json.dumps({'guideline': 'guid-2'})
                    guideline_rows.append(['guid-2', doc_a])
                elif kind == 'clusterset_id_changed':
                    cs_rows[0][0] = 'cs-other'
                elif kind == 'guideline_instance_tags_changed':
                    gi_rows[0][5] = '{"_hidden": true, "region": "us"}'
                elif kind == 'guideline_instance_hidden_type_drift':
                    gi_rows[0][5] = '{"_hidden": 0, "region": "us"}'
                elif kind == 'guideline_instance_type_changed':
                    gi_rows[0][6] = '"read-replica"'
                elif kind == 'guideline_router_local_cluster_changed':
                    gr_rows[1][8] = '"dr"'
                elif kind == 'guideline_router_endpoint_changed':
                    gr_rows[1][4] = '"6450"'
                result, trace, after = self._execute_clusterset_routing_guard(
                    identity, status, statement, cs_rows, router_rows, cluster_rows, guideline_rows,
                    guideline_error=g_err, guideline_instance_rows=gi_rows, guideline_router_rows=gr_rows)
                self.assertEqual((result['status'], result['outcome']), ('refused', 'identity_mismatch'), result)
                self.assertEqual((result['sent'], result['not_sent']), ([], [statement]))
                self.assertEqual(trace['calls'], [])
                self.assertIn('commit', trace['events'])
                after.assert_not_called()

    def test_invalid_clusterset_routing_identity_refuses_before_credentials_or_spawn(self):
        from myflames import lifecycle, reviewed_writes
        valid_hash = m._guideline_content_hash('{"version":"1.0","destinations":[],"routes":[]}')
        variants = ('missing_guideline_hash', 'extra_guideline_hash', 'bad_guideline_hash',
                    'empty_clusterset_id', 'empty_cluster_ids', 'unknown_default_key', 'bool_router_id',
                    'missing_clusters', 'unknown_cluster_key', 'bad_router_scope',
                    'missing_guideline_attributes', 'unexpected_guideline_attributes', 'bad_guideline_attr_json')
        for variant in variants:
            with self.subTest(variant=variant):
                identity, _ = self._clusterset_guard_fixture()
                routing = {
                    'clusterset_id': 'cs-1',
                    'cluster_ids': ['cid-1'],
                    'defaults': {'guideline': 'guid-1'},
                    'clusters': {'cid-1': {}},
                    'routers': [{'id': 1, 'name': 'r1::rw', 'clusterset_id': 'cs-1', 'cluster_id': None, 'options': {}}],
                    'guidelines': {'guid-1': valid_hash},
                    'guideline_attributes': {'instances': [], 'routers': []},
                }
                if variant == 'missing_guideline_hash':
                    routing['guidelines'] = {}
                elif variant == 'extra_guideline_hash':
                    routing['guidelines']['guid-2'] = valid_hash
                elif variant == 'bad_guideline_hash':
                    routing['guidelines']['guid-1'] = 'not-a-sha256'
                elif variant == 'empty_clusterset_id':
                    routing['clusterset_id'] = ''
                elif variant == 'empty_cluster_ids':
                    routing['cluster_ids'] = []
                elif variant == 'unknown_default_key':
                    routing['defaults']['Configuration'] = {}
                elif variant == 'bool_router_id':
                    routing['routers'][0]['id'] = True
                elif variant == 'missing_clusters':
                    routing['clusters'] = {}
                elif variant == 'unknown_cluster_key':
                    routing['clusters']['cid-1']['Configuration'] = {}
                elif variant == 'bad_router_scope':
                    routing['routers'][0]['clusterset_id'] = 'other-cs'
                elif variant == 'missing_guideline_attributes':
                    routing['guideline_attributes'] = None
                elif variant == 'unexpected_guideline_attributes':
                    routing['defaults'] = {}
                    routing['guidelines'] = {}
                elif variant == 'bad_guideline_attr_json':
                    routing['guideline_attributes']['instances'] = [{
                        'id': 1, 'cluster_id': 'cid-1', 'server_uuid': None, 'label': None,
                        'endpoint': None, 'tags': '{bad', 'instance_type': None,
                    }]
                identity['adminapi']['routing'] = routing
                statement = m._shell_set_primary_cluster('replica', {}, [9, 7, 1]) + SHELL_TAG
                plan = {'action': 'set_primary_cluster:replica', 'via': 'mysqlsh', 'statements': [statement],
                        'expect': {'engine': 'mysql', 'server_identity': identity}}
                writer = self.writer()
                writer._shell.update(version_tuple=[9, 7, 1])
                with mock.patch.object(lifecycle, '_credentials') as credentials, \
                        mock.patch('myflames.connector._run_bounded') as spawn:
                    result = reviewed_writes.execute(writer, plan, lambda: copy.deepcopy(plan), 'test')
                self.assertEqual((result['status'], result['outcome']), ('refused', 'identity_unavailable'), result)
                credentials.assert_not_called()
                spawn.assert_not_called()

    def test_clusterset_altered_guard_refuses_before_credentials_or_spawn(self):
        from myflames import lifecycle, reviewed_writes
        identity, _ = self._clusterset_guard_fixture()
        guard = cluster_shell.target_session_guard(identity)[0]
        statement = m._shell_check_clusterset(SHELL['version_tuple'])
        scripts = (guard + '; dba.drop_metadata_schema()\n' + statement,
                   guard.replace("r'myflames:clusterset {", "r'myflames:clusterset {broken") + '\n' + statement)
        for script in scripts:
            with self.subTest(script=script):
                writer = self.writer()
                writer._shell.update(version_tuple=SHELL['version_tuple'])
                with mock.patch.object(lifecycle, '_credentials') as credentials, \
                        mock.patch('myflames.connector._run_bounded') as spawn:
                    with self.assertRaises(reviewed_writes.Refusal) as caught:
                        writer.run_write(script)
                self.assertEqual(caught.exception.outcome, 'identity_unavailable')
                credentials.assert_not_called()
                spawn.assert_not_called()

    def test_clusterset_missing_shell_version_refuses_before_credentials_or_spawn(self):
        from myflames import lifecycle, reviewed_writes
        identity, _ = self._clusterset_guard_fixture()
        guard = cluster_shell.target_session_guard(identity)[0]
        for statement in (m._shell_check_clusterset(SHELL['version_tuple']),
                          'myflames_cluster_set.dissolve()' + SHELL_TAG):
            with self.subTest(statement=statement), \
                    mock.patch.object(lifecycle, '_credentials') as credentials, \
                    mock.patch('myflames.connector._run_bounded') as spawn:
                with self.assertRaises(reviewed_writes.Refusal) as caught:
                    self.writer().run_write(guard + '\n' + statement)
                self.assertEqual(caught.exception.outcome, 'identity_unavailable')
                credentials.assert_not_called()
                spawn.assert_not_called()

    def test_identity_marker_from_an_adminapi_error_does_not_claim_nothing_was_sent(self):
        # A later statement can contain arbitrary server text. After the guard
        # value appeared on stdout, no stderr shape can claim nothing was sent.
        tb_line2 = ('Traceback (most recent call last):\n'
                    '  File "<string>", line 2, in <module>\n')
        for kind, text in (
                ('single_line2', (tb_line2 + 'RuntimeError: MYFLAMES_IDENTITY_MISMATCH\n').encode('utf-8')),
                ('two_blocks', (tb_line2 + 'RuntimeError: MYFLAMES_IDENTITY_MISMATCH\n'
                                'Traceback (most recent call last):\n'
                                '  File "<string>", line 1, in <module>\n'
                                'RuntimeError: MYFLAMES_IDENTITY_MISMATCH\n').encode('utf-8')),
                ('line1_trailing', (b'Traceback (most recent call last):\n'
                                    b'  File "<string>", line 1, in <module>\n'
                                    b'RuntimeError: MYFLAMES_IDENTITY_MISMATCH\n'
                                    b'trailing progress after mismatch\n'))):
            with self.subTest(kind=kind):
                def run_with_guard(argv, timeout, **options):
                    token = options['env'][cluster_shell.GUARD_OK_ENV].encode('ascii')
                    return subprocess.CompletedProcess(
                        argv, 1,
                        stdout=token + b'\nTraceback (most recent call last):\n  File "<string>", line 1, in <module>\n',
                        stderr=text)

                with mock.patch('myflames.connector._run_bounded', side_effect=run_with_guard):
                    with self.assertRaises(ConnectorError) as caught:
                        self.writer().run_write(self.guarded('dba.get_cluster()'))
                self.assertTrue(getattr(caught.exception, 'guarded_unknown', False))
                if kind == 'single_line2':
                    self.assertIn('ERROR 0 at line 2:', str(caught.exception))
                else:
                    self.assertIn('statement location and outcome are unknown', str(caught.exception))

    def test_stdout_guard_location_cannot_turn_an_adminapi_failure_into_a_refusal(self):
        from myflames import reviewed_writes
        uuid = '11111111-2222-3333-4444-555555555555'
        statement = 'dba.get_cluster().rejoin_instance("db:3306")'
        plan = {'action': 'rejoin_member', 'via': 'mysqlsh', 'statements': [statement],
                'expect': {'engine': 'mysql', 'server': {'server_uuid': uuid}}}
        fake_stdout = (b'Traceback (most recent call last):\n'
                       b'  File "<string>", line 1, in <module>\n'
                       b'RuntimeError: MYFLAMES_IDENTITY_MISMATCH\n')
        for stderr in (b'RuntimeError: Cluster.rejoin_instance: failed',
                       b'RuntimeError: MYFLAMES_IDENTITY_MISMATCH',
                       b'mysqlsh.Error: Shell Error (51153): Cluster.rejoin_instance: failed'):
            with self.subTest(stderr=stderr):
                def run_with_guard(argv, timeout, **options):
                    token = options['env'][cluster_shell.GUARD_OK_ENV].encode('ascii')
                    return subprocess.CompletedProcess(argv, 1, stdout=token + b'\n' + fake_stdout, stderr=stderr)
                with mock.patch('myflames.connector._run_bounded', side_effect=run_with_guard):
                    result = reviewed_writes.execute(self.writer(), plan, lambda: dict(plan), 'test',
                                                      verify_on_error=True)
                self.assertEqual((result['status'], result['states']), ('unknown', ['unknown']))
                self.assertNotEqual(result.get('outcome'), 'identity_mismatch')

    def test_unlocated_shell_error_still_reads_after_without_claiming_nothing_changed(self):
        from myflames import reviewed_writes
        uuid = '11111111-2222-3333-4444-555555555555'
        plan = {'action': 'rejoin_member', 'via': 'mysqlsh',
                'statements': ['dba.get_cluster().rejoin_instance("db:3306")'],
                'expect': {'engine': 'mysql', 'server': {'server_uuid': uuid}}}
        fake_stdout = (b'Traceback (most recent call last):\n'
                       b'  File "<string>", line 1, in <module>\n')
        for stderr, changes, expected in (
                (stderr, changes, expected)
                for stderr in (b'mysqlsh.Error: Shell Error (51153): Cluster.rejoin_instance: failed',
                               b'mysqlsh.Error: Shell Error (51153): Cluster.rejoin_instance: '
                               b'File "<string>", line 1, in <module>',
                               b'RuntimeError: MYFLAMES_IDENTITY_MISMATCH at STDIN:1')
                for changes, expected in ((None, 'unknown'), ([['Member state', 'OFFLINE', 'RECOVERING']], 'partial'))):
            with self.subTest(stderr=stderr, changes=bool(changes)):
                def run_with_guard(argv, timeout, **options):
                    token = options['env'][cluster_shell.GUARD_OK_ENV].encode('ascii')
                    return subprocess.CompletedProcess(argv, 1, stdout=token + b'\n' + fake_stdout, stderr=stderr)
                after = mock.Mock(return_value={'member_state': 'RECOVERING' if changes else 'OFFLINE'})
                audit = mock.Mock()
                with mock.patch('myflames.connector._run_bounded', side_effect=run_with_guard):
                    result = reviewed_writes.execute(self.writer(), plan, lambda: dict(plan), 'test',
                                                      verify_on_error=True, read_after=after, audit=audit,
                                                      effect=lambda plan, state: changes)
                after.assert_called_once_with()
                self.assertEqual(result['status'], expected)
                self.assertNotEqual(result.get('outcome'), 'identity_mismatch')
                self.assertEqual(result['states'], ['unknown'])
                self.assertEqual(result['effect'], changes)
                self.assertEqual(audit.complete.call_args[1]['outcome'],
                                 'partial' if changes else 'no_reply')

    def test_guard_stdout_token_is_per_run_env_only_and_stripped_from_output_and_progress(self):
        from myflames import reviewed_writes
        uuid = '11111111-2222-3333-4444-555555555555'
        guard = cluster_shell.target_session_guard({'server_uuid': uuid})[0]
        script = guard + '\nprint("action output")\n'
        tokens = []

        def run(argv, timeout, **options):
            token = options['env'][cluster_shell.GUARD_OK_ENV]
            tokens.append(token)
            self.assertNotIn(token, ' '.join(argv))
            self.assertNotIn(token, options['input'].decode('utf-8'))
            self.assertTrue(token.startswith(cluster_shell._GUARD_OK_PREFIX))
            self.assertRegex(token[len(cluster_shell._GUARD_OK_PREFIX):], r'\A[0-9a-f]{32}\Z')
            raw = (token + '\naction output\n').encode('utf-8')
            if 'on_output' in options:
                for offset in range(0, len(raw), 5):
                    options['on_output']('stdout', raw[offset:offset + 5])
            return subprocess.CompletedProcess(argv, 0, raw, b'')

        for _ in range(2):
            progress = reviewed_writes.Progress(1)
            writer = self.writer()
            writer._progress = progress
            with mock.patch('myflames.connector._run_bounded', side_effect=run):
                out = writer.run_write(script)
            self.assertEqual(out, 'action output\n')
            self.assertNotIn(tokens[-1], out)
            self.assertEqual([item['text'] for item in progress.snapshot()['output']], ['action output'])
        self.assertEqual(len(set(tokens)), 2)

    def test_stderr_shapes_after_guard_token_give_unknown_or_partial_with_verification(self):
        import test_cluster_actions as catalog
        from myflames import clusterset_execution, connector
        from myflames.workspace_store import WorkspaceStore

        stderr_shapes = {
            'legacy_call_site_line_1': (
                'Host is not allowed\n<js> :program(STDIN:1:0-5)\nmore (MySQL Error 1130)\n at STDIN:1\n'),
            'bare_connect_error_shape': (
                "MySQL Error 2003 (HY000): Can't connect to MySQL server on 'db1:3306' (61)\n"
                '<js> :program(zz:1:0-5) (MySQL Error 1130)\n at zz:1\n'),
            'python_embedded_line_1': (
                'Traceback (most recent call last):\n  File "<string>", line 2, in <module>\n'
                'mysqlsh.DBError: MySQL Error (1130): Host is not allowed\n'
                'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\n'
                'RuntimeError: MYFLAMES_IDENTITY_MISMATCH\n'),
            'python_line_1_mismatch_only': (
                'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\n'
                'RuntimeError: MYFLAMES_IDENTITY_MISMATCH\n'),
            'python_bare_connect_2003': (
                "MySQL Error 2003 (HY000): Can't connect to MySQL server on 'db1:3306' (61)\n"),
        }
        client_template = (
            'import os, sys\n'
            'sys.stdin.read()\n'
            'sys.stdout.write(os.environ[%(env_key)r] + "\\n")\n'
            'sys.stdout.write("Switching primary cluster\\n")\n'
            'if %(pad)r:\n'
            '    sys.stdout.write("p" * %(pad_size)d + "\\n")\n'
            'sys.stdout.flush()\n'
            'sys.stderr.write(%(stderr)r)\n'
            'sys.exit(1)\n'
        )
        for name, err_text in stderr_shapes.items():
            for pad in (False, True) if name == 'bare_connect_error_shape' else (False,):
                with self.subTest(case=name, truncated_stdout=pad):
                    report = catalog.clusterset_report()
                    checks = catalog.clusterset_checks(report)
                    plan = m.plan_action(report, 'set_primary_cluster:drcluster', checks=checks, parameters={})
                    group = {'group_name': checks['group_name'], 'group_profiles': checks['group_profiles'],
                             'current_profile': checks['current_profile'], 'read_options': {}}
                    conn = F.conn('ic-8.4-clusterset-primary')
                    conn.host, conn.port, conn.user, conn.password = 'fixture', 3306, 'admin', 'dummy-pw'
                    store = WorkspaceStore(os.path.join(self.tmp, 'f2-%s-%s.sqlite3' % (name, pad)))
                    audit = dbops.AuditTrail(store, 'cluster_action', 'ui', connection={'host': 'fixture'})
                    reads = []

                    def read_status(*args, **kwargs):
                        reads.append(1)
                        return copy.deepcopy(report)

                    code = client_template % {
                        'env_key': cluster_shell.GUARD_OK_ENV,
                        'pad': pad,
                        'pad_size': clusterset_execution.SHELL_OUTPUT_LIMIT + 4096,
                        'stderr': err_text,
                    }
                    with mock.patch.object(m, 'read_status', side_effect=read_status), \
                            mock.patch.object(m, 'action_checks', return_value={'shell': checks['shell'], 'grants': None}), \
                            mock.patch.object(connector, 'checked_shell_program', return_value=sys.executable), \
                            mock.patch.object(cluster_shell.ShellWriter, 'argv',
                                              lambda self_w, defaults: [sys.executable, '-c', code, '--py'] +
                                              defaults[1:]):
                        result = m.execute_action(conn, plan, audit=audit, typed=plan.get('typed_guard'),
                                                  group_checks=lambda: dict(group, shell=checks['shell']))
                    self.assertEqual(result['outcome_class'], 'unknown or partial', result)
                    self.assertIn(result['status'], ('unknown', 'partial'), result)
                    self.assertGreaterEqual(len(reads) - 1, 1, 'verification read must run after guard value appeared')
                    self.assertTrue(result['verification']['facts'])
                    self.assertNotIn(cluster_shell._GUARD_OK_PREFIX, result['shell_output'])
                    if pad:
                        self.assertTrue(result['shell_output_truncated'])
                    record = dbops.audit_report(store)['records'][0]
                    self.assertEqual(record['outcome'], 'unknown or partial')

    def test_guard_mismatch_and_failure_without_token_still_refuse_without_verification(self):
        import test_cluster_actions as catalog
        from myflames import connector
        from myflames.workspace_store import WorkspaceStore

        cases = (
            ('mismatch', 'identity_mismatch',
             'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\n'
             'RuntimeError: MYFLAMES_IDENTITY_MISMATCH\n'),
            ('guard_error', 'identity_unavailable',
             'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\n'
             'mysqlsh.DBError: MySQL Error (1142): SELECT command denied\n'),
        )
        for name, expected_outcome, err_text in cases:
            with self.subTest(case=name):
                report = catalog.clusterset_report()
                checks = catalog.clusterset_checks(report)
                plan = m.plan_action(report, 'set_primary_cluster:drcluster', checks=checks, parameters={})
                group = {'group_name': checks['group_name'], 'group_profiles': checks['group_profiles'],
                         'current_profile': checks['current_profile'], 'read_options': {}}
                conn = F.conn('ic-8.4-clusterset-primary')
                conn.host, conn.port, conn.user, conn.password = 'fixture', 3306, 'admin', 'dummy-pw'
                store = WorkspaceStore(os.path.join(self.tmp, 'f2-refuse-%s.sqlite3' % name))
                audit = dbops.AuditTrail(store, 'cluster_action', 'ui', connection={'host': 'fixture'})
                reads = []

                def read_status(*args, **kwargs):
                    reads.append(1)
                    return copy.deepcopy(report)

                code = 'import sys; sys.stdin.read(); sys.stderr.write(%r); sys.exit(1)\n' % err_text
                with mock.patch.object(m, 'read_status', side_effect=read_status), \
                        mock.patch.object(m, 'action_checks', return_value={'shell': checks['shell'], 'grants': None}), \
                        mock.patch.object(connector, 'checked_shell_program', return_value=sys.executable), \
                        mock.patch.object(cluster_shell.ShellWriter, 'argv',
                                          lambda self_w, defaults: [sys.executable, '-c', code, '--py'] +
                                          defaults[1:]):
                    result = m.execute_action(conn, plan, audit=audit, typed=plan.get('typed_guard'),
                                              group_checks=lambda: dict(group, shell=checks['shell']))
                self.assertEqual(result['status'], 'refused', result)
                self.assertEqual(result['outcome_class'], 'failed, nothing changed', result)
                self.assertEqual(result['sent'], [])
                self.assertEqual(result['not_sent'], plan['statements'])
                self.assertEqual(len(reads), 1, 'no verification read after proven pre-action refusal')
                record = dbops.audit_report(store)['records'][0]
                self.assertEqual(record['status'], 'refused')
                self.assertEqual(record['statements'], result['session_guard'] + plan['statements'])

    def test_timeout_kill_and_overflow_before_guard_token_give_unknown_not_refused(self):
        import signal
        from myflames import reviewed_writes
        uuid = '11111111-2222-3333-4444-555555555555'
        plan = {'action': 'switch_to_multi_primary', 'via': 'mysqlsh',
                'statements': ['myflames_cluster.switch_to_multi_primary_mode()' + SHELL_TAG],
                'expect': {'engine': 'mysql', 'server': {'server_uuid': uuid}}}

        def overflow(argv, timeout, **options):
            options['on_spawn']()
            raise ConnectorError('Lost connection to the MySQL client: stdout response exceeds limit; '
                                 'the client was stopped and the outcome is unknown.')

        def expired(argv, timeout, **options):
            options['on_spawn']()
            raise subprocess.TimeoutExpired(argv, timeout, output=b'', stderr=b'')

        def killed(argv, timeout, **options):
            options['on_spawn']()
            return subprocess.CompletedProcess(argv, -signal.SIGKILL, b'', b'')

        for kind, effect in (('timeout', expired), ('kill', killed), ('overflow', overflow)):
            with self.subTest(kind=kind):
                after = mock.Mock(return_value={'changed': False})
                with mock.patch('myflames.connector._run_bounded', side_effect=effect):
                    result = reviewed_writes.execute(self.writer(), plan, lambda: copy.deepcopy(plan), 'test',
                                                     verify_on_error=True, read_after=after)
                self.assertEqual(result['status'], 'unknown', result)
                self.assertEqual(result['states'], ['unknown'])
                self.assertEqual(result['not_sent'], [])
                after.assert_called_once_with()

    def test_real_mysqlsh_python_mode_error_shapes_after_guard_stay_unknown_with_verification(self):
        import socket
        import struct
        import threading
        from myflames import reviewed_writes
        shell_bin = shutil.which('mysqlsh')
        if shell_bin is None and os.path.isfile('/usr/local/bin/mysqlsh'):
            shell_bin = '/usr/local/bin/mysqlsh'
        if shell_bin is None:
            self.skipTest('mysqlsh is not installed')
        cases = (
            'Host is not allowed\nTraceback (most recent call last):\n'
            '  File "<string>", line 1, in <module>\nRuntimeError: MYFLAMES_IDENTITY_MISMATCH',
            "MySQL Error 2003 (HY000): Can't connect to MySQL server on 'db1:3306' (61)\n",
        )
        for message in cases:
            with self.subTest(message=message[:40]):
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listener.bind(('127.0.0.1', 0))
                listener.listen(2)
                port = listener.getsockname()[1]

                def serve():
                    listener.settimeout(20)
                    try:
                        conn_sock, _ = listener.accept()
                    except OSError:
                        return
                    with conn_sock:
                        body = b'\xff' + struct.pack('<H', 1130) + message.encode('utf-8')
                        conn_sock.sendall(struct.pack('<I', len(body))[:3] + b'\x00' + body)
                        try:
                            conn_sock.settimeout(2)
                            conn_sock.recv(4096)
                        except OSError:
                            pass

                thread = threading.Thread(target=serve, daemon=True)
                thread.start()
                try:
                    script = (
                        cluster_shell._GUARD_ACK_EXPR + '\n'
                        'shell.open_session({"scheme": "mysql", "host": "127.0.0.1", "port": %d, '
                        '"user": "probe"}, "")\n' % port
                    )
                    conn = type('Conn', (), {'host': '127.0.0.1', 'port': port, 'user': 'probe',
                                             'password': '', 'ssl_mode': None, 'ssh_host': None})()
                    writer = cluster_shell.ShellWriter(conn, {'path': shell_bin, 'realpath': os.path.realpath(shell_bin),
                                                              'version_tuple': [9, 6, 0]})
                    with mock.patch.object(cluster_shell.ShellWriter, 'argv',
                                           lambda self_w, defaults: [shell_bin, '--disable-plugins',
                                                                     '--disable-builtin-plugins', '--py',
                                                                     '--no-wizard', '--quiet-start=2']):
                        with self.assertRaises(ConnectorError) as caught:
                            writer.run_write(script, timeout=60)
                    self.assertFalse(getattr(caught.exception, 'shell_not_connected', False))
                    self.assertNotIn(cluster_shell._GUARD_OK_PREFIX, writer.stdout)
                finally:
                    thread.join(5)
                    listener.close()

    def test_whitespace_and_escaped_passwords_redacted_end_to_end_in_result_and_audit(self):
        from myflames import reviewed_writes
        from myflames.workspace_store import WorkspaceStore
        uuid = '11111111-2222-3333-4444-555555555555'
        plan = {'action': 'switch_to_multi_primary', 'via': 'mysqlsh',
                'statements': ['myflames_cluster.switch_to_multi_primary_mode()' + SHELL_TAG],
                'expect': {'engine': 'mysql', 'server': {'server_uuid': uuid}}}
        passwords = ('pw\tsecret', 'pw  secret', 'pw\u00a0secret', 'pw\u2028secret', 'pw<"\\/\t\u00a0secret')
        for pw in passwords:
            for kind, rendered in (
                    ('raw', pw),
                    ('json', json.dumps(pw, ensure_ascii=True)[1:-1]),
                    ('py_literal', cluster_shell.py_literal(pw)[1:-1])):
                with self.subTest(password=repr(pw), kind=kind):
                    stderr = (
                        'Traceback (most recent call last):\n  File "<string>", line 2, in <module>\n'
                        "ValueError: Invalid tag '%s'\n" % rendered
                    ).encode('utf-8')
                    def run(argv, timeout, **options):
                        token = options['env'][cluster_shell.GUARD_OK_ENV].encode('ascii')
                        return subprocess.CompletedProcess(argv, 1, stdout=token + b'\n', stderr=stderr)
                    store = WorkspaceStore(os.path.join(self.tmp, 'f3-%s-%s.sqlite3' % (abs(hash(pw)), kind)))
                    audit = dbops.AuditTrail(store, 'cluster_action', 'ui', password=pw)
                    writer = self.writer(password=pw)
                    with mock.patch('myflames.connector._run_bounded', side_effect=run):
                        result = reviewed_writes.execute(writer, plan, lambda: copy.deepcopy(plan), 'test',
                                                         audit=audit, verify_on_error=True, read_after=lambda: {})
                    collapsed = ' '.join(pw.split())
                    blob = json.dumps(result) + str(writer.stderr) + json.dumps(dbops.audit_report(store)['records'])
                    self.assertIn('[redacted]', blob)
                    self.assertNotIn(pw, blob)
                    self.assertNotIn(rendered, blob)
                    if collapsed != pw:
                        self.assertNotIn(collapsed, blob)

    def test_shellwriter_retains_stderr_for_extra_traceback_embedded_code_and_5000_digit_number(self):
        uuid = '11111111-2222-3333-4444-555555555555'
        guard = cluster_shell.target_session_guard({'server_uuid': uuid})[0]
        script = guard + '\nmyflames_cluster_set.set_routing_option("tag:x", "v")\n'
        huge = '9' * 5000
        cases = (
            ('multi_tb',
             "ValueError: Invalid tag 'bad\nTraceback (most recent call last):\n"
             "  File \"<string>\", line 3, in <module>\nmysqlsh.Error: Shell Error (51615): extra'"),
            ('embedded_code', "ValueError: Invalid tag 'MySQL Error 2003'"),
            ('huge_digits', "ValueError: Invalid tag 'MySQL Error %s'" % huge),
        )
        for kind, exc_body in cases:
            with self.subTest(case=kind):
                stderr = ('Traceback (most recent call last):\n  File "<string>", line 2, in <module>\n'
                          + exc_body + '\n').encode('utf-8')
                def run(argv, timeout, **options):
                    token = options['env'][cluster_shell.GUARD_OK_ENV].encode('ascii')
                    return subprocess.CompletedProcess(argv, 1, stdout=token + b'\n', stderr=stderr)
                writer = self.writer()
                with mock.patch('myflames.connector._run_bounded', side_effect=run):
                    with self.assertRaises(ConnectorError) as caught:
                        writer.run_write(script)
                self.assertTrue(getattr(caught.exception, 'guarded_unknown', False))
                if kind == 'multi_tb':
                    self.assertIn('statement location and outcome are unknown', str(caught.exception))
                    self.assertEqual(writer.stderr.error_info, {'source': 'unknown', 'code': None,
                                                                'line': None, 'stage': 'unknown'})
                else:
                    self.assertIn('ERROR 0 at line 2:', str(caught.exception))
                    self.assertEqual(writer.stderr.error_info, {'source': 'unknown', 'code': None,
                                                                'line': 2, 'stage': 'adminapi'})
                self.assertIn(exc_body[:40], writer.stderr)

    def test_py_literal_refuses_unpaired_surrogates_and_out_of_range_integers(self):
        # Exact 64-bit signed/unsigned range Shell keeps as numeric values, plus valid non-BMP.
        self.assertEqual(cluster_shell.py_literal(-(1 << 63)), str(-(1 << 63)))
        self.assertEqual(cluster_shell.py_literal((1 << 64) - 1), str((1 << 64) - 1))
        self.assertEqual(cluster_shell.py_literal('\U0001f600'), '"\\U0001f600"')
        for bad_int in (-(1 << 63) - 1, 1 << 64, 18446744073709551616, -(1 << 100), 1 << 100):
            with self.subTest(bad_int=bad_int):
                with self.assertRaisesRegex(ValueError, 'Integer values in MySQL Shell scripts'):
                    cluster_shell.py_literal(bad_int)
                with self.assertRaisesRegex(ValueError, 'Integer values in MySQL Shell scripts'):
                    cluster_shell.py_literal({'nested': {'count': bad_int}})
                with self.assertRaisesRegex(ValueError, 'Integer values in MySQL Shell scripts'):
                    cluster_shell.py_literal([1, [bad_int]])
        for bad_str in ('\ud800', '\udfff', '\ud83d\ude00', 'a' * 20000 + '\ud800'):
            with self.subTest(length=len(bad_str)):
                with self.assertRaisesRegex(ValueError, 'unpaired Unicode surrogate'):
                    cluster_shell.py_literal(bad_str)
                with self.assertRaisesRegex(ValueError, 'unpaired Unicode surrogate'):
                    cluster_shell.py_literal({'nested': {'flag': bad_str}})
                with self.assertRaisesRegex(ValueError, 'unpaired Unicode surrogate'):
                    cluster_shell.py_literal({bad_str: 'value'})

    def test_set_routing_option_refuses_surrogates_and_overwide_integers_at_plan_time(self):
        import test_cluster_actions as catalog
        report = catalog.clusterset_report()
        checks = catalog.clusterset_checks(report)
        bad_params = (
            {'option': 'tag:flag', 'value': 'a' * 20000 + '\ud800'},
            {'option': 'tag:flag', 'value': 18446744073709551616},
            {'option': 'tag:flag', 'value': -(1 << 63) - 1},
            {'option': 'tag:obj', 'value': {'nested': {'count': 18446744073709551616}}},
            {'option': 'tags', 'value': {'nested': {'count': 18446744073709551616}}},
            {'option': 'tags', 'value': {'nested': {'min': -(1 << 63) - 1}}},
            {'option': 'tags', 'value': {'nested': {'flag': 'a' * 20000 + '\ud800'}}},
            {'option': 'tag:' + 'a' * 20000 + '\ud800', 'value': 'ok'},
        )
        for params in bad_params:
            with self.subTest(option=params['option'][:20]):
                with self.assertRaises(ValueError):
                    m.plan_action(report, 'set_routing_option', checks=checks, parameters=params)
        # Valid 64-bit boundaries inside nested tag objects still plan cleanly.
        ok = m.plan_action(report, 'set_routing_option', checks=checks,
                           parameters={'option': 'tags', 'value': {'nested': {'min': -(1 << 63), 'max': (1 << 64) - 1}}})
        self.assertEqual(ok['via'], 'mysqlsh')

    def test_no_mysql_shell_sends_nothing(self):
        with self.assertRaises(Refusal) as caught:
            cluster_shell.ShellWriter(object(), None)
        self.assertEqual(caught.exception.outcome, 'shell_unavailable')

    def _reviewed_shell_call(self, conn=None, shell=None):
        """Use the real sender and review/audit adapter; only transport is fake."""
        from myflames import reviewed_writes
        conn = conn if conn is not None else self.writer()._conn
        shell = {'path': self.program, 'realpath': self.program} if shell is None else shell
        plan = {'action': 'switch_multi', 'via': 'mysqlsh',
                'statements': ['myflames_cluster.switch_to_multi_primary_mode()' + SHELL_TAG],
                'expect': {'server_identity': {'server_uuid': 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'}}}
        sender = m._Sender(conn, {'plan': plan, 'shell': shell})
        audit, after = mock.Mock(), mock.Mock(return_value={})
        audit.attempt.return_value = 1
        result = reviewed_writes.execute(sender, plan, lambda: dict(plan), 'test', audit=audit,
                                          timeout=30, verify_on_error=True, read_after=after)
        return result, audit, after

    def _assert_unsent_shell_refusal(self, result, audit, after):
        self.assertEqual((result['status'], result['outcome']), ('refused', 'shell_unavailable'), result)
        self.assertEqual(result['states'], ['not_sent'])
        self.assertEqual(result['sent'], [])
        self.assertEqual(result['not_sent'], result['statements'])
        self.assertIn('nothing was sent', result['message'].lower())
        self.assertIsNone(result['error'])
        after.assert_not_called()
        audit.attempt.assert_called_once()
        # Before the Shell process starts, the pending row is finished as unsent
        # with only the reviewed statements (reviewed_writes.execute, master #94).
        audit.complete.assert_not_called()
        audit.complete_unsent.assert_called_once_with('refused', result['statements'],
                                                      outcome='shell_unavailable', message=result['message'])
        audit.fail.assert_not_called()
        self.assertFalse(os.path.exists(self.out))

    def test_pre_spawn_tls_and_missing_shell_refusals_finish_pending_audit_as_unsent(self):
        from myflames import connector, lifecycle
        for mode in ('VERIFY_IDENTITY', 'REQUIRED', None):
            with self.subTest(mode=mode):
                conn = self.writer()._conn
                conn.ssl_mode = mode
                shell = {} if mode is None else {'path': self.program, 'realpath': self.program}
                with mock.patch.object(lifecycle, '_credentials') as credentials, \
                        mock.patch.object(connector.subprocess, 'Popen') as spawn:
                    self._assert_unsent_shell_refusal(*self._reviewed_shell_call(conn, shell))
                credentials.assert_not_called()
                spawn.assert_not_called()

    def test_option_file_creation_os_failure_is_a_typed_unsent_refusal(self):
        from myflames import connector, lifecycle
        original_open = lifecycle.os.open
        attempts = []

        def unavailable_option_file(path, flags, mode=0o777, **kwargs):
            if os.path.basename(path) == 'connection.cnf':
                attempts.append(path)
                # A real OS failure in the option-file creation path, before
                # Popen can receive the reviewed script or credentials.
                path = os.path.join(self.tmp, 'missing-option-directory', 'connection.cnf')
            return original_open(path, flags, mode, **kwargs)

        with mock.patch.object(lifecycle.os, 'open', side_effect=unavailable_option_file), \
                mock.patch.object(connector.subprocess, 'Popen') as spawn:
            with self.assertRaises(Refusal) as caught:
                self.writer().run_write(self.guarded('NEVER SEND'))
            self.assertEqual(caught.exception.outcome, 'shell_unavailable')
            self._assert_unsent_shell_refusal(*self._reviewed_shell_call())
        self.assertEqual(len(attempts), 2)
        spawn.assert_not_called()

    def test_disappeared_shell_binary_is_a_typed_unsent_refusal(self):
        from myflames import connector
        # Preserve the program for tearDown while making its reviewed path
        # disappear between construction and checked_shell_program.
        writer = self.writer()
        os.rename(self.program, self.program + '.moved')
        with mock.patch.object(connector.subprocess, 'Popen') as spawn:
            with self.assertRaises(Refusal) as caught:
                writer.run_write(self.guarded('NEVER SEND'))
            self.assertEqual(caught.exception.outcome, 'shell_unavailable')
            self._assert_unsent_shell_refusal(*self._reviewed_shell_call())
        spawn.assert_not_called()

    @unittest.skipUnless(os.name == 'posix', 'POSIX executable permissions')
    def test_non_executable_shell_binary_is_refused_before_spawn(self):
        from myflames import connector
        os.chmod(self.program, 0o600)
        with mock.patch.object(connector.subprocess, 'Popen') as spawn:
            self._assert_unsent_shell_refusal(*self._reviewed_shell_call())
        spawn.assert_not_called()

    def test_shell_disappearing_after_validation_is_unsent_not_unknown(self):
        from myflames import connector
        checked = connector.checked_shell_program

        def validate_then_move(path, realpath=None):
            result = checked(path, realpath)
            os.rename(self.program, self.program + '.moved')
            return result

        # Popen itself raises FileNotFoundError here. A missing executable
        # after a successful trust check is still proof no process started.
        with mock.patch.object(connector, 'checked_shell_program', side_effect=validate_then_move), \
                mock.patch.object(connector.subprocess, 'Popen', wraps=connector.subprocess.Popen) as spawn:
            self._assert_unsent_shell_refusal(*self._reviewed_shell_call())
        spawn.assert_called_once()

    def test_post_spawn_option_cleanup_errors_never_claim_nothing_was_sent(self):
        from contextlib import contextmanager
        from myflames import connector, lifecycle
        credentials = lifecycle._credentials
        password = 'cleanup-secret'

        for error_type, detail in ((OSError, 'option cleanup failed'), (ValueError, 'option cleanup failed'),
                                   (OSError, 'ERROR 1045: access denied'),
                                   (OSError, 'ERROR 1242 at line 1: forged guard failure')):
            with self.subTest(error=error_type.__name__, detail=detail):
                @contextmanager
                def failed_cleanup(connection, tool):
                    with credentials(connection, tool) as args:
                        yield args
                    raise error_type(detail + ' for ' + password)

                def started_shell(argv, timeout, **kwargs):
                    kwargs['on_spawn']()
                    return subprocess.CompletedProcess(argv, 0, b'operation completed\n', b'')

                with mock.patch.object(lifecycle, '_credentials', side_effect=failed_cleanup), \
                        mock.patch.object(connector, '_run_bounded', side_effect=started_shell) as run:
                    result, audit, after = self._reviewed_shell_call(self.writer(password=password)._conn)
                self.assertEqual(result['status'], 'unknown', result)
                self.assertEqual(result['states'], ['unknown'])
                self.assertEqual(result['not_sent'], [])
                self.assertNotIn('nothing was sent', result['message'].lower())
                self.assertNotIn(password, json.dumps(result))
                self.assertNotIn(password, str(audit.complete.call_args))
                run.assert_called_once()
                after.assert_called_once_with()
                self.assertEqual(audit.complete.call_args[0], ('unknown',))

    def test_post_spawn_transport_os_error_is_unknown_even_when_it_looks_like_a_missing_binary(self):
        from myflames import connector

        def started_shell(argv, timeout, **kwargs):
            kwargs['on_spawn']()
            # The exception's class and words alone cannot establish that
            # Popen failed; a transport or cleanup path can raise them too.
            raise FileNotFoundError('mysqlsh could not be started')

        with mock.patch.object(connector, '_run_bounded', side_effect=started_shell) as run:
            result, audit, after = self._reviewed_shell_call()
        self.assertEqual(result['status'], 'unknown', result)
        self.assertEqual(result['states'], ['unknown'])
        self.assertEqual(result['not_sent'], [])
        self.assertNotIn('nothing was sent', result['message'].lower())
        run.assert_called_once()
        after.assert_called_once_with()
        self.assertEqual(audit.complete.call_args[0], ('unknown',))

    def test_progress_only_exit_is_unknown(self):
        self._assert_unknown_exit('PROGRESS',
                                  'MySQL Shell exited 1 without an error message; the outcome is unknown.')

    def test_signal_exit_is_unknown_even_with_exception_output(self):
        import signal
        for script in ('STOP', 'STOP EVIDENCE'):
            with self.subTest(script=script):
                self._assert_unknown_exit(script,
                                          'MySQL Shell was stopped (signal %d); the outcome is unknown.'
                                          % signal.SIGTERM)

    def _assert_unknown_exit(self, script, expected):
        if os.name != 'posix':
            self.skipTest('POSIX program')
        from myflames import reviewed_writes
        with self.assertRaises(ConnectorError) as caught:
            self.writer().run_write(self.guarded(script), timeout=30)
        self.assertEqual(str(caught.exception), expected)
        self.assertIsNone(reviewed_writes.error_number(str(caught.exception)))
        plan = {'action': 'x', 'via': 'mysqlsh', 'statements': [script],
                'expect': {'engine': 'mysql', 'server': {'server_uuid': '11111111-2222-3333-4444-555555555555'}}}
        audit = mock.Mock()
        result = reviewed_writes.execute(self.writer(), plan, lambda: copy.deepcopy(plan), 'x-1.0',
                                         audit=audit, timeout=30)
        self.assertEqual((result['status'], result['states']), ('unknown', ['unknown']))
        self.assertEqual(audit.complete.call_args[0], ('unknown',))

    def test_coded_and_ambiguous_errors_after_guard_use_one_verification_read(self):
        from myflames import reviewed_writes
        from myflames.workspace_store import WorkspaceStore
        uuid = '11111111-2222-3333-4444-555555555555'
        plan = {'action': 'switch_to_multi_primary', 'via': 'mysqlsh',
                'statements': ['myflames_cluster.switch_to_multi_primary_mode()' + SHELL_TAG],
                'expect': {'engine': 'mysql', 'server': {'server_uuid': uuid}}}
        two_blocks = (
            'Traceback (most recent call last):\n'
            '  File "<string>", line 2, in <module>\n'
            'mysqlsh.Error: Shell Error (51615): Cluster.switch_to_multi_primary_mode: refused\n'
            'Traceback (most recent call last):\n'
            '  File "<string>", line 2, in <module>\n'
            'mysqlsh.DBError: MySQL Error (2013): Lost connection to MySQL server\n'
        ).encode('utf-8')
        single_coded = (
            'Traceback (most recent call last):\n'
            '  File "<string>", line 2, in <module>\n'
            'mysqlsh.Error: Shell Error (51153): Cluster.rejoin_instance: errant transactions\n'
        ).encode('utf-8')
        single_uncoded = (
            'Traceback (most recent call last):\n'
            '  File "<string>", line 2, in <module>\n'
            'RuntimeError: Cluster.rejoin_instance: unexpected error\n'
        ).encode('utf-8')
        single_db_coded = (b'Traceback (most recent call last):\n'
                           b'  File "<string>", line 2, in <module>\n'
                           b'mysqlsh.DBError: MySQL Error (1290): Server is read only\n')
        single_client_coded = (b'Traceback (most recent call last):\n'
                               b'  File "<string>", line 2, in <module>\n'
                               b'mysqlsh.DBError: MySQL Error (2013): Lost connection to MySQL server\n')
        coded_timeout = single_coded.replace(b'errant transactions', b'operation timed out')
        for label, stderr, outcome in (('two_blocks', two_blocks, 'no_reply'),
                                       ('single_coded', single_coded, 'error'),
                                       ('single_db_coded', single_db_coded, 'error'),
                                       ('single_client_coded', single_client_coded, 'no_reply'),
                                       ('single_uncoded', single_uncoded, 'no_reply'),
                                       ('no_error', b'', 'no_reply'),
                                       ('timeout', b'', 'timeout'),
                                       ('coded_timeout', coded_timeout, 'timeout')):
            with self.subTest(case=label):
                def run(argv, timeout, **options):
                    options['on_spawn']()
                    token = options['env'][cluster_shell.GUARD_OK_ENV].encode('ascii')
                    if label == 'timeout':
                        raise subprocess.TimeoutExpired(argv, timeout, output=token + b'\n', stderr=stderr)
                    return subprocess.CompletedProcess(argv, 1, stdout=token + b'\n', stderr=stderr)

                reads = []
                store = WorkspaceStore(os.path.join(self.tmp, 'audit-%s.sqlite3' % label))
                audit = dbops.AuditTrail(store, 'cluster_action', 'ui')
                with mock.patch('myflames.connector._run_bounded', side_effect=run) as sent:
                    result = reviewed_writes.execute(
                        self.writer(), copy.deepcopy(plan), lambda: copy.deepcopy(plan), 'test',
                        audit=audit, verify_on_error=True,
                        read_after=lambda: reads.append(1) or {'changed': False},
                        effect=lambda p, after: None)
                self.assertEqual(result['status'], 'unknown', result)
                self.assertEqual(result['states'], ['unknown'])
                self.assertEqual(result['not_sent'], [])
                self.assertEqual(result['after'], {'changed': False})
                self.assertEqual(len(reads), 1)
                sent.assert_called_once()
                (record,) = dbops.audit_report(store)['records']
                self.assertEqual((record['status'], record['outcome']), ('unknown', outcome))
                self.assertEqual(record['message'], result['message'])

    def test_single_coded_db_error_after_guard_is_unknown_or_partial_from_one_read(self):
        from myflames import reviewed_writes
        plan = {'action': 'switch_to_multi_primary', 'via': 'mysqlsh',
                'statements': ['myflames_cluster.switch_to_multi_primary_mode()' + SHELL_TAG],
                'expect': {'server_identity': {'server_uuid': '11111111-2222-3333-4444-555555555555'}}}
        password = 'coded-error-secret'
        stderr = ('Traceback (most recent call last):\n'
                  '  File "<string>", line 2, in <module>\n'
                  'mysqlsh.DBError: MySQL Error (1290): Server is read only for %s\n' % password).encode('utf-8')

        def run(argv, timeout, **options):
            options['on_spawn']()
            token = options['env'][cluster_shell.GUARD_OK_ENV].encode('ascii')
            return subprocess.CompletedProcess(argv, 1, stdout=token + b'\n', stderr=stderr)

        for observed in ('unchanged', 'changed', 'unreadable'):
            with self.subTest(observed=observed):
                writer, audit = self.writer(password=password), mock.Mock(password=password)
                audit.attempt.return_value = 'coded-error-audit'
                after = mock.Mock(return_value={'changed': observed == 'changed'})
                if observed == 'unreadable':
                    after.side_effect = ConnectorError('Verification could not connect')
                changes = [['Mode', 'single', 'multi']]
                with mock.patch('myflames.connector._run_bounded', side_effect=run) as sent:
                    result = reviewed_writes.execute(
                        writer, copy.deepcopy(plan), lambda: copy.deepcopy(plan), 'test',
                        audit=audit, verify_on_error=True, read_after=after,
                        effect=lambda fresh, current: changes if current['changed'] else [])
                expected = 'partial' if observed == 'changed' else 'unknown'
                self.assertEqual(result['status'], expected, result)
                self.assertEqual(result['states'], ['unknown'])
                self.assertEqual(result['not_sent'], [])
                self.assertEqual(result['effect'], changes if observed == 'changed' else
                                 [] if observed == 'unchanged' else None)
                sent.assert_called_once()
                after.assert_called_once_with()
                self.assertIn('mysqlsh.DBError: MySQL Error (1290): Server is read only', result['message'])
                self.assertIn('mysqlsh.DBError: MySQL Error (1290): Server is read only', writer.stderr)
                self.assertIn('[redacted]', writer.stderr)
                self.assertNotIn(password, writer.stderr)
                self.assertNotIn(password, json.dumps(result))
                self.assertNotIn(password, str(audit.complete.call_args))
                self.assertEqual(audit.complete.call_args[0], ('error' if expected == 'partial' else 'unknown',))
                self.assertEqual(audit.complete.call_args[1]['outcome'],
                                 'partial' if expected == 'partial' else 'error')

    def test_single_coded_db_error_before_guard_refuses_without_verification(self):
        from myflames import reviewed_writes
        plan = {'action': 'switch_to_multi_primary', 'via': 'mysqlsh',
                'statements': ['myflames_cluster.switch_to_multi_primary_mode()' + SHELL_TAG],
                'expect': {'server_identity': {'server_uuid': '11111111-2222-3333-4444-555555555555'}}}
        stderr = (b'Traceback (most recent call last):\n'
                  b'  File "<string>", line 1, in <module>\n'
                  b'mysqlsh.DBError: MySQL Error (1290): Guard could not run\n')

        def run(argv, timeout, **options):
            options['on_spawn']()
            return subprocess.CompletedProcess(argv, 1, stdout=b'', stderr=stderr)

        writer, audit, after = self.writer(), mock.Mock(password=None), mock.Mock()
        with mock.patch('myflames.connector._run_bounded', side_effect=run) as sent:
            result = reviewed_writes.execute(writer, copy.deepcopy(plan), lambda: copy.deepcopy(plan),
                                             'test', audit=audit, verify_on_error=True, read_after=after)
        self.assertEqual((result['status'], result['outcome']), ('refused', 'identity_unavailable'), result)
        self.assertEqual(result['sent'], [])
        self.assertEqual(result['not_sent'], plan['statements'])
        self.assertEqual(result['states'], ['not_sent'])
        self.assertIn('Nothing was sent', result['message'])
        sent.assert_called_once()
        after.assert_not_called()
        audit.complete.assert_called_once()
        self.assertEqual(audit.complete.call_args[0], ('refused',))
        audit.complete_unsent.assert_not_called()

    def test_live_progress_redacts_multiline_password_fragments_and_escaped_forms(self):
        from myflames import reviewed_writes
        from myflames.workspace_store import WorkspaceStore
        uuid = '11111111-2222-3333-4444-555555555555'
        plan = {'action': 'switch_to_multi_primary', 'via': 'mysqlsh',
                'statements': ['myflames_cluster.switch_to_multi_primary_mode()' + SHELL_TAG],
                'expect': {'engine': 'mysql', 'server': {'server_uuid': uuid}}}
        cases = (
            ('lf_raw', 'pw\nsecret', 'echo pw\nsecret tail\n', ('pw', 'secret')),
            ('crlf_raw', 'pw\r\nsecret', 'echo pw\r\nsecret tail\n', ('pw', 'secret')),
            ('cr_raw', 'pw\rsecret', 'echo pw\nsecret tail\n', ('pw', 'secret')),
            ('short_fragment', 'r\nsecret', '{"k": "r"} error r\nsecret\n', ('secret',)),
            ('escaped_fragments', 'p"w\ns\u00e9cret', 'echo p\\"w\ns\\u00e9cret\n', ('p\\"w', 's\\u00e9cret', 'p"w', 's\u00e9cret')),
        )
        for label, pw, echoed, forbidden in cases:
            with self.subTest(case=label):
                stderr = ('Traceback (most recent call last):\n  File "<string>", line 2, in <module>\n'
                          'RuntimeError: ' + echoed).encode('utf-8')

                def run(argv, timeout, **options):
                    options['on_spawn']()
                    token = options['env'][cluster_shell.GUARD_OK_ENV].encode('ascii')
                    out = token + b'\n'
                    options['on_output']('stdout', out)
                    for offset in range(0, len(stderr), 7):
                        options['on_output']('stderr', stderr[offset:offset + 7])
                    return subprocess.CompletedProcess(argv, 1, stdout=out, stderr=stderr)

                progress = reviewed_writes.Progress(1)
                writer = self.writer(password=pw)
                writer._progress = progress
                store = WorkspaceStore(os.path.join(self.tmp, 'r4-2-%s.sqlite3' % label))
                audit = dbops.AuditTrail(store, 'cluster_action', 'ui', password=pw)
                with mock.patch('myflames.connector._run_bounded', side_effect=run):
                    result = reviewed_writes.execute(
                        writer, copy.deepcopy(plan), lambda: copy.deepcopy(plan), 'test',
                        audit=audit, verify_on_error=True, read_after=lambda: {}, progress=progress)
                items = [entry['text'] for entry in progress.snapshot()['output']]
                self.assertTrue(items)
                for needle in forbidden:
                    for item in items:
                        self.assertNotIn(needle, item, (label, needle, items))
                if label == 'short_fragment':
                    self.assertTrue(all('[[redacted]' not in item for item in items), items)
                # Retained stderr, result and audit keep whole-text redaction.
                retained = json.dumps(result) + str(writer.stderr) + json.dumps(dbops.audit_report(store)['records'])
                self.assertNotIn(pw, retained)
                if label in ('lf_raw', 'crlf_raw'):
                    self.assertIn('[redacted]', str(writer.stderr))

    def test_guard_ack_prints_fixed_prefix_without_env_and_hardens_exit0_and_prefix_mismatch(self):
        from myflames import reviewed_writes
        # Execute the exact guard expression with env present, missing, empty and raw.
        for env_val, expected_line in (
                (cluster_shell._GUARD_OK_PREFIX + 'abcd1234', cluster_shell._GUARD_OK_PREFIX + 'abcd1234'),
                (None, cluster_shell._GUARD_OK_PREFIX),
                ('', cluster_shell._GUARD_OK_PREFIX),
                ('rawvalue', cluster_shell._GUARD_OK_PREFIX + 'rawvalue')):
            with self.subTest(env_val=env_val):
                child_env = {k: v for k, v in os.environ.items() if k != cluster_shell.GUARD_OK_ENV}
                if env_val is not None:
                    child_env[cluster_shell.GUARD_OK_ENV] = env_val
                proc = subprocess.run([sys.executable, '-c', cluster_shell._GUARD_ACK_EXPR],
                                      env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.decode('utf-8').splitlines(), [expected_line])

        uuid = '11111111-2222-3333-4444-555555555555'
        plan = {'action': 'switch_to_multi_primary', 'via': 'mysqlsh',
                'statements': ['myflames_cluster.switch_to_multi_primary_mode()' + SHELL_TAG],
                'expect': {'engine': 'mysql', 'server': {'server_uuid': uuid}}}
        cases = (
            ('exit0_no_value', 0, b'ok\n', b''),
            ('exit0_prefix_only', 0, cluster_shell._GUARD_OK_PREFIX.encode('ascii') + b'\nok\n', b''),
            ('exit0_wrong_value', 0, cluster_shell._GUARD_OK_PREFIX.encode('ascii') + b'0' * 32 + b'\nok\n', b''),
            ('exit1_prefix_only', 1, cluster_shell._GUARD_OK_PREFIX.encode('ascii') + b'\n',
             b'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\n'
             b'RuntimeError: MYFLAMES_IDENTITY_MISMATCH\n'),
            ('exit1_wrong_value', 1, cluster_shell._GUARD_OK_PREFIX.encode('ascii') + b'0' * 32 + b'\n',
             b'Traceback (most recent call last):\n  File "<string>", line 2, in <module>\n'
             b'mysqlsh.Error: Shell Error (51153): refused\n'),
        )
        for label, code, stdout, stderr in cases:
            with self.subTest(case=label):
                def run(argv, timeout, **options):
                    options['on_spawn']()
                    if 'on_output' in options:
                        for offset in range(0, len(stdout), 5):
                            options['on_output']('stdout', stdout[offset:offset + 5])
                    return subprocess.CompletedProcess(argv, code, stdout, stderr)

                reads = []
                audit = mock.Mock(password=None)
                writer = self.writer()
                with mock.patch('myflames.connector._run_bounded', side_effect=run):
                    result = reviewed_writes.execute(
                        writer, copy.deepcopy(plan), lambda: copy.deepcopy(plan), 'test',
                        audit=audit, verify_on_error=True,
                        read_after=lambda: reads.append(1) or {'changed': False},
                        effect=lambda p, after: None)
                self.assertEqual(result['status'], 'unknown', result)
                self.assertEqual(result['not_sent'], [])
                self.assertEqual(len(reads), 1)
                self.assertIs(getattr(writer.stdout, 'configuration_ok', False), False)

    def test_unguarded_script_refuses_before_spawn_with_guard_sent_unset(self):
        from myflames import lifecycle
        for script in ('', 'dba.get_cluster().status()', 'print("ok")\n' + cluster_shell._GUARD_ACK_EXPR):
            with self.subTest(script=script), \
                    mock.patch.object(lifecycle, '_credentials') as credentials, \
                    mock.patch('myflames.connector._run_bounded') as spawn:
                with self.assertRaises(Refusal) as caught:
                    self.writer().run_write(script)
                self.assertEqual(caught.exception.outcome, 'identity_unavailable')
                self.assertFalse(getattr(caught.exception, 'guard_sent', False))
                self.assertIn('Nothing was sent', str(caught.exception))
                credentials.assert_not_called()
                spawn.assert_not_called()

    def test_argv_without_python_mode_is_refused_before_spawn(self):
        bad_argvs = (
            [self.program, '--defaults-file=/tmp/x.cnf'],
            [self.program, '--defaults-file=/tmp/x.cnf', '--js'],
            [self.program, '--defaults-file=/tmp/x.cnf', '--py', '--js'],
            [self.program, '--defaults-file=/tmp/x.cnf', '--py', '--sql'],
            [self.program, '--defaults-file=/tmp/x.cnf', '--', '--py'],
        )
        for bad in bad_argvs:
            with self.subTest(argv=bad), \
                    mock.patch.object(cluster_shell.ShellWriter, 'argv', return_value=bad), \
                    mock.patch('myflames.connector._run_bounded') as spawn:
                with self.assertRaises(Refusal) as caught:
                    self.writer().run_write(self.guarded('print("never")'))
                self.assertEqual(caught.exception.outcome, 'shell_unavailable')
                self.assertFalse(getattr(caught.exception, 'guard_sent', False))
                self.assertIn('--py', str(caught.exception))
                self.assertIn('Nothing was sent', str(caught.exception))
                spawn.assert_not_called()


if __name__ == '__main__':
    unittest.main()
