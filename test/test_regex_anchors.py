"""SQL-bound values must consume their whole input using ASCII syntax.

Use the existing recorded connections and planners, without real servers.
Values that are data (exported result cells) keep their text through quoting;
they must never be mistaken for unquoted numeric SQL.
"""
import copy
import unittest

import _cluster_fixtures as cluster_fixtures
import test_discover as discover_tests
import test_replication as replication_tests
from test_proxysql import FakeAdmin
from test_readyset import FakeReadyset

from myflames import cluster, csv_import, discover, editor_session
from myflames import proxysql, proxysql_digests, readyset, replication


class TestReplicationRegexAnchor(replication_tests.ReplicationCase):
    def test_gtid_newline_and_unicode_digit_never_become_gtid_next(self):
        report, _ = replication_tests.status('mysql-8.4-gtid-error')
        channel = replication.find_channel(report, '')
        normal = channel['failing_gtid']
        plan = replication.plan_skip(report, '')
        self.assertTrue(plan['available'])
        self.assertEqual(plan['statements'][0], "SET GTID_NEXT = '%s'" % normal)
        for bad in (normal + '\n', normal[:-1] + '\u0661'):
            with self.subTest(gtid=bad):
                channel['failing_gtid'] = bad
                plan = replication.plan_skip(report, '')
                self.assertFalse(plan['available'])
                self.assertEqual(plan['statements'], [])


class TestRegexAnchors(unittest.TestCase):
    def test_cluster_primary_uuid_newline_is_not_an_undo_statement(self):
        report = cluster_fixtures.report('ic-8.4-healthy')
        target = next(member for member in report['members']
                      if member['role'] == 'SECONDARY' and member['state'] == 'ONLINE')
        primary = next(member for member in report['members'] if member['role'] == 'PRIMARY')
        normal = primary['uuid']
        plan = cluster.plan_action(report, 'switchover', target['key'])
        self.assertIn("SELECT group_replication_set_as_primary('%s');" % normal, plan['undo'])
        primary['uuid'] = normal + '\n'
        plan = cluster.plan_action(report, 'switchover', target['key'])
        self.assertEqual(plan['undo'], 'Make the previous primary the primary again.')
        self.assertNotIn(primary['uuid'], '\n'.join(plan['statements']))

    def test_csv_variable_newline_cannot_enter_load_data_or_set(self):
        normal = '@column_2'
        sql = csv_import.load_data_sql('/tmp/checked.tsv', 'db', 't',
                                       [('variable', normal)], [('n', 'cast_unsigned', normal)])
        self.assertIn('(@column_2) SET `n` = CAST(@column_2 AS UNSIGNED)', sql)
        for target, variable in ((normal + '\n', normal),
                                 (normal, normal + '\n'),
                                 (normal + '\n', normal + '\n')):
            with self.subTest(target=target, variable=variable), self.assertRaises(ValueError):
                csv_import.load_data_sql('/tmp/checked.tsv', 'db', 't',
                                         [('variable', target)], [('n', 'cast_unsigned', variable)])

    def test_editor_newline_and_unicode_digits_are_quoted_in_insert(self):
        for value, literal in (('12.5', '12.5'),
                               ('12.5\n', "_utf8mb4 X'31322E350A'"),
                               ('1\u0662', "'1\u0662'"),
                               ('1.\u0662', "'1.\u0662'")):
            with self.subTest(value=value):
                exported = editor_session.export_result(
                    'sql', {'columns': [{'name': 'n', 'type': 'decimal'}], 'rows': [[value]]},
                    table='t')['content']
                self.assertEqual(exported, 'INSERT INTO `t` (`n`) VALUES\n  (%s);\n' % literal)

    def test_proxysql_hostname_newline_is_refused_before_where(self):
        conn = FakeAdmin()
        self.addCleanup(conn.db.close)
        report = proxysql.read_status(conn)
        target = {'config': [30, 'mf-ic-2', 3306]}
        plan = proxysql.plan_action(report, 'server_offline_soft', target)
        self.assertIn("hostname = 'mf-ic-2' AND port = 3306", plan['statements'][0])
        bad_report = copy.deepcopy(report)
        for server in bad_report['servers']:
            cfg = server.get('config')
            if cfg and cfg['hostname'] == 'mf-ic-2':
                cfg['hostname'] += '\n'
        bad_target = {'config': [30, 'mf-ic-2\n', 3306]}
        self.assertEqual(proxysql.available_actions(bad_report, bad_target), [])
        with self.assertRaises(ValueError):
            proxysql.plan_action(bad_report, 'server_offline_soft', bad_target)
        # The lower-level WHERE builder independently guards the same input.
        with self.assertRaises(ValueError):
            proxysql._where({'hostname': 'mf-ic-2\n', 'hostgroup_id': 30, 'port': 3306})

    def test_proxysql_digest_newline_is_refused_before_sql(self):
        normal = '0x9c012e222ee5aa4e'
        filters = proxysql_digests.check_filters(digest=normal)
        self.assertEqual(filters['digest'], normal.upper().replace('0X', '0x'))
        sql = proxysql_digests.digest_sql(filters, filters['limit'])
        self.assertIn('digest = ' + proxysql_digests.text_literal(filters['digest']), sql)
        with self.assertRaises(ValueError):
            proxysql_digests.check_filters(digest=normal + '\n')

    def test_readyset_query_id_newline_is_stripped_before_explain(self):
        normal = 'q_1111aaaa'
        for value in (normal, normal + '\n'):
            with self.subTest(value=value):
                conn = FakeReadyset()
                result = readyset.explain_cache(conn, value, cache_type='deep')
                self.assertEqual((result['input_kind'], result['target']), ('query_id', normal))
                statements = [sql for sql, _ in conn.calls if sql.startswith('EXPLAIN CREATE')]
                self.assertEqual(statements, ['EXPLAIN CREATE DEEP CACHE FROM ' + normal])

    def test_discover_digest_newline_never_reaches_lookup_or_histogram(self):
        normal = 'd' * 64
        conn = discover_tests.mysql_top('8.4.3', [discover_tests.digest_row('SELECT 1')])
        found = discover.find_statement(conn, normal)
        self.assertEqual(found['statement']['digest'], normal)
        self.assertIn("DIGEST LIKE '%s%%'" % normal,
                      conn.sql('events_statements_summary_by_digest')[0])
        histogram = discover_tests.FakeConn('8.4.3', [
            discover_tests.server('8.4.3'),
            ('events_statements_histogram_by_digest', discover_tests.batch([[0, 0, 10000000, 1]])),
        ])
        self.assertTrue(discover.digest_histogram(histogram, 'shop', normal)['available'])
        self.assertIn("DIGEST = '%s'" % normal, histogram.sql('events_statements_histogram_by_digest')[0])
        for function, arguments in ((discover.find_statement, (normal + '\n',)),
                                    (discover.digest_histogram, ('shop', normal + '\n'))):
            with self.subTest(function=function.__name__):
                untouched = discover_tests.FakeConn('8.4.3')
                with self.assertRaises(ValueError):
                    function(untouched, *arguments)
                self.assertEqual(untouched.calls, [])


if __name__ == '__main__':
    unittest.main()
