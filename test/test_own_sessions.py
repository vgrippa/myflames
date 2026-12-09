"""myflames recognizes its own sessions by what the server vouches for.

A /*myflames:...*/ comment is ordinary statement text: any client can put it
in its own SQL. It must never hide a statement from Top statements, the slow
log or the Processlist, mark a session as myflames' own, or make KILL refuse
it. myflames' own sessions are the connection ids it read with CONNECTION_ID()
on its own logins (own_sessions), and the Processlist read's own connection
(CONNECTION_ID() read in the same client invocation).
"""
import json
import unittest

from _perf_replay import batch
from myflames import discover, locks, sessions, slow_queries, slowlog, watch
from myflames.sessions import sessions_report

from test_discover import digest_row, mysql_top
from test_locks import K_TARGET, KillScenario, bound_kill_expect
from test_sessions import processlist_row, synthetic

TAGGED = (
    "/*myflames:sessions*/ SELECT SLEEP(3600)",
    "SELECT SLEEP(3600), '/*myflames:sessions*/'",
    "/*myflames:capture*/ UPDATE orders SET status = 'x'",
    "SELECT /*myflames:editor*/ * FROM orders",
)


class _Owner(object):
    """A tracked owner (like an editor tab) with a server-given connection id."""

    def __init__(self, key, cid):
        self.key, self.cid = key, cid

    def own_connection(self):
        return (self.key, self.cid) if self.cid else None


def _own(conn, cid):
    from myflames import own_sessions
    # An endpoint needs a host (or socket): an unknown endpoint matches nothing.
    if not getattr(conn, 'host', None):
        conn.host = 'db.example'
    owner = _Owner(own_sessions.endpoint(conn), cid)
    own_sessions.track(owner)
    return owner


class TestTopStatementsKeepTaggedUserText(unittest.TestCase):
    def test_a_tagged_sample_is_listed(self):
        for sample in TAGGED:
            with self.subTest(sample=sample):
                conn = mysql_top('8.4.3', [digest_row('SELECT * FROM `orders`', sample=sample)])
                rows = discover.top_statements(conn)
                self.assertEqual([r['digest_text'] for r in rows], ['SELECT * FROM `orders`'])
                self.assertFalse(discover._excluded('SELECT * FROM `orders`', sample))
                sql = [s for s, _ in conn.calls if 'events_statements_summary_by_digest' in s][0]
                self.assertNotIn('QUERY_SAMPLE_TEXT)', sql.split(' WHERE ', 1)[1])
                self.assertNotIn("'/*myflames:'", sql)

    def test_shape_rules_still_drop_diagnostics_and_monitoring_reads(self):
        # Digest text keeps no comments, so these rules never read a comment.
        for digest in ('EXPLAIN FORMAT = JSON SELECT * FROM `t`', 'SELECT CONNECTION_ID ( )',
                       'SELECT * FROM `performance_schema` . `threads`'):
            self.assertTrue(discover._excluded(digest, '/*myflames:x*/ ' + digest), digest)
            self.assertTrue(discover._excluded(digest, None), digest)


class TestSlowLogKeepsTaggedUserText(unittest.TestCase):
    def test_file_parse_lists_tagged_statements(self):
        text = ''.join(
            '# Time: 2026-10-31T10:00:%02d.000000Z\n# User@Host: a[a] @ h []  Id: 1\n'
            '# Query_time: 0.5  Lock_time: 0.000001 Rows_sent: 1  Rows_examined: 10\n'
            'use s;\nSET timestamp=1;\n%s;\n' % (i, t) for i, t in enumerate(('SELECT 1 FROM t',) + TAGGED))
        report = slowlog.parse_text(text, limit=1000)
        self.assertEqual(report['totals']['executions'], 1 + len(TAGGED))
        self.assertEqual(report['parse']['excluded_own'], 0)
        self.assertFalse(any('myflames sent' in n for n in report['notes']))

    def test_table_read_has_no_comment_filter(self):
        from test_slowlog import FakeConn, table_row
        rows = [table_row('2026-10-31 10:00:0%d.000000' % i, 'a', '00:00:00.100000', t)
                for i, t in enumerate(TAGGED)]
        conn = FakeConn(rows)
        report = slow_queries.slow_log_table_report(conn, '2026-10-31 10:00', '2026-10-31 10:59')
        self.assertEqual(sum(g['count'] for g in report['statements']), len(TAGGED))
        self.assertFalse(any("/*myflames:'" in s for s in conn.sent))


class TestProcesslistOwnByConnectionId(unittest.TestCase):
    def test_tagged_user_sessions_are_listed_without_own_connection(self):
        for mode in ('show_processlist', 'auto'):
            with self.subTest(mode=mode):
                rows = [processlist_row(10 + i, seconds=60, info=info) for i, info in enumerate(TAGGED)]
                report = sessions_report(synthetic(rows), source_mode=mode, active_only=False)
                listed = {s['id']: s for s in report['sessions']}
                self.assertEqual(sorted(listed), [10, 11, 12, 13])
                for s in listed.values():
                    self.assertNotIn('own_connection', s['flags'])
                    self.assertIn('long_running', s['flags'])
                self.assertEqual(report['summary']['total'], 4)
                self.assertEqual(report['summary']['long_running']['problem'], 4)

    def test_show_processlist_drops_the_reading_connection_by_its_id(self):
        rows = [processlist_row(10, seconds=5), processlist_row(77, seconds=0, info='SHOW FULL PROCESSLIST')]
        conn = synthetic(rows)
        real_run = conn.run

        def run(sql, extra_flags=None, timeout=None):
            text = real_run(sql, extra_flags, timeout)
            return batch([['77']]) + text if 'SHOW FULL PROCESSLIST' in sql else text
        conn.run = run
        report = sessions_report(conn, source_mode='show_processlist', active_only=False)
        self.assertEqual([s['id'] for s in report['sessions']], [10])
        sent = [s for s in conn.calls if 'SHOW FULL PROCESSLIST' in s]
        self.assertEqual(sent, [sessions.SESSIONS_TAG + 'SELECT CONNECTION_ID(); '
                                + sessions.SESSIONS_TAG + 'SHOW FULL PROCESSLIST'])

    def test_sessions_myflames_opened_are_marked_by_connection_id(self):
        rows = [processlist_row(10, seconds=600, info='SELECT SLEEP(600)'),
                processlist_row(11, seconds=600, info='/*myflames:capture*/ SELECT SLEEP(600)')]
        conn = synthetic(rows)
        owner = _own(conn, 10)
        try:
            report = sessions_report(conn, active_only=False)
        finally:
            owner.cid = None
        flags = {s['id']: s['flags'] for s in report['sessions']}
        self.assertEqual(flags[10], ['own_connection', 'long_running'])
        self.assertEqual(flags[11], ['long_running'])
        self.assertEqual([a['id'] for a in report['attention']['long_running']], [11])
        self.assertEqual(report['summary']['long_running']['problem'], 1)

    def test_an_owner_on_another_endpoint_does_not_mark_a_session(self):
        from myflames import own_sessions
        conn = synthetic([processlist_row(10, seconds=600, info='SELECT 1')])
        owner = _Owner(('db.example', '3307', '', '', '', '22'), 10)
        own_sessions.track(owner)
        try:
            self.assertEqual(own_sessions.ids(conn), frozenset())
            report = sessions_report(conn, active_only=False)
        finally:
            owner.cid = None
        self.assertNotIn('own_connection', report['sessions'][0]['flags'])


class TestOwnersRegister(unittest.TestCase):
    """Editor tabs and Run analysis captures answer with the id they read."""

    def test_editor_tab_and_capture_are_tracked_by_their_connection_id(self):
        from myflames import own_sessions
        from myflames.connector import MySQLConnection
        from myflames.editor_session import EditorSession
        from myflames.live import LiveJob, connection_options
        options = connection_options({'host': 'db-own.example', 'port': 3311, 'user': 'u'})
        conn = MySQLConnection(**options)
        tab = EditorSession('tab-own', 'identity', options)
        job = LiveJob({'connection': {'host': 'db-own.example', 'port': 3311, 'user': 'u'},
                       'query': 'SELECT 1'})
        self.assertEqual(own_sessions.ids(conn), frozenset())
        tab.connection_id, job.connection_id = 501, 502
        self.assertEqual(own_sessions.ids(conn), frozenset([501, 502]))
        tab.ended, job.connection_id = True, None
        self.assertEqual(own_sessions.ids(conn), frozenset())


class TestKillOwnByConnectionId(unittest.TestCase):
    def kill(self, scenario, cid=41, mode='connection'):
        return locks.kill_session(scenario.conn, cid, mode, bound_kill_expect(scenario.conn), settle_s=0,
                                  confirmed=True)

    def target(self, info):
        row = list(K_TARGET)
        row[5], row[8] = 'Query', info
        return row

    def test_a_tagged_user_statement_is_not_refused(self):
        for info in TAGGED:
            with self.subTest(info=info):
                scenario = KillScenario(target=self.target(info))
                result = self.kill(scenario)
                self.assertEqual(result['status'], 'killed', result['message'])
                self.assertEqual(len(scenario.kills()), 1)
                json.dumps(result)

    def test_a_session_myflames_opened_is_refused_by_id(self):
        scenario = KillScenario(target=self.target('SELECT SLEEP(600)'))
        owner = _own(scenario.conn, 41)
        try:
            result = self.kill(scenario)
        finally:
            owner.cid = None
        self.assertEqual((result['status'], scenario.kills()), ('refused', []))
        self.assertIn('myflames opened', result['message'])

    def test_the_reading_connection_is_still_refused(self):
        row = list(K_TARGET)
        row[9] = 41  # CONNECTION_ID() of the read equals the target
        scenario = KillScenario(target=row)
        result = self.kill(scenario)
        self.assertEqual((result['status'], scenario.kills()), ('refused', []))
        self.assertIn('the session myflames is using', result['message'])


class TestWatchOwnByConnectionId(unittest.TestCase):
    def session(self, cid, seconds, info):
        return {'id': cid, 'time_s': seconds, 'info': info, 'thread_kind': 'client', 'command': 'Query',
                'user': 'app', 'db': 'shop'}

    def test_a_tagged_user_statement_can_be_the_longest(self):
        parsed = [self.session(5, 10, 'SELECT 1'), self.session(6, 900, "SELECT SLEEP(900), '/*myflames:x*/'")]
        self.assertEqual(watch._pick_longest_statement(parsed)['id'], 6)

    def test_a_session_myflames_opened_is_skipped_by_id(self):
        parsed = [self.session(5, 10, 'SELECT 1'), self.session(6, 900, 'SELECT SLEEP(900)')]
        self.assertEqual(watch._pick_longest_statement(parsed, frozenset([6]))['id'], 5)


class TestEndpointThroughWrappers(unittest.TestCase):
    """F1: the endpoint is read through wrappers, and an unknown one matches nothing."""

    def test_evidence_wrapper_answers_for_the_wrapped_connection(self):
        from myflames import dbops, own_sessions

        class Inner(object):
            host, port, socket, ssh_host, ssh_user, ssh_port = 'db.prod.example', 3306, None, None, None, None
            password = None

        inner = Inner()
        wrapped = dbops.TargetEvidenceConnection(inner)
        self.assertEqual(own_sessions.endpoint(wrapped), own_sessions.endpoint(inner))
        self.assertNotEqual(own_sessions.endpoint(wrapped), own_sessions.endpoint({'host': 'localhost'}))
        prod = _Owner(own_sessions.endpoint(inner), 10)
        local = _Owner(own_sessions.endpoint({'host': 'localhost', 'port': 3306}), 11)
        own_sessions.track(prod)
        own_sessions.track(local)
        try:
            self.assertEqual(own_sessions.ids(wrapped), frozenset({10}))
        finally:
            prod.cid = local.cid = None

    def test_unknown_endpoint_matches_nothing(self):
        from myflames import own_sessions

        class NoHost(object):
            pass

        self.assertIsNone(own_sessions.endpoint(NoHost()))
        self.assertIsNone(own_sessions.endpoint({}))
        self.assertIsNone(own_sessions.endpoint(None))
        self.assertEqual(own_sessions.ids(NoHost()), frozenset())


if __name__ == '__main__':
    unittest.main()
