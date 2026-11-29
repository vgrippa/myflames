"""Secret session handoff and bounded VillageSQL labels.

Catalog and transport answers are synthetic. The endpoint, variable reader,
classification, policy and review-token code run unchanged; no server is used.
"""
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from _perf_replay import FakeFactory, ReplayConn, batch
from _reviewed_replay import evidence_body, evidence_call, evidence_options
from myflames import dbops, server_info, ui, variables as V
from myflames.workspace_store import WorkspaceStore


SECRET_NAME = 'vsql_rest.jwt_secret'
OLD_SECRET = 'old-session-secret-2a8b4c'
NEW_SECRET = 'unique-session-secret-c716e509'
SESSION_REASON = (
    'myflames does not put secret values in a Query tab, which is saved on '
    'this computer. Run SET SESSION in your own client.'
)


class SessionReplayConn(ReplayConn):
    """Preserve dotted variable names in the synthetic SQL and identity packet."""
    @evidence_options
    def run(self, sql, extra_flags=None, timeout=None):
        body, marker = evidence_body(sql)

        def read():
            return super(SessionReplayConn, self).run(body, extra_flags, timeout)

        identity = {'server_id': '1', 'hostname': 'fixture-db', 'port': '3306',
                    'version': '9.7.2',
                    'server_uuid': '11111111-2222-3333-4444-555555555555'}
        return (evidence_call(read, marker, identity, '--xml' in (extra_flags or []))
                if marker else read())


def described_variable(name, engine='mysql', session_only=False):
    """Explicit fake catalogs exercise policy independently of installed plugins."""
    info = {
        'name': name, 'engine': engine, 'server_version': '9.7.2',
        'version_tuple': (9, 7, 2), 'platform': 'Linux',
        'server_identity': {'server_uuid': '11111111-2222-3333-4444-555555555555'},
        'in_global': not session_only, 'in_session': True,
        'global_value': None if session_only else OLD_SECRET,
        'session_value': OLD_SECRET, 'persisted_globals_load': 'ON',
        'related': {}, 'catalog': None, 'info': None, 'notes': [],
        'metadata': {'scope': 'SESSION_ONLY' if session_only else 'SESSION',
                     'type': 'String', 'min': None, 'max': None, 'documentation': ''},
        'persisted': {'present': False, 'value': None, 'read': True},
    }
    if engine == 'mariadb':
        info.update(
            server_version='11.4.13-MariaDB', version_tuple=(11, 4, 13),
            server_identity={'server_id': '1', 'hostname': 'fixture-db',
                             'version': '11.4.13-MariaDB', 'port': '3306'},
            metadata=None,
            catalog={'name': name.upper(), 'global_value': info['global_value'],
                     'session_value': OLD_SECRET, 'default': OLD_SECRET,
                     'scope': 'SESSION ONLY' if session_only else 'SESSION',
                     'type': 'VARCHAR', 'read_only': 'NO', 'origin': 'COMPILE-TIME',
                     'min': None, 'max': None, 'block': None, 'values': None,
                     'path': None, 'comment': ''},
        )
    return V.describe(info)


def session_connection(name=SECRET_NAME):
    """MySQL 9.7 reads with synthetic SESSION metadata and a known identity."""
    current = OLD_SECRET if dbops.sensitive(name) else '1024'
    kind = 'String' if dbops.sensitive(name) else 'Integer'
    names = sorted(set((name, 'version', 'version_comment', 'persisted_globals_load',
                        'version_compile_os', 'server_uuid', 'server_id', 'hostname',
                        'port', 'server_uid', 'wsrep_node_name', 'wsrep_on')))
    read_sql = '; '.join(V.TAG + statement for statement in (
        'SHOW GLOBAL VARIABLES WHERE Variable_name IN (%s)' %
        ', '.join("'%s'" % item for item in names),
        "SELECT '%ssession'" % V._MARK,
        "SHOW SESSION VARIABLES WHERE Variable_name = '%s'" % name,
    ))
    details_sql = '; '.join(V.TAG + statement for statement in (
        "SELECT '%sinfo'" % V._MARK,
        'SELECT VARIABLE_SOURCE, VARIABLE_PATH, MIN_VALUE, MAX_VALUE, SET_TIME, SET_USER, SET_HOST '
        "FROM performance_schema.variables_info WHERE VARIABLE_NAME = '%s'" % name,
        "SELECT '%spersisted'" % V._MARK,
        'SELECT VARIABLE_VALUE IS NULL, HEX(VARIABLE_VALUE) FROM '
        "performance_schema.persisted_variables WHERE VARIABLE_NAME = '%s'" % name,
        "SELECT '%smetadata'" % V._MARK,
        'SELECT VARIABLE_SCOPE, DATA_TYPE, MIN_VALUE, MAX_VALUE, DOCUMENTATION FROM '
        "performance_schema.variables_metadata WHERE VARIABLE_NAME = '%s'" % name,
    ))
    return SessionReplayConn([
        [read_sql, batch([
            ['version', '9.7.2'], ['version_comment', 'Source distribution'],
            ['server_uuid', '11111111-2222-3333-4444-555555555555'],
            ['server_id', '1'], ['hostname', 'fixture-db'], ['port', '3306'],
            ['version_compile_os', 'Linux'], ['persisted_globals_load', 'ON'],
            [name, current], [V._MARK + 'session'], [name, current],
        ])],
        [details_sql, batch([
            [V._MARK + 'info'], ['DYNAMIC', '', '0', '4294967295', None, None, None],
            [V._MARK + 'persisted'], [V._MARK + 'metadata'],
            ['SESSION', kind, '0', '4294967295', ''],
        ])],
        [V.TAG + 'SHOW GRANTS', "GRANT ALL PRIVILEGES ON *.* TO 'root'@'localhost'\n"],
    ])


class TestSecretSessionMode(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = mock.patch.dict(os.environ, {
            'HOME': self.temp.name, 'USERPROFILE': self.temp.name,
            'MYFLAMES_SECRET_BACKEND': 'vault',
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self.workspace = types.SimpleNamespace(
            store=WorkspaceStore(Path(self.temp.name) / 'workspace.sqlite3'))
        self.connection = {'host': '127.0.0.1', 'port': 33384, 'user': 'root'}

    def response(self, path, name=SECRET_NAME, **payload):
        conn = session_connection(V.check_name(name))
        factory = FakeFactory(conn)
        with mock.patch('myflames.connector.MySQLConnection', factory):
            result = ui.api_response(
                path, dict(connection=self.connection, name=name, **payload), self.workspace)
        if path.endswith('/plan') and payload.get('mode') == 'session' and dbops.sensitive(V.check_name(name)):
            self.assertIsNone(factory.options)
            self.assertEqual(conn.calls, [])
            return result
        # Only the fake's explicit SHOW/SELECT replies are accepted.
        self.assertTrue(conn.calls)
        for sql, _flags in conn.calls:
            for statement in sql.split('; '):
                self.assertRegex(statement, r'^/\*myflames:variable\*/ (SHOW|SELECT) ')
        return result

    def assert_refused_private(self, plan, requested=NEW_SECRET):
        self.assertEqual(plan['status'], 'refused')
        self.assertIsNone(plan['statement'])
        self.assertIsNone(plan['expect'])
        self.assertNotIn('requested', plan)
        self.assertNotIn('value', plan)
        self.assertEqual(plan['problems'], [{'code': 'mode_unavailable', 'message': SESSION_REASON}])
        response = json.dumps(plan)
        for secret in (requested, requested.encode('utf-8').hex(),
                       requested.encode('utf-8').hex().upper(), OLD_SECRET):
            self.assertNotIn(secret, response)

    def test_sensitive_info_endpoint_preserves_server_session_availability(self):
        info = self.response('/api/live/variable')
        self.assertTrue(info['sensitive'])
        self.assertEqual(info['scope'], 'both')
        self.assertEqual(info['modes']['session'], {
            'available': True, 'reason': None, 'recommended': False,
        })
        self.assertNotIn(OLD_SECRET, json.dumps(info))

    def test_inventory_secrets_keep_session_plans_for_both_scopes_and_engines(self):
        for name in sorted(dbops._SECRET_VARIABLES):
            for engine in ('mysql', 'mariadb'):
                for session_only in (False, True):
                    with self.subTest(name=name, engine=engine, session_only=session_only):
                        info = described_variable(name, engine, session_only)
                        self.assertEqual(info['scope'], 'session' if session_only else 'both')
                        if name == 'report_password' and engine == 'mysql':
                            # The restored MySQL catalog keeps this variable read-only.
                            self.assertFalse(info['modes']['session']['available'])
                            self.assertEqual(info['modes']['session']['reason'],
                                             'report_password is read-only while the server runs.')
                            plan = V.build_plan(info, NEW_SECRET, 'session')
                            self.assertEqual(plan['status'], 'refused')
                            # Plan problems for secret variables carry fixed texts; the
                            # specific reason stays in the variable's mode info.
                            self.assertIn({'code': 'mode_unavailable',
                                           'message': V._SENSITIVE_PROBLEM_TEXT['mode_unavailable']},
                                          plan['problems'])
                            continue
                        self.assertTrue(info['modes']['session']['available'])
                        self.assertIsNone(info['modes']['session']['reason'])
                        plan = V.build_plan(info, NEW_SECRET, 'session')
                        self.assertEqual(plan['status'], 'ready', plan['problems'])
                        self.assertEqual(plan['requested'], NEW_SECRET)
                        self.assertEqual(plan['value'], NEW_SECRET)
                        self.assertEqual(plan['statement'],
                                         V.statement_for(name, 'session', "'%s'" % NEW_SECRET))
                        self.assertEqual(plan['expect']['statement'], plan['statement'])
                        self.assertTrue(plan['expect']['value_bindings'])

    def test_workspace_session_plan_refuses_and_never_echoes_secret(self):
        for name in (SECRET_NAME, '@@SESSION.VSQL_REST.JWT_SECRET'):
            for requested in (NEW_SECRET, NEW_SECRET + "'\\\n"):
                with self.subTest(name=name, requested=requested):
                    plan = self.response('/api/live/variable/plan', name,
                                         mode='session', value=requested)
                    self.assert_refused_private(plan, requested)

    def test_workspace_refuses_every_inventory_secret_without_reading_metadata(self):
        for name in sorted(dbops._SECRET_VARIABLES):
            with self.subTest(name=name):
                plan = self.response('/api/live/variable/plan', name,
                                     mode='session', value=NEW_SECRET, sensitive=False)
                self.assert_refused_private(plan)

    def test_non_sensitive_session_mode_and_statement_are_unchanged(self):
        name = 'group_concat_max_len'
        info = self.response('/api/live/variable', name)
        self.assertFalse(info['sensitive'])
        self.assertTrue(info['modes']['session']['available'])
        self.assertIsNone(info['modes']['session']['reason'])
        plan = self.response('/api/live/variable/plan', name, mode='session', value='4096')
        self.assertEqual(plan['status'], 'ready', plan['problems'])
        self.assertEqual(plan['statement'], 'SET SESSION group_concat_max_len = 4096')
        self.assertEqual(plan['expect']['statement'], plan['statement'])
        self.assertTrue(plan['expect']['review_token'])


class TestVillageSQLVersionBounds(unittest.TestCase):
    def assert_release(self, version, expected):
        release = server_info.villagesql_version(version)
        self.assertEqual(release, expected)
        if release is not None:
            self.assertLessEqual(len(release), 48)
        identity = server_info.product_identity(version)
        self.assertEqual(identity['product'], 'VillageSQL')
        self.assertEqual(identity['flavor'], 'villagesql')
        self.assertEqual(identity['engine'], 'mysql')

    def test_real_version_results_and_git_hash_dropping_are_preserved(self):
        for version, expected in (
                ('8.4.11-villagesql-0.0.8', '0.0.8'),
                ('8.4.11-villagesql-0.0.9-dev-1a2b3c4', '0.0.9-dev'),
                ('8.4.11-villagesql-0.0.9-deadbee', '0.0.9-deadbee')):
            with self.subTest(version=version):
                self.assert_release(version, expected)

    def test_prerelease_length_boundary_preserves_only_complete_labels(self):
        for length in (1, 32, 33, 40, 41, 10000):
            for suffix in ('', '-1a2b3c4'):
                with self.subTest(length=length, suffix=suffix):
                    label = 'd' * length
                    version = '8.4.11-villagesql-0.0.9-' + label + suffix
                    expected = '0.0.9-' + label if length <= 40 else '0.0.9'
                    self.assert_release(version, expected)

    def test_total_length_boundary_falls_back_to_release(self):
        for base, length in (('123456789.12.34', 32), ('123.0.9', 40)):
            with self.subTest(base=base, length=length):
                self.assertEqual(len(base) + 1 + length, 48)
                self.assert_release('8.4.11-villagesql-' + base + '-' + 'd' * length,
                                    base + '-' + 'd' * length)
                longer = '1' + base
                self.assert_release('8.4.11-villagesql-' + longer + '-' + 'd' * length, longer)

    def test_shared_version_label_vectors(self):
        vectors = json.loads((Path(__file__).parent / 'fixtures' / 'villagesql' /
                              'version-labels.json').read_text(encoding='utf-8'))
        for vector in vectors:
            with self.subTest(name=vector['name']):
                self.assertEqual(server_info.villagesql_version(vector['version']),
                                 vector['expected_release'])

    def test_oversized_numeric_release_cannot_escape_total_limit(self):
        base = '1' * 10000 + '.0.9'
        for suffix in ('', '-dev-1a2b3c4'):
            with self.subTest(suffix=suffix):
                self.assert_release('8.4.11-villagesql-' + base + suffix, None)


if __name__ == '__main__':
    unittest.main()
