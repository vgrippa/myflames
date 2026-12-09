"""Abuse-case tests for secret-variable audit read redaction and one-time at-rest scrub."""
import contextlib
import itertools
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
import uuid
import zlib
from unittest import mock

from myflames import dbops, workspace_store
from myflames.workspace_store import WorkspaceStore

MARKER = 'J9-SECRET-mark'
MARKER_HEX = MARKER.encode('utf-8').hex()
MARKER_BYTES = MARKER.encode('utf-8')
MARKER_HEX_BYTES = MARKER_HEX.encode('ascii')

# Secrets in shapes 3.5.x and 3.6.0 stored without redaction (PW3/PW4).
PW34_LDAP_SIMPLE = 'Pw3LdapSimple-1'
PW34_ALTER_USER = 'Pw4AlterUser-2'
PW34_LDAP_SASL = 'Pw4History-3'
PW34_SAVED_SQL = 'Pw4SavedSql-4'
PW34_SAVED_NAME = 'Pw4SavedName-5'
PW34_SAVED_NOTE = 'Pw4SavedNote-6'
PW34_SECRETS = (PW34_LDAP_SIMPLE, PW34_ALTER_USER, PW34_LDAP_SASL,
                PW34_SAVED_SQL, PW34_SAVED_NAME, PW34_SAVED_NOTE)


@contextlib.contextmanager
def _intercept_execute(hook):
    """Inject failures into real SQLite connections without mocking transactions."""
    real_connect = sqlite3.connect

    class Connection(sqlite3.Connection):
        def execute(self, statement, parameters=()):
            result = hook(self, statement, parameters)
            if result is not None:
                return result
            return super().execute(statement, parameters)

    def connect(*args, **kwargs):
        kwargs['factory'] = Connection
        return real_connect(*args, **kwargs)

    with mock.patch.object(workspace_store.sqlite3, 'connect', side_effect=connect):
        yield


def _insert_raw_audit(conn, row_id=None, operation='set_global', status='ok',
                      host='db.local', port=3306, engine='mysql',
                      statements=None, target=None, verified=None,
                      policy=None, message=None, after=None,
                      attempted_at='2026-10-01T12:00:00.000000+00:00'):
    row_id = row_id or uuid.uuid4().hex
    if statements is None:
        statements_sql = '[]'
    elif isinstance(statements, str):
        statements_sql = statements
    else:
        statements_sql = json.dumps(statements, ensure_ascii=False)
    target_sql = target if isinstance(target, str) or target is None else json.dumps(target, ensure_ascii=False)
    verified_sql = verified if isinstance(verified, str) or verified is None else json.dumps(verified, ensure_ascii=False)
    policy_sql = policy if isinstance(policy, str) or policy is None else json.dumps(policy, ensure_ascii=False)
    after_sql = after if isinstance(after, str) or after is None else json.dumps(after, ensure_ascii=False)
    conn.execute(
        'INSERT INTO audit (id, attempted_at, finished_at, status, outcome, surface, os_user, '
        'operation, profile_id, profile_name, connection_type, read_only, host, port, db_user, '
        'engine, server_version, statements, target, verified, policy, error_code, message, '
        'rows_affected, after, duration_ms, ssh) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (row_id, attempted_at, attempted_at, status, 'changed', 'ui', 'tester',
         operation, 'prof-1', 'Primary', 'production', 0, host, port, 'dba',
         engine, '8.4.11-VillageSQL', statements_sql, target_sql, verified_sql,
         policy_sql, None, message, None, after_sql, 12.5, None),
    )
    return row_id


def _old_style_secret_rows():
    """Rows modeled on 3.5.2 and earlier before vsql_rest.jwt_secret joined _SECRET_VARIABLES."""
    target_vsql = {'name': 'vsql_rest.jwt_secret', 'mode': 'global'}
    return [
        ('plain_global', 'set_global',
         ["/*myflames:variable*/ SET GLOBAL vsql_rest.jwt_secret = '%s'" % MARKER],
         target_vsql, None, None),
        ('backticked_parts', 'editor_run',
         ["SET GLOBAL `vsql_rest`.`jwt_secret` = '%s'" % MARKER],
         None, None, None),
        ('backticked_whole', 'editor_run',
         ["SET GLOBAL `vsql_rest.jwt_secret` = '%s'" % MARKER],
         None, None, None),
        ('double_quoted_parts', 'editor_run',
         ['SET GLOBAL "vsql_rest"."jwt_secret" = \'%s\'' % MARKER],
         None, None, None),
        ('set_persist', 'set_persist',
         ["SET PERSIST vsql_rest.jwt_secret = '%s'" % MARKER],
         {'name': 'vsql_rest.jwt_secret', 'mode': 'persist'}, None, None),
        ('at_global_set', 'editor_run',
         ["SET @@global.vsql_rest.jwt_secret = '%s'" % MARKER],
         None, None, None),
        ('at_global_bare', 'editor_run',
         ["@@global.vsql_rest.jwt_secret = '%s'" % MARKER],
         None, None, None),
        ('hex_literal_0x', 'set_global',
         ['SET GLOBAL vsql_rest.jwt_secret = 0x%s' % MARKER_HEX],
         target_vsql, None, None),
        ('hex_literal_x', 'editor_run',
         ["SET GLOBAL vsql_rest.jwt_secret = X'%s'" % MARKER_HEX],
         None, None, None),
        ('charset_utf8mb4', 'set_global',
         ["SET GLOBAL vsql_rest.jwt_secret = _utf8mb4'%s'" % MARKER],
         target_vsql, None, None),
        ('target_fields', 'set_global',
         ["SET GLOBAL vsql_rest.jwt_secret = '%s'" % MARKER],
         {
             'name': 'vsql_rest.jwt_secret',
             'mode': 'global',
             'requested': MARKER,
             'value': MARKER,
             'statement': "SET GLOBAL vsql_rest.jwt_secret = '%s'" % MARKER,
             'display': MARKER,
             'literal': "'%s'" % MARKER,
             'sent': ["SET GLOBAL vsql_rest.jwt_secret = '%s'" % MARKER],
             'undo': ["SET GLOBAL vsql_rest.jwt_secret = '%s';" % MARKER],
             'global_value': MARKER,
             'persisted_state': {'state': 'present', 'read': True, 'present': True, 'value': MARKER},
             'error': 'rejected ' + MARKER,
         },
         'Set vsql_rest.jwt_secret globally: old -> %s.' % MARKER,
         {
             'global': MARKER,
             'persisted': MARKER,
             'persisted_state': {'state': 'present', 'read': True, 'present': True, 'value': MARKER},
             'global_read': True,
             'session_read': False,
             'session': None,
             'engine': 'mysql',
         }),
        ('message_prose', 'set_global',
         ['[redacted]'],
         target_vsql,
         'The server kept vsql_rest.jwt_secret at prev: it did not take %s.' % MARKER,
         None),
        ('message_error_1231', 'editor_run',
         ['SELECT 1'],
         None,
         "ERROR 1231 (42000): Variable 'vsql_rest.jwt_secret' can't be set to the value of '%s'" % MARKER,
         None),
        ('message_sql', 'editor_run',
         ['SELECT 1'],
         None,
         "Sent SET GLOBAL vsql_rest.jwt_secret = '%s' before timeout." % MARKER,
         None),
    ]


class TestAuditSecretScrub(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(os.environ, {
            'HOME': self.temp.name,
            'USERPROFILE': self.temp.name,
            'MYFLAMES_SECRET_BACKEND': 'vault',
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('MYFLAMES_VAULT_PASSPHRASE', None)
        self.path = Path(self.temp.name) / '.myflames' / 'workspace.sqlite3'

    def _seed_legacy_db(self, wal=False, clear_marker=True):
        """Initialize the schema, optionally enable WAL, and insert unredacted legacy rows."""
        WorkspaceStore(self.path)._connect().close()
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            if wal:
                conn.execute('PRAGMA journal_mode = WAL')
                conn.execute('PRAGMA wal_autocheckpoint = 0')
            if clear_marker:
                conn.execute('DELETE FROM settings WHERE key = ?',
                             (workspace_store._AUDIT_REDACTION_SETTING,))
            ids = {}
            for idx, (label, op, stmts, target, msg, after) in enumerate(_old_style_secret_rows()):
                ts = '2026-10-01T12:00:%02d.000000+00:00' % idx
                ids[label] = _insert_raw_audit(
                    conn, operation=op, statements=stmts, target=target,
                    message=msg, after=after, attempted_at=ts)
            conn.commit()
        return ids

    def _seed_pw34_legacy_db(self, wal=False):
        """Rows as 3.5.x/3.6.0 stored them, under a version-3 done marker."""
        WorkspaceStore(self.path)._connect().close()
        ids = {}
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            if wal:
                conn.execute('PRAGMA journal_mode = WAL')
                conn.execute('PRAGMA wal_autocheckpoint = 0')
            ldap_stmt = ("SET PERSIST authentication_ldap_simple_bind_root_pwd = '%s'"
                         % PW34_LDAP_SIMPLE)
            alter_stmt = "ALTER USER app IDENTIFIED BY '%s'" % PW34_ALTER_USER
            ids['ldap_persist'] = _insert_raw_audit(
                conn, operation='set_persist', statements=[ldap_stmt],
                target={'name': 'authentication_ldap_simple_bind_root_pwd', 'mode': 'persist'},
                message='Set authentication_ldap_simple_bind_root_pwd for restart.')
            ids['alter_error'] = _insert_raw_audit(
                conn, operation='editor_run', status='error', statements=[alter_stmt],
                message=("ERROR 1064 (42000): You have an error in your SQL syntax; "
                         "check the manual near 'IDENTIFIED BY '%s'' at line 1" % PW34_ALTER_USER))
            conn.execute(
                "INSERT INTO records VALUES (?, 'editor_history', '2026-11-20T00:00:00+00:00', ?)",
                (uuid.uuid4().hex, json.dumps({
                    'sql': ("SET PERSIST authentication_ldap_sasl_bind_root_pwd = '%s'"
                            % PW34_LDAP_SASL),
                    'at': 'x', 'connection': {}})))
            saved_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO records VALUES (?, 'saved_query', '2026-11-20T00:00:00+00:00', ?)",
                (saved_id, json.dumps({
                    'schema_version': 'saved-query-1.0',
                    'name': "ALTER USER 'n' IDENTIFIED BY '%s'" % PW34_SAVED_NAME,
                    'folder': '',
                    'sql': "ALTER USER 'q' IDENTIFIED BY '%s'" % PW34_SAVED_SQL,
                    'note': "ALTER USER 'o' IDENTIFIED BY '%s'" % PW34_SAVED_NOTE,
                    'database': None})))
            ids['saved_query'] = saved_id
            snapshot = {
                'schema_version': 'parameter-snapshot-1.0',
                'server': {'host': 'db.local', 'port': 3306, 'engine': 'mysql'},
                'captured_at': '2026-11-20T00:00:00+00:00', 'label': '', 'complete': True,
                'notes': [],
                'items': [{'name': 'authentication_ldap_simple_bind_root_pwd',
                           'value': PW34_LDAP_SIMPLE, 'default': PW34_LDAP_SIMPLE}],
            }
            snapshot_id = uuid.uuid4().hex
            conn.execute(
                'INSERT INTO parameter_snapshots VALUES (?, ?, ?, ?, ?, ?, ?)',
                (snapshot_id, '2026-11-20T00:00:00+00:00', 'db.local:3306', 1, '',
                 json.dumps({'server': snapshot['server'],
                             'captured_at': snapshot['captured_at'],
                             'complete': True, 'count': 1}),
                 zlib.compress(json.dumps(snapshot).encode('utf-8'))))
            ids['snapshot'] = snapshot_id
            # A done marker as 3.6.0 left it: version 3, no saved_ source keys.
            state = {
                'inventory': workspace_store._secret_inventory_hash(),
                'version': 3, 'phase': 'done', 'done': True,
                'scrubbed_rowid': conn.execute(
                    'SELECT COALESCE(MAX(rowid), 0) FROM audit').fetchone()[0],
                'history_scrubbed_rowid': conn.execute(
                    "SELECT COALESCE(MAX(rowid), 0) FROM records WHERE kind = 'editor_history'"
                ).fetchone()[0],
                'snapshots_scrubbed_rowid': conn.execute(
                    'SELECT COALESCE(MAX(rowid), 0) FROM parameter_snapshots').fetchone()[0],
            }
            conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                         (workspace_store._AUDIT_REDACTION_SETTING,
                          json.dumps(state, sort_keys=True)))
            conn.commit()
        return ids

    def _assert_pw34_secrets_gone(self, store, ids):
        records = store.audit_records()
        self.assertTrue(records)
        encoded = json.dumps(records, ensure_ascii=False)
        for secret in PW34_SECRETS:
            self.assertNotIn(secret, encoded)
        for fmt in ('csv', 'json'):
            export = dbops.audit_export(store, fmt=fmt)['content']
            for secret in PW34_SECRETS:
                self.assertNotIn(secret, export, fmt)
        by_id = {row['id']: row for row in records}
        self.assertEqual(by_id[ids['alter_error']]['message'],
                         'ERROR 1064 (42000): ' + dbops.CREDENTIAL_MESSAGE_OMITTED)

        history = store.history_list()
        self.assertTrue(history)
        for secret in PW34_SECRETS:
            self.assertNotIn(secret, json.dumps(history, ensure_ascii=False))

        saved = store.saved_query_list()
        self.assertTrue(saved)
        for secret in PW34_SECRETS:
            self.assertNotIn(secret, json.dumps(saved, ensure_ascii=False))

        snapshot = store.parameter_snapshot_get(ids['snapshot'])
        self.assertIsNotNone(snapshot)
        encoded_snapshot = json.dumps(snapshot, ensure_ascii=False)
        for secret in PW34_SECRETS:
            self.assertNotIn(secret, encoded_snapshot)
        item = snapshot['snapshot']['items'][0]
        self.assertEqual(item['name'], 'authentication_ldap_simple_bind_root_pwd')
        self.assertEqual(item['value'], '[redacted]')
        self.assertEqual(item['default'], '[redacted]')
        self.assertTrue(item['redacted'])

        # At rest too, not only through the read path's validation.
        with contextlib.closing(sqlite3.connect(str(store.path))) as conn:
            stored_message = conn.execute('SELECT message FROM audit WHERE id = ?',
                                          (ids['alter_error'],)).fetchone()[0]
            self.assertEqual(stored_message,
                             'ERROR 1064 (42000): ' + dbops.CREDENTIAL_MESSAGE_OMITTED)
            raw_payload = conn.execute('SELECT payload FROM parameter_snapshots WHERE id = ?',
                                       (ids['snapshot'],)).fetchone()[0]
        stored_snapshot = json.loads(zlib.decompress(raw_payload).decode('utf-8'))
        self.assertEqual(stored_snapshot['items'][0]['value'], '[redacted]')
        self.assertEqual(stored_snapshot['items'][0]['default'], '[redacted]')

    def _assert_pw34_secrets_off_disk(self, path, wal):
        with contextlib.closing(sqlite3.connect(str(path))) as check_conn:
            if wal:
                check_conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        db_bytes = path.read_bytes()
        for secret in PW34_SECRETS:
            self.assertNotIn(secret.encode('utf-8'), db_bytes)
        wal_path = Path(str(path) + '-wal')
        if wal_path.exists():
            wal_bytes = wal_path.read_bytes()
            for secret in PW34_SECRETS:
                self.assertNotIn(secret.encode('utf-8'), wal_bytes)

    def test_ldap_bind_root_passwords_are_sensitive(self):
        for name in ('authentication_ldap_simple_bind_root_pwd',
                     'authentication_ldap_sasl_bind_root_pwd'):
            self.assertIn(name, dbops._SECRET_VARIABLES)
            self.assertTrue(dbops.sensitive(name), name)

    def test_version3_stored_copies_of_all_kinds_are_scrubbed(self):
        for wal in (False, True):
            with self.subTest(wal=wal):
                sub_path = Path(self.temp.name) / ('pw34_%s' % wal) / 'workspace.sqlite3'
                self.path = sub_path
                ids = self._seed_pw34_legacy_db(wal=wal)

                holder = None
                if wal:
                    # Keep a second connection open so -wal and -shm stay present.
                    holder = sqlite3.connect(str(sub_path))
                    self.addCleanup(holder.close)
                    holder.execute('PRAGMA journal_mode = WAL')
                    holder.execute('PRAGMA wal_autocheckpoint = 0')
                raw = sub_path.read_bytes()
                wal_path = Path(str(sub_path) + '-wal')
                if wal_path.exists():
                    raw += wal_path.read_bytes()
                for secret in PW34_SECRETS:
                    self.assertIn(secret.encode('utf-8'), raw, secret)

                store = WorkspaceStore(sub_path)
                self._assert_pw34_secrets_gone(store, ids)
                marker = self._scrub_marker()
                self.assertEqual(marker['version'], workspace_store._AUDIT_SCRUB_VERSION)
                self.assertEqual(marker['version'], 8)
                self.assertTrue(marker['done'])
                self.assertEqual(marker['phase'], 'done')
                self.assertIn('saved_scrubbed_rowid', marker)

                if holder is not None:
                    holder.close()
                self._assert_pw34_secrets_off_disk(sub_path, wal)

    def test_current_version_done_store_is_not_rescanned(self):
        self._seed_pw34_legacy_db()
        store = WorkspaceStore(self.path)
        store._connect().close()
        marker = self._scrub_marker()
        self.assertEqual(marker['version'], 8)
        self.assertTrue(marker['done'])

        with mock.patch.object(workspace_store, '_scrub_audit_row',
                               wraps=workspace_store._scrub_audit_row) as scrub_row, \
                mock.patch.object(workspace_store, '_scrub_saved_query_row',
                                  wraps=workspace_store._scrub_saved_query_row) as scrub_saved:
            store._connect().close()
        self.assertEqual(scrub_row.call_count, 0)
        self.assertEqual(scrub_saved.call_count, 0)
        self.assertEqual(self._scrub_marker(), marker)

    def test_version4_store_from_3_7_0_is_rescrubbed_once(self):
        # Copies 3.7.0 stored and marked scrubbed (version 4) are scrubbed
        # again with the wider 3.7.1 redaction, in the log and on disk.
        store = WorkspaceStore(self.path)
        store._connect().close()
        secrets = ('PwSource371a', '5077486578417267', 'PwSslKey371c')
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            ids = [
                _insert_raw_audit(conn, operation='editor_run', statements=[
                    "CALL mysql.rds_set_external_source('db1', 3306, 'repl', '%s', 'bin.000001', 4, 0)"
                    % secrets[0]]),
                _insert_raw_audit(conn, operation='editor_run', statements=[
                    "CALL mysql.rds_set_external_master('db1', 3306, 'repl', 0x%s, 'bin.000001', 4, 0)"
                    % secrets[1]]),
                _insert_raw_audit(conn, operation='editor_run', statements=[
                    "CALL mysql.rds_import_binlog_ssl_material('{\"ssl_key\":\"%s\"}')" % secrets[2]]),
            ]
            row = conn.execute('SELECT value FROM settings WHERE key = ?',
                               (workspace_store._AUDIT_REDACTION_SETTING,)).fetchone()
            marker = json.loads(row[0])
            # As 3.7.0 left it: these rows were scanned at version 4.
            top = conn.execute('SELECT MAX(rowid) FROM audit').fetchone()[0]
            marker.update(version=4, done=True, phase='done', scrubbed_rowid=top)
            conn.execute('UPDATE settings SET value = ? WHERE key = ?',
                         (json.dumps(marker), workspace_store._AUDIT_REDACTION_SETTING))
            conn.commit()
        WorkspaceStore(self.path)._connect().close()
        self.assertEqual(self._scrub_marker()['version'], workspace_store._AUDIT_SCRUB_VERSION)
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            stored = ' '.join(r[0] or '' for r in conn.execute('SELECT statements FROM audit'))
        for secret in secrets:
            self.assertNotIn(secret, stored, secret)
        self.assertEqual(len(ids), 3)

    def test_saved_query_delete_resets_saved_scrub_source(self):
        store = WorkspaceStore(self.path)
        store._connect().close()
        key = store.saved_query_save(
            {'schema_version': 'saved-query-1.0', 'name': 'q', 'folder': '',
             'sql': 'SELECT 1', 'note': '', 'database': None}, 100, 4 << 20)
        store._connect().close()
        marker = self._scrub_marker()
        self.assertTrue(marker['done'])
        self.assertGreater(marker['saved_scrubbed_rowid'], 0)
        store.saved_query_delete(key)
        marker = self._scrub_marker()
        self.assertEqual(marker['saved_scrubbed_rowid'], 0)

    def _assert_no_marker_in_reads(self, store):
        records = store.audit_records()
        self.assertTrue(records)
        encoded_records = json.dumps(records, ensure_ascii=False)
        self.assertNotIn(MARKER, encoded_records)
        self.assertNotIn(MARKER_HEX, encoded_records.lower())

        export_json = dbops.audit_export(store, fmt='json')['content']
        self.assertNotIn(MARKER, export_json)
        self.assertNotIn(MARKER_HEX, export_json.lower())

        export_csv = dbops.audit_export(store, fmt='csv')['content']
        self.assertNotIn(MARKER, export_csv)
        self.assertNotIn(MARKER_HEX, export_csv.lower())

        obj_records = store.audit_object_records('db.local:3306', 'parameter', {'name': 'vsql_rest.jwt_secret'})
        self.assertTrue(obj_records, 'target.name must remain intact for object history lookup')
        encoded_obj = json.dumps(obj_records, ensure_ascii=False)
        self.assertNotIn(MARKER, encoded_obj)
        self.assertNotIn(MARKER_HEX, encoded_obj.lower())

    def test_read_path_redacts_all_spellings_even_without_at_rest_scrub(self):
        # Explicitly skip the scrub to exercise read redaction independently of
        # the incremental scan of rows written after a completed scrub.
        ids = self._seed_legacy_db(wal=False, clear_marker=False)
        store = WorkspaceStore(self.path)
        with mock.patch.object(WorkspaceStore, '_scrub_audit_secrets'):
            self._assert_no_marker_in_reads(store)
            by_id = {r['id']: r for r in store.audit_records()}
        self.assertIn(MARKER_BYTES, self.path.read_bytes())
        target_rec = by_id[ids['target_fields']]
        self.assertEqual(target_rec['target']['name'], 'vsql_rest.jwt_secret')
        for field in ('requested', 'value', 'statement', 'display', 'literal', 'global_value', 'error'):
            self.assertEqual(target_rec['target'][field], dbops.REDACTED, field)
        self.assertEqual(target_rec['target']['sent'], [dbops.REDACTED])
        self.assertEqual(target_rec['target']['undo'], [dbops.REDACTED])
        self.assertEqual(target_rec['target']['persisted_state']['value'], dbops.REDACTED)
        self.assertEqual(target_rec['after']['global'], dbops.REDACTED)
        self.assertEqual(target_rec['after']['persisted'], dbops.REDACTED)
        self.assertEqual(target_rec['after']['persisted_state']['value'], dbops.REDACTED)

    def test_reopen_scrubs_sqlite_and_wal_bytes_and_keeps_sidecar_permissions(self):
        for wal in (False, True):
            with self.subTest(wal=wal):
                sub_path = Path(self.temp.name) / ('wal_%s' % wal) / 'workspace.sqlite3'
                self.path = sub_path
                self._seed_legacy_db(wal=wal, clear_marker=True)

                # Confirm the raw secret is on disk before reopening WorkspaceStore.
                holder = None
                if wal:
                    # Keep a second connection open so -wal and -shm stay present with pre-scrub frames.
                    holder = sqlite3.connect(str(sub_path))
                    self.addCleanup(holder.close)
                    holder.execute('PRAGMA journal_mode = WAL')
                    holder.execute('PRAGMA wal_autocheckpoint = 0')
                    _insert_raw_audit(
                        holder, operation='set_global',
                        statements=["SET GLOBAL vsql_rest.jwt_secret = '%s'" % MARKER],
                        target={'name': 'vsql_rest.jwt_secret', 'requested': MARKER},
                        message='Set vsql_rest.jwt_secret globally: a -> %s.' % MARKER,
                        attempted_at='2026-10-01T12:05:00.000000+00:00')
                    holder.commit()
                    wal_path = Path(str(sub_path) + '-wal')
                    shm_path = Path(str(sub_path) + '-shm')
                    self.assertTrue(wal_path.exists())
                    self.assertTrue(MARKER_BYTES in sub_path.read_bytes() or MARKER_BYTES in wal_path.read_bytes())
                    if os.name == 'posix':
                        os.chmod(str(wal_path), 0o666)
                        os.chmod(str(shm_path), 0o666)
                else:
                    self.assertIn(MARKER_BYTES, sub_path.read_bytes())

                store = WorkspaceStore(sub_path)
                self._assert_no_marker_in_reads(store)

                if wal and os.name == 'posix':
                    for suffix in ('-wal', '-shm'):
                        sidecar = Path(str(sub_path) + suffix)
                        if sidecar.exists():
                            self.assertEqual(sidecar.stat().st_mode & 0o777, 0o600, suffix)

                if holder is not None:
                    holder.close()

                # Checkpoint WAL (no-op in rollback mode), then verify raw DB and WAL bytes.
                with contextlib.closing(sqlite3.connect(str(sub_path))) as check_conn:
                    if wal:
                        check_conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                    self.assertEqual(check_conn.execute('PRAGMA user_version').fetchone()[0],
                                     workspace_store.STORE_VERSION)

                db_bytes = sub_path.read_bytes()
                self.assertNotIn(MARKER_BYTES, db_bytes)
                self.assertNotIn(MARKER_HEX_BYTES, db_bytes.lower())
                wal_path = Path(str(sub_path) + '-wal')
                if wal_path.exists():
                    wal_bytes = wal_path.read_bytes()
                    self.assertNotIn(MARKER_BYTES, wal_bytes)
                    self.assertNotIn(MARKER_HEX_BYTES, wal_bytes.lower())

    def test_non_secret_variable_row_is_unchanged_byte_for_byte(self):
        self._seed_legacy_db(wal=False, clear_marker=True)
        # Use non-default JSON spacing to prove the row is never re-serialized or updated.
        non_secret_statements = '[  "/*myflames:variable*/ SET GLOBAL max_connections = 500"  ]'
        non_secret_target = '{"mode":   "global",  "name": "max_connections", "requested": "500", "value": "500"}'
        non_secret_verified = '[ "statement",  "global value" ]'
        non_secret_policy = '{"action":  "confirm"}'
        non_secret_message = 'Set max_connections globally: 151 -> 500.'
        non_secret_after = '{"global":  "500", "global_read": true}'
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            non_secret_id = _insert_raw_audit(
                conn, operation='set_global', statements=non_secret_statements,
                target=non_secret_target, verified=non_secret_verified,
                policy=non_secret_policy, message=non_secret_message,
                after=non_secret_after, attempted_at='2026-10-01T13:00:00.000000+00:00')
            conn.commit()
            before_row = conn.execute(
                'SELECT %s FROM audit WHERE id = ?' % ', '.join(workspace_store.AUDIT_COLUMNS),
                (non_secret_id,),
            ).fetchone()

        store = WorkspaceStore(self.path)
        self._assert_no_marker_in_reads(store)

        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            after_row = conn.execute(
                'SELECT %s FROM audit WHERE id = ?' % ', '.join(workspace_store.AUDIT_COLUMNS),
                (non_secret_id,),
            ).fetchone()
        self.assertEqual(after_row, before_row)
        self.assertEqual(after_row[workspace_store.AUDIT_COLUMNS.index('statements')], non_secret_statements)
        self.assertEqual(after_row[workspace_store.AUDIT_COLUMNS.index('target')], non_secret_target)
        self.assertEqual(after_row[workspace_store.AUDIT_COLUMNS.index('message')], non_secret_message)
        self.assertEqual(after_row[workspace_store.AUDIT_COLUMNS.index('after')], non_secret_after)

    def test_stale_cancel_message_preserves_only_the_exact_value_free_warning(self):
        warning = ("Cancelled. This review had already been used or had expired, "
                   "so check the change's result before retrying.")
        fallback = workspace_store._SENSITIVE_AUDIT_MESSAGE
        cases = (
            (warning, warning),
            (warning + ' ' + MARKER, fallback),
            (MARKER + ' ' + warning, fallback),
            (warning + MARKER_HEX, fallback),
            (warning + ' ', fallback),
            (' ' + warning, fallback),
            (warning + '\n', fallback),
            (fallback + ' ' + warning, fallback),
            ('', fallback),
            (None, fallback),
        )
        store = WorkspaceStore(self.path)
        store._connect().close()
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            rows = [(_insert_raw_audit(
                conn, status='declined', statements=[dbops.REDACTED],
                target={'name': 'vsql_rest.jwt_secret', 'requested': MARKER},
                message=message), expected) for message, expected in cases]
            conn.commit()

        # Exercise read redaction independently, before at-rest cleanup can
        # replace attacker-controlled additions to the allowed sentence.
        with mock.patch.object(WorkspaceStore, '_scrub_audit_secrets'):
            records = {row['id']: row for row in store.audit_records()}
        for row_id, expected in rows:
            with self.subTest(row_id=row_id, phase='read'):
                self.assertEqual(records[row_id]['message'], expected)
                self.assertNotIn(MARKER, json.dumps(records[row_id]))
                self.assertNotIn(MARKER_HEX, json.dumps(records[row_id]))

        store._connect().close()
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            for row_id, expected in rows:
                with self.subTest(row_id=row_id, phase='stored'):
                    self.assertEqual(conn.execute(
                        'SELECT message FROM audit WHERE id = ?', (row_id,)).fetchone()[0], expected)
        self.assertTrue(self._scrub_marker()['done'])
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())
        self.assertNotIn(MARKER_HEX_BYTES, self.path.read_bytes().lower())

    def test_second_open_writes_nothing(self):
        self._seed_legacy_db(wal=False, clear_marker=True)
        # First open runs the scrub.
        WorkspaceStore(self.path).audit_records()
        before_bytes = self.path.read_bytes()

        # Second open with a fresh WorkspaceStore must execute no writes or write-locks.
        executed = []
        total_changes = []
        real_connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(lambda sql: executed.append(sql))
            return conn

        with mock.patch.object(workspace_store.sqlite3, 'connect', side_effect=traced_connect):
            reopened = WorkspaceStore(self.path)
            with contextlib.closing(reopened._connect()) as conn:
                total_changes.append(conn.total_changes)

        self.assertEqual(total_changes, [0])
        write_sql = [sql for sql in executed
                     if sql.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE', 'REPLACE', 'BEGIN IMMEDIATE'))]
        self.assertEqual(write_sql, [], executed)
        self.assertEqual(self.path.read_bytes(), before_bytes)

    def test_second_open_reuses_done_marker_without_json_decode(self):
        WorkspaceStore(self.path)._connect().close()
        store = WorkspaceStore(self.path)
        with mock.patch.object(workspace_store.json, 'loads', wraps=json.loads) as loads:
            store._connect().close()
            self.assertEqual(loads.call_count, 1)
            loads.reset_mock()
            with mock.patch.object(workspace_store, '_scrub_max_rowid',
                                   wraps=workspace_store._scrub_max_rowid) as maximum:
                store._connect().close()
            self.assertEqual(loads.call_count, 0)
            self.assertEqual(maximum.call_count, len(workspace_store._AUDIT_SCRUB_SOURCES))
        self.assertEqual(store._audit_secret_scrubbed, workspace_store._secret_inventory_hash())

    def test_marker_text_changed_by_another_connection_is_reparsed(self):
        store = WorkspaceStore(self.path)
        store._connect().close()
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
            raw = conn.execute('SELECT value FROM settings WHERE key = ?',
                               (workspace_store._AUDIT_REDACTION_SETTING,)).fetchone()[0]
            changed = raw + '\n'
            conn.execute('UPDATE settings SET value = ? WHERE key = ?',
                         (changed, workspace_store._AUDIT_REDACTION_SETTING))
        with mock.patch.object(workspace_store.json, 'loads', wraps=json.loads) as loads:
            store._connect().close()
            loads.assert_called_once_with(changed)
            loads.reset_mock()
            store._connect().close()
            self.assertEqual(loads.call_count, 0)
        self.assertEqual(store._audit_secret_scrubbed, workspace_store._secret_inventory_hash())

    def test_cached_marker_state_is_copied_before_progress_changes(self):
        store = WorkspaceStore(self.path)
        store._connect().close()
        with contextlib.closing(store._connect()) as conn, \
                mock.patch.object(workspace_store.json, 'loads', wraps=json.loads) as loads:
            original = workspace_store._load_scrub_state(conn, store)
            progress = workspace_store._load_scrub_state(conn, store)
            progress.update(phase='scan', done=False, scrubbed_rowid=2 ** 70)
            self.assertEqual(workspace_store._load_scrub_state(conn, store), original)
            self.assertEqual(loads.call_count, 0)

    def test_invalid_replacement_marker_cannot_reuse_cached_completion(self):
        # Keep MAX(rowid) unchanged while an older writer replaces a row and
        # invalidates the marker. A cached done state must not hide its secret.
        store = WorkspaceStore(self.path)
        store._connect().close()
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
            row_id = _insert_raw_audit(conn, statements=['SELECT 1'])
        store._connect().close()
        watermark = self._scrub_marker()['scrubbed_rowid']
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
            conn.execute('UPDATE audit SET statements = ?, target = ? WHERE id = ?',
                         (json.dumps(["SET GLOBAL vsql_rest.jwt_secret = '%s'" % MARKER]),
                          json.dumps({'name': 'vsql_rest.jwt_secret', 'value': MARKER}), row_id))
            conn.execute('UPDATE settings SET value = ? WHERE key = ?',
                         ('not json', workspace_store._AUDIT_REDACTION_SETTING))
            self.assertEqual(conn.execute('SELECT MAX(rowid) FROM audit').fetchone()[0], watermark)
        with mock.patch.object(workspace_store, '_scrub_audit_row',
                               wraps=workspace_store._scrub_audit_row) as scrub_row:
            store._connect().close()
        self.assertEqual(scrub_row.call_count, 1)
        self.assertTrue(self._scrub_marker()['done'])
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())

    def _scrub_marker(self):
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            row = conn.execute('SELECT value FROM settings WHERE key = ?',
                               (workspace_store._AUDIT_REDACTION_SETTING,)).fetchone()
        return json.loads(row[0]) if row else None

    def test_exit_at_vacuum_leaves_pending_marker_and_next_open_finishes(self):
        self._seed_legacy_db()
        store = WorkspaceStore(self.path)

        def interrupt_vacuum(conn, statement, parameters):
            if statement.strip().upper() == 'VACUUM':
                raise SystemExit('simulated exit during VACUUM')

        with _intercept_execute(interrupt_vacuum), self.assertRaises(SystemExit):
            store._connect()
        marker = self._scrub_marker()
        self.assertEqual(marker['phase'], 'vacuum')
        self.assertFalse(marker.get('done', False))
        self.assertGreater(marker['last_rowid'], 0)
        self.assertFalse(hasattr(store, '_audit_secret_scrubbed'))

        store._connect().close()
        finished = self._scrub_marker()
        self.assertEqual(finished['phase'], 'done')
        self.assertTrue(finished['done'])
        self.assertEqual(finished['scrubbed_rowid'], marker['last_rowid'])
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())

    def test_vacuum_error_needs_no_retry_marker_write(self):
        self._seed_legacy_db()
        vacuum_failed = []

        def fail_vacuum_and_later_writes(conn, statement, parameters):
            if statement.strip().upper() == 'VACUUM':
                vacuum_failed.append(True)
                raise sqlite3.OperationalError('database is busy')
            if vacuum_failed and statement.lstrip().upper().startswith(('INSERT', 'UPDATE', 'REPLACE')):
                raise sqlite3.DatabaseError('retry marker cannot be written')

        store = WorkspaceStore(self.path)
        with _intercept_execute(fail_vacuum_and_later_writes):
            with contextlib.closing(store._connect()) as conn:
                self.assertFalse(conn.in_transaction)
                self.assertEqual(conn.isolation_level, '')
        self.assertEqual(len(vacuum_failed), 1)
        self.assertEqual(self._scrub_marker()['phase'], 'vacuum')
        self.assertFalse(self._scrub_marker().get('done', False))
        self.assertFalse(hasattr(store, '_audit_secret_scrubbed'))

        store._connect().close()
        self.assertTrue(self._scrub_marker()['done'])
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())

    def test_done_marker_write_failure_keeps_vacuum_pending(self):
        self._seed_legacy_db()
        rejected = []

        def fail_completion(conn, statement, parameters):
            if (statement.lstrip().upper().startswith(('INSERT', 'REPLACE'))
                    and len(parameters) == 2
                    and parameters[0] == workspace_store._AUDIT_REDACTION_SETTING
                    and json.loads(parameters[1]).get('done') is True):
                rejected.append(True)
                raise sqlite3.DatabaseError('completion marker cannot be written')

        store = WorkspaceStore(self.path)
        with _intercept_execute(fail_completion):
            with contextlib.closing(store._connect()) as conn:
                self.assertFalse(conn.in_transaction)
        self.assertEqual(rejected, [True])
        self.assertEqual(self._scrub_marker()['phase'], 'vacuum')
        self.assertFalse(self._scrub_marker().get('done', False))
        self.assertFalse(hasattr(store, '_audit_secret_scrubbed'))

        store._connect().close()
        self.assertTrue(self._scrub_marker()['done'])

    def test_initial_scrub_vacuums_secrets_left_by_purge_without_live_rows(self):
        store = WorkspaceStore(self.path)
        store._connect().close()
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            conn.execute('PRAGMA secure_delete = OFF')
            conn.execute('DELETE FROM settings WHERE key = ?',
                         (workspace_store._AUDIT_REDACTION_SETTING,))
            for index in range(24):
                _insert_raw_audit(
                    conn, row_id='purged-%d' % index,
                    statements=["SET GLOBAL vsql_rest.jwt_secret = '%s'" % (MARKER * 1024)],
                    target={'name': 'vsql_rest.jwt_secret'})
            conn.commit()

        # Model a purge by a pre-scrub version with SQLite's secure delete off.
        def old_open(store, conn):
            conn.execute('PRAGMA secure_delete = OFF')

        with mock.patch.object(WorkspaceStore, '_scrub_audit_secrets', new=old_open):
            self.assertEqual(store.audit_purge(0), 24)
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM audit').fetchone()[0], 0)
            self.assertGreater(conn.execute('PRAGMA freelist_count').fetchone()[0], 0)
        self.assertIn(MARKER_BYTES, self.path.read_bytes())

        with mock.patch.object(workspace_store, '_scrub_audit_row',
                               wraps=workspace_store._scrub_audit_row) as scrub_row:
            store._connect().close()
        self.assertEqual(scrub_row.call_count, 0)
        self.assertTrue(self._scrub_marker()['done'])
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            self.assertEqual(conn.execute('PRAGMA freelist_count').fetchone()[0], 0)

    def test_legacy_done_marker_requires_one_physical_cleanup(self):
        store = WorkspaceStore(self.path)
        store._connect().close()
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            _insert_raw_audit(conn, statements=['SELECT 1'])
            conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                         (workspace_store._AUDIT_REDACTION_SETTING,
                          json.dumps({'inventory': workspace_store._secret_inventory_hash(), 'done': True})))
            conn.commit()
        vacuums = []

        def track_vacuum(conn, statement, parameters):
            if statement.strip().upper() == 'VACUUM':
                vacuums.append(statement)

        with _intercept_execute(track_vacuum):
            store._connect().close()
            store._connect().close()
        self.assertEqual(len(vacuums), 1)
        marker = self._scrub_marker()
        self.assertTrue(marker['done'])
        self.assertEqual(marker['phase'], 'done')
        self.assertEqual(marker['scrubbed_rowid'], 1)

    def test_row_inserted_after_done_is_scrubbed_on_same_store_next_open(self):
        self._seed_legacy_db()
        store = WorkspaceStore(self.path)
        store._connect().close()
        first_marker = self._scrub_marker()
        self.assertTrue(first_marker['done'])
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            row_id = _insert_raw_audit(
                conn, statements=["SET GLOBAL vsql_rest.jwt_secret = '%s'" % MARKER],
                target={'name': 'vsql_rest.jwt_secret', 'requested': MARKER})
            rowid = conn.execute('SELECT rowid FROM audit WHERE id = ?', (row_id,)).fetchone()[0]
            conn.commit()
        self.assertGreater(rowid, first_marker['scrubbed_rowid'])
        self.assertIn(MARKER_BYTES, self.path.read_bytes())

        with mock.patch.object(workspace_store, '_scrub_audit_row',
                               wraps=workspace_store._scrub_audit_row) as scrub_row:
            store._connect().close()
        self.assertEqual(scrub_row.call_count, 1)
        marker = self._scrub_marker()
        self.assertTrue(marker['done'])
        self.assertEqual(marker['scrubbed_rowid'], rowid)
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())

    def test_clean_incremental_pass_advances_watermark_without_vacuum(self):
        store = WorkspaceStore(self.path)
        store._connect().close()
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            row_id = _insert_raw_audit(conn, statements=['SELECT 1'])
            rowid = conn.execute('SELECT rowid FROM audit WHERE id = ?', (row_id,)).fetchone()[0]
            conn.commit()
        vacuums = []

        def track_vacuum(conn, statement, parameters):
            if statement.strip().upper() == 'VACUUM':
                vacuums.append(statement)

        with _intercept_execute(track_vacuum), \
                mock.patch.object(workspace_store, '_scrub_audit_row',
                                  wraps=workspace_store._scrub_audit_row) as scrub_row:
            store._connect().close()
            store._connect().close()
        self.assertEqual(scrub_row.call_count, 1)
        self.assertEqual(vacuums, [])
        self.assertTrue(self._scrub_marker()['done'])
        self.assertEqual(self._scrub_marker()['scrubbed_rowid'], rowid)

    def test_full_purge_then_reused_rowid_is_scrubbed_on_next_open(self):
        # The one-row case proves a reused MAX(rowid) equal to the previous
        # watermark cannot hide the replacement row between two store opens.
        for count in (1, 5):
            with self.subTest(count=count):
                self.path = Path(self.temp.name) / ('purge-%d' % count) / 'workspace.sqlite3'
                store = WorkspaceStore(self.path)
                store._connect().close()
                with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
                    for index in range(count):
                        _insert_raw_audit(conn, statements=['SELECT %d' % index])
                store._connect().close()
                self.assertEqual(self._scrub_marker()['scrubbed_rowid'], count)
                self.assertEqual(store.audit_purge(0), count)
                self.assertEqual(self._scrub_marker()['scrubbed_rowid'], 0)
                with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
                    row_id = _insert_raw_audit(
                        conn, statements=["SET GLOBAL vsql_rest.jwt_secret = '%s'" % MARKER],
                        target={'name': 'vsql_rest.jwt_secret', 'requested': MARKER})
                    self.assertEqual(conn.execute('SELECT rowid FROM audit WHERE id = ?',
                                                  (row_id,)).fetchone()[0], 1)
                self.assertIn(MARKER_BYTES, self.path.read_bytes())
                records = store.audit_records(record_id=row_id)
                self.assertEqual(len(records), 1)
                self.assertNotIn(MARKER, json.dumps(records))
                with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
                    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                    stored = conn.execute('SELECT statements, target FROM audit WHERE id = ?',
                                          (row_id,)).fetchone()
                self.assertNotIn(MARKER, json.dumps(stored))
                self.assertNotIn(MARKER_BYTES, self.path.read_bytes())
                self.assertTrue(self._scrub_marker()['done'])
                self.assertEqual(self._scrub_marker()['scrubbed_rowid'], 1)

    def test_open_resets_watermark_when_raw_purge_lowers_maximum(self):
        store = WorkspaceStore(self.path)
        store._connect().close()
        for refill in (False, True):
            with self.subTest(refill=refill):
                with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
                    for index in range(5):
                        _insert_raw_audit(conn, statements=['SELECT %d' % index])
                store._connect().close()
                self.assertGreaterEqual(self._scrub_marker()['scrubbed_rowid'], 5)
                with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
                    conn.execute('DELETE FROM audit')
                    if refill:
                        _insert_raw_audit(
                            conn, statements=["SET GLOBAL vsql_rest.jwt_secret = '%s'" % MARKER],
                            target={'name': 'vsql_rest.jwt_secret', 'requested': MARKER})
                store._connect().close()
                marker = self._scrub_marker()
                self.assertTrue(marker['done'])
                self.assertEqual(marker['scrubbed_rowid'], 1 if refill else 0)
                with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
                    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                self.assertNotIn(MARKER_BYTES, self.path.read_bytes())

    def test_invalid_marker_rowids_restart_from_zero_without_failing_open(self):
        store = WorkspaceStore(self.path)
        store._connect().close()
        for field, phase in (('last_rowid', 'scan'), ('last_rowid', 'vacuum'),
                             ('scrubbed_rowid', 'done')):
            for value in (2 ** 70, -1, True, '2', 1.5, None):
                with self.subTest(field=field, phase=phase, value=value):
                    marker = {'inventory': workspace_store._secret_inventory_hash(),
                              'phase': phase, 'done': phase == 'done',
                              'last_rowid': 0, 'scrubbed_rowid': 0}
                    marker[field] = value
                    with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
                        _insert_raw_audit(
                            conn, statements=["SET GLOBAL vsql_rest.jwt_secret = '%s'" % MARKER],
                            target={'name': 'vsql_rest.jwt_secret', 'requested': MARKER})
                        conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                                     (workspace_store._AUDIT_REDACTION_SETTING, json.dumps(marker)))
                        conn.commit()
                    store._connect().close()
                    finished = self._scrub_marker()
                    self.assertTrue(finished['done'])
                    self.assertNotIn(MARKER_BYTES, self.path.read_bytes())
                    self.assertGreaterEqual(finished['scrubbed_rowid'], 0)
                    self.assertLessEqual(finished['scrubbed_rowid'], 2 ** 63 - 1)

    def test_incremental_batches_keep_cleanup_pending_until_clean_tail_finishes(self):
        self._seed_legacy_db()
        store = WorkspaceStore(self.path)
        store._connect().close()
        baseline = self._scrub_marker()['scrubbed_rowid']
        rowids = []
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            for index in range(5):
                statements = (["SET GLOBAL vsql_rest.jwt_secret = '%s'" % MARKER]
                              if index == 0 else ['SELECT %d' % index])
                row_id = _insert_raw_audit(conn, statements=statements)
                rowids.append(conn.execute('SELECT rowid FROM audit WHERE id = ?',
                                           (row_id,)).fetchone()[0])
            conn.commit()
        self.assertGreater(rowids[0], baseline)
        vacuums = []

        def track_vacuum(conn, statement, parameters):
            if statement.strip().upper() == 'VACUUM':
                vacuums.append(statement)

        # The scrub imports time locally. One tick per row expires its
        # per-row deadline exactly at the two-row batch boundary.
        with _intercept_execute(track_vacuum), \
                mock.patch.object(workspace_store, '_AUDIT_SCRUB_BATCH', 2), \
                mock.patch.object(workspace_store, '_AUDIT_SCRUB_BUDGET_SECONDS', 2.0), \
                mock.patch('time.monotonic', side_effect=itertools.count()), \
                mock.patch.object(workspace_store, '_scrub_audit_row',
                                  wraps=workspace_store._scrub_audit_row) as scrub_row:
            for completed_count in (2, 4):
                store._connect().close()
                pending = self._scrub_marker()
                self.assertEqual(pending['phase'], 'scan')
                self.assertFalse(pending['done'])
                self.assertTrue(pending['needs_vacuum'])
                self.assertEqual(pending['last_rowid'], rowids[completed_count - 1])
                self.assertEqual(pending['scrubbed_rowid'], baseline)
                self.assertEqual(scrub_row.call_count, completed_count)
                self.assertEqual(vacuums, [])

            store._connect().close()
            finished = self._scrub_marker()
            self.assertTrue(finished['done'])
            self.assertEqual(finished['phase'], 'done')
            self.assertEqual(finished['scrubbed_rowid'], rowids[-1])
            self.assertEqual(scrub_row.call_count, 5)
            self.assertEqual(len(vacuums), 1)
            # A later open must neither revisit earlier rows nor repeat cleanup.
            store._connect().close()
            self.assertEqual(scrub_row.call_count, 5)
            self.assertEqual(len(vacuums), 1)
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())

    def test_row_recursion_error_blanks_sensitive_fields_by_rowid_and_continues(self):
        store = WorkspaceStore(self.path)
        store._connect().close()
        bad_statements = json.dumps(['SELECT 123'])
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            bad_id = _insert_raw_audit(
                conn, statements=bad_statements,
                target={'name': 'vsql_rest.jwt_secret', 'value': MARKER},
                verified={'value': MARKER}, policy={'value': MARKER},
                after={'value': MARKER}, message=MARKER)
            bad_rowid = conn.execute('SELECT rowid FROM audit WHERE id = ?', (bad_id,)).fetchone()[0]
            good_id = _insert_raw_audit(
                conn, statements=["SET GLOBAL vsql_rest.jwt_secret = '%s'" % MARKER],
                target={'name': 'vsql_rest.jwt_secret', 'value': MARKER})
            good_rowid = conn.execute('SELECT rowid FROM audit WHERE id = ?', (good_id,)).fetchone()[0]
            # SQLite permits NULL in this legacy TEXT PRIMARY KEY. Both the
            # fallback update and ordinary redaction must use the actual rowid.
            conn.execute('UPDATE audit SET id = NULL WHERE id IN (?, ?)', (bad_id, good_id))
            conn.commit()
        real_scrub = workspace_store._scrub_audit_row

        def scrub_or_raise(statements, target, verified, policy, message, after, *, operation=None):
            if statements == bad_statements:
                raise RecursionError('unreadable record')
            return real_scrub(statements, target, verified, policy, message, after, operation=operation)

        with mock.patch.object(workspace_store, '_scrub_audit_row', side_effect=scrub_or_raise) as scrub_row:
            store._connect().close()
        self.assertEqual(scrub_row.call_count, 2)
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            bad_row = conn.execute(
                'SELECT statements, target, verified, policy, after, message FROM audit WHERE rowid = ?',
                (bad_rowid,)).fetchone()
            good_row = conn.execute('SELECT statements, target FROM audit WHERE rowid = ?',
                                    (good_rowid,)).fetchone()
        self.assertEqual(bad_row, ('[]', None, None, None, None,
                                  'Audit record could not be read; its details were removed.'))
        self.assertIsNotNone(good_row)
        self.assertNotIn(MARKER, json.dumps(good_row))
        self.assertTrue(self._scrub_marker()['done'])
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())

    def test_unexpected_scrub_exception_does_not_fail_open_and_retries(self):
        self._seed_legacy_db()
        store = WorkspaceStore(self.path)
        for error in (RecursionError, OverflowError, ValueError):
            with self.subTest(error=error.__name__):
                store._audit_secret_scrubbed = workspace_store._secret_inventory_hash()
                with mock.patch.object(store, '_scrub_audit_secrets', side_effect=error('scrub failed')):
                    with contextlib.closing(store._connect()) as conn:
                        self.assertFalse(conn.in_transaction)
                        self.assertGreater(conn.execute('SELECT COUNT(*) FROM audit').fetchone()[0], 0)
                self.assertFalse(hasattr(store, '_audit_secret_scrubbed'))
        store._connect().close()
        self.assertTrue(self._scrub_marker()['done'])
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())

    def test_busy_wal_checkpoint_keeps_vacuum_phase_pending(self):
        self._seed_legacy_db(wal=True)
        checkpoints = []

        def busy_checkpoint(conn, statement, parameters):
            if statement.strip().upper() == 'PRAGMA WAL_CHECKPOINT(TRUNCATE)':
                checkpoints.append(statement)
                cursor = mock.Mock()
                cursor.fetchone.return_value = (1, 8, 3)
                return cursor

        store = WorkspaceStore(self.path)
        with _intercept_execute(busy_checkpoint):
            with contextlib.closing(store._connect()) as conn:
                self.assertFalse(conn.in_transaction)
        self.assertEqual(len(checkpoints), 1)
        self.assertEqual(self._scrub_marker()['phase'], 'vacuum')
        self.assertFalse(self._scrub_marker().get('done', False))
        self.assertFalse(hasattr(store, '_audit_secret_scrubbed'))

        store._connect().close()
        self.assertTrue(self._scrub_marker()['done'])
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())

    def test_malformed_json_target_row_survives_and_does_not_block_scrub(self):
        self._seed_legacy_db(wal=False, clear_marker=True)
        bad_target = '{"name": "vsql_rest.jwt_secret", "value": "' + MARKER
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            bad_id = _insert_raw_audit(
                conn, operation='set_global',
                statements=['SELECT 1'],
                target=bad_target,
                message='kept',
                attempted_at='2026-10-01T14:00:00.000000+00:00')
            conn.commit()

        store = WorkspaceStore(self.path)
        records = store.audit_records()
        by_id = {r['id']: r for r in records}
        self.assertIn(bad_id, by_id)
        self.assertEqual(by_id[bad_id]['target'], workspace_store._UNREADABLE_AUDIT_DETAILS)
        self.assertNotIn(MARKER, json.dumps(by_id[bad_id]))

        # Valid legacy secret rows were still scrubbed at rest.
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            stored = conn.execute('SELECT target FROM audit WHERE id = ?', (bad_id,)).fetchone()
        self.assertEqual(stored, (json.dumps(workspace_store._UNREADABLE_AUDIT_DETAILS),))

    def test_batched_time_budget_resumes_across_opens(self):
        WorkspaceStore(self.path)._connect().close()
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            conn.execute('DELETE FROM settings WHERE key = ?',
                         (workspace_store._AUDIT_REDACTION_SETTING,))
            for i in range(5):
                _insert_raw_audit(
                    conn, operation='set_global',
                    statements=["SET GLOBAL vsql_rest.jwt_secret = '%s'" % MARKER],
                    target={'name': 'vsql_rest.jwt_secret', 'requested': MARKER},
                    message='Set vsql_rest.jwt_secret globally: old -> %s.' % MARKER,
                    attempted_at='2026-10-01T12:00:%02d.000000+00:00' % i)
            conn.commit()

        # The scrub imports time locally. One tick per row expires its
        # per-row deadline exactly at the two-row batch boundary.
        with mock.patch.object(workspace_store, '_AUDIT_SCRUB_BATCH', 2), \
                mock.patch.object(workspace_store, '_AUDIT_SCRUB_BUDGET_SECONDS', 2.0), \
                mock.patch('time.monotonic', side_effect=itertools.count()):
            # Open 1 (a single audit_records() call) scrubs only 2 of 5 rows on
            # disk, while read-path redaction already hides the marker in all 5.
            store1 = WorkspaceStore(self.path)
            records = store1.audit_records()
            self.assertEqual(len(records), 5)
            self.assertNotIn(MARKER, json.dumps(records))
            with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
                raw_remaining = conn.execute(
                    "SELECT COUNT(*) FROM audit WHERE statements LIKE ?", ('%' + MARKER + '%',)).fetchone()[0]
                marker1 = json.loads(conn.execute(
                    'SELECT value FROM settings WHERE key = ?',
                    (workspace_store._AUDIT_REDACTION_SETTING,)).fetchone()[0])
            self.assertEqual(raw_remaining, 3)
            self.assertFalse(marker1['done'])

            # Open 2 processes next 2 rows (1 left).
            WorkspaceStore(self.path)._connect().close()
            with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
                raw_remaining = conn.execute(
                    "SELECT COUNT(*) FROM audit WHERE statements LIKE ?", ('%' + MARKER + '%',)).fetchone()[0]
            self.assertEqual(raw_remaining, 1)

            # Open 3 finishes the last row and marks done.
            WorkspaceStore(self.path)._connect().close()
            with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
                raw_remaining = conn.execute(
                    "SELECT COUNT(*) FROM audit WHERE statements LIKE ?", ('%' + MARKER + '%',)).fetchone()[0]
                marker3 = json.loads(conn.execute(
                    'SELECT value FROM settings WHERE key = ?',
                    (workspace_store._AUDIT_REDACTION_SETTING,)).fetchone()[0])
            self.assertEqual(raw_remaining, 0)
            self.assertTrue(marker3['done'])
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())

    def test_inventory_hash_change_triggers_new_scrub(self):
        future_var = 'vsql_future.api_secret'
        WorkspaceStore(self.path)._connect().close()
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            row_id = _insert_raw_audit(
                conn, operation='set_global',
                statements=["SET GLOBAL %s = '%s'" % (future_var, MARKER)],
                target={'name': future_var, 'mode': 'global', 'requested': MARKER, 'value': MARKER},
                message='Set %s globally: prev -> %s.' % (future_var, MARKER),
                after={'global': MARKER},
                attempted_at='2026-10-01T15:00:00.000000+00:00')
            conn.commit()

        # Before future_var enters _SECRET_VARIABLES, the row stays intact and marker is recorded.
        before_store = WorkspaceStore(self.path)
        before_records = before_store.audit_records(record_id=row_id)
        self.assertIn(MARKER, json.dumps(before_records))
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            first_marker = json.loads(conn.execute(
                'SELECT value FROM settings WHERE key = ?',
                (workspace_store._AUDIT_REDACTION_SETTING,)).fetchone()[0])
        self.assertTrue(first_marker['done'])

        # Adding future_var to _SECRET_VARIABLES changes the inventory hash and triggers a new scrub.
        expanded = dbops._SECRET_VARIABLES | frozenset((future_var,))
        with mock.patch.object(dbops, '_SECRET_VARIABLES', expanded):
            reopened = WorkspaceStore(self.path)
            after_records = reopened.audit_records(record_id=row_id)
            self.assertNotIn(MARKER, json.dumps(after_records))
            self.assertEqual(after_records[0]['target']['name'], future_var)
            self.assertEqual(after_records[0]['target']['requested'], dbops.REDACTED)
            self.assertEqual(after_records[0]['target']['value'], dbops.REDACTED)
            self.assertEqual(after_records[0]['after']['global'], dbops.REDACTED)

        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            second_marker = json.loads(conn.execute(
                'SELECT value FROM settings WHERE key = ?',
                (workspace_store._AUDIT_REDACTION_SETTING,)).fetchone()[0])
        self.assertTrue(second_marker['done'])
        self.assertNotEqual(second_marker['inventory'], first_marker['inventory'])
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())

    def test_locked_scrub_does_not_fail_reads_and_resumes_after_unlock(self):
        for wal in (False, True):
            with self.subTest(wal=wal):
                sub_path = Path(self.temp.name) / ('locked_%s' % wal) / 'workspace.sqlite3'
                self.path = sub_path
                self._seed_legacy_db(wal=wal, clear_marker=True)

                holder = sqlite3.connect(str(sub_path), timeout=10)
                self.addCleanup(holder.close)
                holder.isolation_level = None
                holder.execute('BEGIN IMMEDIATE')
                try:
                    store = WorkspaceStore(sub_path)
                    started = time.monotonic()
                    records = store.audit_records()
                    elapsed = time.monotonic() - started
                    self.assertLess(elapsed, 2.0)
                    self.assertTrue(records)
                    encoded = json.dumps(records, ensure_ascii=False)
                    self.assertNotIn(MARKER, encoded)
                    self.assertNotIn(MARKER_HEX, encoded.lower())
                    self.assertFalse(hasattr(store, '_audit_secret_scrubbed'))

                    # Raw row on disk must still be unscrubbed while the lock was held.
                    raw_remaining = holder.execute(
                        "SELECT COUNT(*) FROM audit WHERE statements LIKE ?",
                        ('%' + MARKER + '%',),
                    ).fetchone()[0]
                    self.assertGreater(raw_remaining, 0)
                finally:
                    if holder.in_transaction:
                        holder.execute('COMMIT')
                holder.close()

                # After the second connection commits, the next open (even on the
                # same WorkspaceStore instance) scrubs the row at rest.
                self._assert_no_marker_in_reads(store)
                self.assertEqual(getattr(store, '_audit_secret_scrubbed', None),
                                 workspace_store._secret_inventory_hash())
                with contextlib.closing(sqlite3.connect(str(sub_path))) as check_conn:
                    if wal:
                        check_conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                    raw_remaining = check_conn.execute(
                        "SELECT COUNT(*) FROM audit WHERE statements LIKE ?",
                        ('%' + MARKER + '%',),
                    ).fetchone()[0]
                self.assertEqual(raw_remaining, 0)
                self.assertNotIn(MARKER_BYTES, sub_path.read_bytes())
                self.assertNotIn(MARKER_HEX_BYTES, sub_path.read_bytes().lower())

    def test_failed_scrub_restores_connection_state_and_mid_tx_error_does_not_fail_open(self):
        self._seed_legacy_db(wal=False, clear_marker=True)

        # Case 1: lock contention during _connect leaves conn open with clean state.
        holder = sqlite3.connect(str(self.path), timeout=10)
        self.addCleanup(holder.close)
        holder.isolation_level = None
        holder.execute('BEGIN IMMEDIATE')
        try:
            store = WorkspaceStore(self.path)
            started = time.monotonic()
            with contextlib.closing(store._connect()) as conn:
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 2.0)
                self.assertFalse(conn.in_transaction)
                self.assertEqual(conn.isolation_level, '')
                self.assertEqual(conn.execute('PRAGMA busy_timeout').fetchone()[0], 10000)
                self.assertGreater(conn.execute('SELECT COUNT(*) FROM audit').fetchone()[0], 0)
            self.assertFalse(hasattr(store, '_audit_secret_scrubbed'))

            # Case 2: direct _scrub_audit_secrets failure restores non-default isolation/timeout.
            with contextlib.closing(sqlite3.connect(str(self.path), timeout=10)) as custom_conn:
                custom_conn.isolation_level = 'DEFERRED'
                custom_conn.execute('PRAGMA busy_timeout = 4321')
                with self.assertRaises(sqlite3.OperationalError):
                    store._scrub_audit_secrets(custom_conn)
                self.assertFalse(custom_conn.in_transaction)
                self.assertEqual(custom_conn.isolation_level, 'DEFERRED')
                self.assertEqual(custom_conn.execute('PRAGMA busy_timeout').fetchone()[0], 4321)
        finally:
            if holder.in_transaction:
                holder.execute('ROLLBACK')
        holder.close()

        # Case 3: sqlite3.Error raised inside the scrub transaction still leaves
        # _connect open, clean, and audit_records redacted.
        with contextlib.closing(sqlite3.connect(str(self.path))) as trig_conn, trig_conn:
            trig_conn.execute(
                "CREATE TRIGGER fail_audit_scrub BEFORE UPDATE ON audit "
                "BEGIN SELECT RAISE(ABORT, 'scrub blocked'); END"
            )
        store2 = WorkspaceStore(self.path)
        with contextlib.closing(store2._connect()) as conn:
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.isolation_level, '')
            self.assertEqual(conn.execute('PRAGMA busy_timeout').fetchone()[0], 10000)
        self.assertFalse(hasattr(store2, '_audit_secret_scrubbed'))
        records = store2.audit_records()
        self.assertTrue(records)
        self.assertNotIn(MARKER, json.dumps(records, ensure_ascii=False))

        # Removing the trigger allows the next open to complete the scrub.
        with contextlib.closing(sqlite3.connect(str(self.path))) as trig_conn, trig_conn:
            trig_conn.execute('DROP TRIGGER fail_audit_scrub')
        self._assert_no_marker_in_reads(store2)
        self.assertNotIn(MARKER_BYTES, self.path.read_bytes())


# Statements 3.7.0 stored in investigation evidence and editor tabs without
# hiding the password (release gate F1).
RDS_PW = 'RdsPw-1'
UNQUOTED_PW = 'Sup3rSecret'
RDS_CALL = "CALL mysql.rds_set_external_source('h', 3306, 'repl', '%s', 0)" % RDS_PW
ALTER_UNQUOTED = 'ALTER USER app IDENTIFIED BY %s' % UNQUOTED_PW
F1_SECRETS = (RDS_PW, UNQUOTED_PW)
CLEAN_SQL = 'SELECT id, name FROM app.users WHERE id = 42;'


class TestInvestigationAndSessionScrub(unittest.TestCase):
    """At-rest re-scrub of saved investigations and the saved session state."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(os.environ, {
            'HOME': self.temp.name,
            'USERPROFILE': self.temp.name,
            'MYFLAMES_SECRET_BACKEND': 'vault',
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('MYFLAMES_VAULT_PASSPHRASE', None)
        self.path = Path(self.temp.name) / '.myflames' / 'workspace.sqlite3'

    def _marker(self):
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            row = conn.execute('SELECT value FROM settings WHERE key = ?',
                               (workspace_store._AUDIT_REDACTION_SETTING,)).fetchone()
        return json.loads(row[0]) if row else None

    def _seed(self, version, secret=True):
        """A store as 3.7.0 (version 4) or a 3.7.1 pre-release (version 5) left it."""
        from myflames.watch import format_evidence_text
        WorkspaceStore(self.path)._connect().close()
        rds = RDS_CALL if secret else CLEAN_SQL
        alter = ALTER_UNQUOTED if secret else 'SHOW PROCESSLIST'
        data = {'schema_version': 'sessions-1.0', 'sessions': [
            {'id': 41, 'user': 'admin', 'host': '10.0.0.9', 'command': 'Query', 'time_s': 2, 'info': rds},
            {'id': 42, 'user': 'admin', 'host': '10.0.0.9', 'command': 'Query', 'time_s': 1, 'info': alter}]}
        bundle = {'schema_version': 'investigation-1.0', 'name': 'incident 42', 'notes': '', 'tags': [],
                  'baseline_id': '', 'plans': [],
                  'evidence': [{'id': 'e1', 'kind': 'sessions', 'captured_at': '2026-12-01T10:00:00Z',
                                'title': 'Sessions ' + alter, 'text': format_evidence_text('sessions', data),
                                'data': data, 'note': rds}]}
        state = {'version': 1, 'editor': {'tabs': [
            {'id': 't1', 'name': 'replication', 'sql': rds + ';'},
            {'id': 't2', 'name': 'rotate', 'sql': alter + '; -- typed without quotes'},
            {'id': 't3', 'name': 'clean', 'sql': CLEAN_SQL}]}}
        key = uuid.uuid4().hex
        updated = '2026-12-01T10:00:00.000000+00:00'
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            conn.execute("INSERT INTO records VALUES (?, 'investigation', ?, ?)",
                         (key, updated, json.dumps(bundle, allow_nan=False)))
            workspace_store._save_investigation_summary(conn, key, updated, bundle)
            conn.execute("INSERT OR REPLACE INTO session VALUES (1, 3, ?, ?, 1, 'c1', 1)",
                         (updated, json.dumps(state, allow_nan=False, separators=(',', ':'))))
            marker = {'inventory': workspace_store._secret_inventory_hash(),
                      'version': version, 'phase': 'done', 'done': True}
            for prefix, table, predicate, args in (
                    ('', 'audit', '', ()),
                    ('history_', 'records', ' AND kind = ?', ('editor_history',)),
                    ('snapshots_', 'parameter_snapshots', '', ()),
                    ('saved_', 'records', ' AND kind = ?', ('saved_query',))):
                marker[prefix + 'scrubbed_rowid'] = conn.execute(
                    'SELECT COALESCE(MAX(rowid), 0) FROM %s WHERE 1 = 1%s' % (table, predicate),
                    args).fetchone()[0]
            conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                         (workspace_store._AUDIT_REDACTION_SETTING, json.dumps(marker, sort_keys=True)))
            conn.commit()
            raw = {'payload': conn.execute("SELECT payload FROM records WHERE id = ?", (key,)).fetchone()[0],
                   'state': conn.execute('SELECT state FROM session').fetchone()[0]}
        return key, raw

    def _raw(self, key):
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            session = conn.execute('SELECT state FROM session').fetchone()
            return {'payload': conn.execute('SELECT payload FROM records WHERE id = ?', (key,)).fetchone()[0],
                    'state': session[0] if session else None,
                    'summaries': ' '.join(r[0] for r in conn.execute(
                        'SELECT payload FROM investigation_summaries'))}

    def _assert_secrets_gone(self, store, key):
        from myflames import ui
        raw = self._raw(key)
        ws = type('WS', (), {})()
        ws.store = store
        via_api = json.dumps(ui.api_response('/api/investigations/get', {'id': key}, ws), ensure_ascii=False)
        via_store = json.dumps(store.get('investigation', key), ensure_ascii=False)
        listed = json.dumps(store.list_investigations(), ensure_ascii=False)
        session = store.load_session()
        loaded = json.dumps(session, ensure_ascii=False)
        for secret in F1_SECRETS:
            for label, text in (('raw payload', raw['payload']), ('raw session', raw['state']),
                                ('raw summaries', raw['summaries']), ('investigations/get', via_api),
                                ('store.get', via_store), ('list_investigations', listed),
                                ('load_session', loaded)):
                self.assertNotIn(secret, text, '%s holds %s' % (label, secret))
        # Physically gone too: secure delete plus VACUUM, as for the other sources.
        db_bytes = self.path.read_bytes()
        for secret in F1_SECRETS:
            self.assertNotIn(secret.encode('utf-8'), db_bytes, secret)
        # The restored state is still a valid session, and a clean tab is untouched.
        state = session['state']
        self.assertEqual(workspace_store.validate_session_state(state), state)
        tabs = {tab['id']: tab for tab in state['editor']['tabs']}
        self.assertEqual(tabs['t3']['sql'], CLEAN_SQL)
        self.assertIn('[redacted]', tabs['t1']['sql'])
        self.assertIn('[redacted]', tabs['t2']['sql'])
        evidence = store.get('investigation', key)['evidence'][0]
        self.assertIn('[redacted]', evidence['title'])
        self.assertIn('[redacted]', evidence['text'])
        self.assertIn('[redacted]', evidence['note'])
        self.assertIn('[redacted]', evidence['data']['sessions'][0]['info'])
        marker = self._marker()
        self.assertEqual(marker['version'], workspace_store._AUDIT_SCRUB_VERSION)
        self.assertTrue(marker['done'])
        self.assertEqual(marker['phase'], 'done')

    def test_version4_store_from_3_7_0_rescrubs_investigations_and_session(self):
        key, raw = self._seed(version=4)
        for secret in F1_SECRETS:
            self.assertIn(secret, raw['payload'])
            self.assertIn(secret, raw['state'])
        store = WorkspaceStore(self.path)
        store._connect().close()
        self._assert_secrets_gone(store, key)

    def test_version5_prerelease_store_rescrubs_new_sources_once(self):
        key, _raw = self._seed(version=5)
        store = WorkspaceStore(self.path)
        store._connect().close()
        self._assert_secrets_gone(store, key)
        marker, after = self._marker(), self._raw(key)
        # One pass per version: the next open neither redacts nor writes.
        with mock.patch.object(dbops, 'redact', wraps=dbops.redact) as redact:
            WorkspaceStore(self.path)._connect().close()
        self.assertEqual(redact.call_count, 0)
        self.assertEqual(self._marker(), marker)
        self.assertEqual(self._raw(key)['payload'], after['payload'])
        self.assertEqual(self._raw(key)['state'], after['state'])

    def test_clean_investigation_and_session_read_back_byte_for_byte(self):
        key, raw = self._seed(version=4, secret=False)
        store = WorkspaceStore(self.path)
        store._connect().close()
        after = self._raw(key)
        self.assertEqual(after['payload'], raw['payload'])
        self.assertEqual(after['state'], raw['state'])
        self.assertEqual(self._marker()['version'], workspace_store._AUDIT_SCRUB_VERSION)
        tabs = store.load_session()['state']['editor']['tabs']
        self.assertEqual([tab['sql'] for tab in tabs], [CLEAN_SQL + ';', 'SHOW PROCESSLIST; -- typed without quotes',
                                                        CLEAN_SQL])

    def test_investigation_delete_resets_investigation_scrub_source(self):
        key, _raw = self._seed(version=4, secret=False)
        store = WorkspaceStore(self.path)
        store._connect().close()
        marker = self._marker()
        self.assertGreater(marker['investigations_scrubbed_rowid'], 0)
        self.assertEqual(marker['session_scrubbed_rowid'], 1)
        store.delete('investigation', key)
        self.assertEqual(self._marker()['investigations_scrubbed_rowid'], 0)

    def _bundle(self, name, note=''):
        return {'schema_version': 'investigation-1.0', 'name': name, 'notes': '', 'tags': [],
                'baseline_id': '', 'plans': [],
                'evidence': [{'id': 'e1', 'kind': 'sessions', 'captured_at': '2026-12-01T10:00:00Z',
                              'title': 'Sessions', 'text': 'one session', 'note': note}]}

    def test_own_investigation_save_is_not_decoded_again_on_next_open(self):
        # validate_bundle already redacted it: a 10 MiB bundle is not re-read.
        store = WorkspaceStore(self.path)
        store._connect().close()
        saved = store.save('investigation', self._bundle('mine', note=RDS_CALL))
        self.assertNotIn(RDS_PW, json.dumps(saved))
        marker = self._marker()
        self.assertTrue(marker['done'])
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            rowid = conn.execute('SELECT rowid FROM records WHERE id = ?', (saved['id'],)).fetchone()[0]
        self.assertEqual(marker['investigations_scrubbed_rowid'], rowid)
        with mock.patch.object(workspace_store, '_scrub_investigation_row',
                               wraps=workspace_store._scrub_investigation_row) as scrub:
            store._connect().close()
        self.assertEqual(scrub.call_count, 0)
        self.assertEqual(self._marker(), marker)

    def test_raw_row_below_own_save_is_still_scrubbed(self):
        store = WorkspaceStore(self.path)
        store._connect().close()
        older = uuid.uuid4().hex
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            # An older process appends a raw bundle after the scrub completed.
            conn.execute("INSERT INTO records VALUES (?, 'investigation', '2026-12-01T10:00:00+00:00', ?)",
                         (older, json.dumps(self._bundle('older', note=RDS_CALL))))
            conn.commit()
        # This save's own open does not reach the raw row (the scrub is held back),
        # so its watermark must not move over the raw row either.
        with mock.patch.object(WorkspaceStore, '_scrub_audit_secrets'):
            saved = store.save('investigation', self._bundle('mine'))
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            rowids = dict(conn.execute("SELECT id, rowid FROM records WHERE kind = 'investigation'"))
        self.assertLess(self._marker()['investigations_scrubbed_rowid'], rowids[older])
        store._connect().close()
        self.assertNotIn(RDS_PW, self._raw(older)['payload'])
        self.assertIn('[redacted]', store.get('investigation', older)['evidence'][0]['note'])
        self.assertEqual(self._marker()['investigations_scrubbed_rowid'], rowids[saved['id']])

    def test_unreadable_session_state_does_not_fail_open(self):
        key, _raw = self._seed(version=4)
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            conn.execute("UPDATE session SET state = '{not json'")
            conn.commit()
        store = WorkspaceStore(self.path)
        store._connect().close()
        # The malformed row is left as it is; the investigation is still scrubbed.
        self.assertEqual(self._raw(key)['state'], '{not json')
        self.assertNotIn(RDS_PW, self._raw(key)['payload'])
        self.assertTrue(self._marker()['done'])


SKIP_PW = 'Sk1pEcho-7'
_SKIP_ECHO = ("Error 'You have an error in your SQL syntax; check the manual that corresponds to your MySQL server "
              "version for the right syntax to use near '%s' PASSWORD EXPIRE NEVER' at line 1' on query. Default "
              "database: 'shop'. Query: 'CREATE USER 'u'@'%%' IDENTIFIED BY '%s' PASSWORD EXPIRE NEVER'"
              % (SKIP_PW, SKIP_PW))
_SKIP_WORKER = ("Worker 1 failed executing transaction 'ANONYMOUS' at source log binlog.000002, end_log_pos 1189; "
                + _SKIP_ECHO)
_SKIP_CLEAN = ("Error 'Duplicate entry '5' for key 't.PRIMARY'' on query. Default database: 'shop'. "
               "Query: 'INSERT INTO t VALUES (5)'")
_SKIP_GTID = 'aaaaaaaa-0000-0000-0000-000000000001:5'
# FXSEC-R2 R2: a failed statement that ends at the password, as 3.7.0 stored
# its applier text (dbops.redact read the server's closing quote as a doubled
# one and hid the rest). Checked against rows the real v3.7.0 package wrote
# (replication._skip_message, verify_identity, AuditTrail): the messages
# byte for byte, target and after value for value.
_SKIP_NEAR = ("Error 'You have an error in your SQL syntax; check the manual that corresponds to your MySQL server "
              "version for the right syntax to use near %s at line 1' on query. Default database: 'shop'. Query: '%s'")
_SKIP_AT_END = {
    'create': (1064, _SKIP_NEAR % ("''%s''" % SKIP_PW, "CREATE USER 'u'@'%' IDENTIFIED BY '[redacted]")),
    'alter': (1064, _SKIP_NEAR % ("'%s''" % SKIP_PW, "ALTER USER u IDENTIFIED BY '[redacted]")),
    'grant': (1064, _SKIP_NEAR % ("''%s''" % SKIP_PW, "GRANT ALL ON *.* TO u IDENTIFIED BY '[redacted]")),
    '1231': (1231, "Error 'Variable 'default_password_lifetime' can't be set to the value of '%s'' on query. "
                   "Default database: 'shop'. Query: 'ALTER USER u IDENTIFIED BY '[redacted]'" % SKIP_PW),
}
_SKIP_WORKER_PREFIX = ("Worker 1 failed executing transaction '%s' at source log binlog.000002, end_log_pos 1189; "
                       % _SKIP_GTID)


class TestReplicationSkipAuditScrub(unittest.TestCase):
    """FXSEC-CE N1: audit rows of replication skips stored by 3.7.0 keep the
    applier's text as dbops.redact left it, and a 1064 echo that starts at the
    password stays. The scrub applies the Replication view's projection
    (replication.display_error with the error number stored beside the text)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(os.environ, {'HOME': self.temp.name, 'USERPROFILE': self.temp.name,
                                           'MYFLAMES_SECRET_BACKEND': 'vault'})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('MYFLAMES_VAULT_PASSPHRASE', None)
        self.path = Path(self.temp.name) / '.myflames' / 'workspace.sqlite3'

    def _seed(self, version):
        """Rows shaped as 3.7.0 wrote them (myflames/replication.py at v3.7.0:
        identity :1974-1979, worker_error :2008-2011, _after_view :2350,
        _skip_message :2390-2392, check_expect diffs :2268-2282, loop
        unselected_error :3316): target and after through redact_value,
        the message through redact (dbops._json, _finish_fields)."""
        redact = dbops.redact
        identity = {'channel': '', 'method': 'empty_gtid_transaction', 'server_identity': {'server_uuid': 'u1'},
                    'last_sql_errno': 3030, 'last_sql_error': 'Worker 1 stopped: an earlier failure.',
                    'last_sql_error_timestamp': '2026-11-30 10:00:00', 'gtid': 'aaaaaaaa-0000-0000-0000-000000000001:5',
                    'position': {}, 'source': {},
                    'worker_error': {'errno': 1064, 'message': _SKIP_WORKER, 'timestamp': '2026-11-30 10:00:00',
                                     'table': None}}
        skipped = dict(identity, last_sql_errno=1064, last_sql_error=_SKIP_ECHO)
        skipped.pop('worker_error')
        clean = dict(skipped, last_sql_errno=1062, last_sql_error=_SKIP_CLEAN)
        after = {'present': True, 'sql_running': 'No', 'last_sql_errno': 1064, 'last_sql_error': _SKIP_ECHO,
                 'passed': False}
        tail = ' The skipped transaction is missing on this replica now; verify the affected tables.'
        rows = {
            'worker': dict(operation='replication_skip', target=identity, after=after,
                           message="Skipped transaction %s on channel '' (error 1064: %s).%s"
                                   % (identity['gtid'], _SKIP_WORKER, tail)),
            'refused': dict(operation='replication_skip', status='refused', target=clean,
                            message="Channel '' changed since you confirmed (the error number is now 1064; the "
                                    "error message is now %s; the error time is now 2026-11-30 10:05:00): someone "
                                    "may have fixed or skipped it already. Nothing was sent; read the channel "
                                    "again." % _SKIP_ECHO),
            'loop': dict(operation='replication_skip_loop', status='refused',
                         target={'channel': '', 'codes': [1062], 'stop_reason': 'unselected_error'},
                         message='Error 1064: ' + _SKIP_ECHO),
            'clean': dict(operation='replication_skip', target=clean,
                          after=dict(after, last_sql_errno=1062, last_sql_error=_SKIP_CLEAN),
                          message="Skipped transaction %s on channel '' (error 1062: %s).%s"
                                  % (clean['gtid'], _SKIP_CLEAN, tail)),
        }
        for row in rows.values():
            row.update(target=dbops.redact_value(row['target']), message=redact(row['message']),
                       after=dbops.redact_value(row['after']) if row.get('after') else None)
        return self._store(rows, version)

    def _store(self, rows, version):
        """Insert *rows* (target, after and message as 3.7.0 stored them)
        under a done marker of scrub *version*."""
        WorkspaceStore(self.path)._connect().close()
        ids = {}
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            for name, row in rows.items():
                ids[name] = _insert_raw_audit(
                    conn, operation=row['operation'], status=row.get('status', 'ok'), engine='mysql',
                    statements=['/*myflames:replication-skip*/ SET GTID_NEXT = \'%s\'' % _SKIP_GTID],
                    target=json.dumps(row['target'], ensure_ascii=False),
                    after=json.dumps(row['after'], ensure_ascii=False) if row.get('after') else None,
                    message=row['message'])
            marker = {'inventory': workspace_store._secret_inventory_hash(), 'version': version,
                      'phase': 'done', 'done': True}
            for prefix, table, _columns, predicate, args in workspace_store._AUDIT_SCRUB_SOURCES:
                marker[prefix + 'scrubbed_rowid'] = conn.execute(
                    'SELECT COALESCE(MAX(rowid), 0) FROM %s WHERE 1 = 1%s' % (table, predicate),
                    args).fetchone()[0]
            conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                         (workspace_store._AUDIT_REDACTION_SETTING, json.dumps(marker, sort_keys=True)))
            conn.commit()
        return ids, self._rows()

    def _rows(self):
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            return {row[0]: row[1:] for row in conn.execute('SELECT id, target, after, message FROM audit')}

    def _assert_scrubbed(self, ids, before):
        store = WorkspaceStore(self.path)
        store._connect().close()
        rows = self._rows()
        records = {record['id']: record for record in store.audit_records()}
        for name in ('worker', 'refused', 'loop'):
            for text in rows[ids[name]] + (json.dumps(records[ids[name]], ensure_ascii=False),):
                self.assertNotIn(SKIP_PW, text or '', name)
        self.assertNotIn(SKIP_PW.encode('utf-8'), self.path.read_bytes())
        worker = records[ids['worker']]
        # The number and replication.TEXT_HIDDEN, as the Replication view shows
        # an applier text whose statement carried a credential.
        from myflames.replication import TEXT_HIDDEN as omitted
        self.assertEqual(worker['target']['worker_error']['message'], 'ERROR 1064: ' + omitted)
        self.assertEqual(worker['target']['last_sql_error'], 'Worker 1 stopped: an earlier failure.')
        self.assertEqual(worker['after']['last_sql_error'], 'ERROR 1064: ' + omitted)
        self.assertEqual(worker['message'], "Skipped transaction aaaaaaaa-0000-0000-0000-000000000001:5 on channel '' "
                         "(error 1064: ERROR 1064: %s). The skipped transaction is missing on this replica now; "
                         "verify the affected tables." % omitted)
        self.assertIn('the error message is now ERROR 1064: %s; the error time is now 2026-11-30 10:05:00): '
                      % omitted, records[ids['refused']]['message'])
        self.assertEqual(records[ids['loop']]['message'], 'Error 1064: ERROR 1064: ' + omitted)
        # Rows without a credential keep their bytes.
        self.assertEqual(rows[ids['clean']], before[ids['clean']])
        marker = json.loads(sqlite3.connect(str(self.path)).execute(
            'SELECT value FROM settings WHERE key = ?', (workspace_store._AUDIT_REDACTION_SETTING,)).fetchone()[0])
        self.assertEqual(marker['version'], workspace_store._AUDIT_SCRUB_VERSION)
        self.assertTrue(marker['done'])

    def test_3_7_0_store_hides_echoes_in_skip_rows(self):
        ids, before = self._seed(version=4)
        for name in ('worker', 'refused', 'loop'):
            self.assertIn(SKIP_PW, ' '.join(text or '' for text in before[ids[name]]), name)
        self._assert_scrubbed(ids, before)

    def test_prerelease_stores_at_5_to_7_are_scrubbed_once(self):
        # 7: a 3.7.1 pre-release marked the store done before its scan
        # projected skip rows (FXSEC-R2 R1, R2).
        for version in (5, 6, 7):
            with self.subTest(version=version):
                if self.path.exists():
                    self.path.unlink()
                ids, before = self._seed(version=version)
                self._assert_scrubbed(ids, before)
                after = self._rows()
                with mock.patch.object(dbops, 'redact', wraps=dbops.redact) as redact:
                    WorkspaceStore(self.path)._connect().close()
                self.assertEqual(redact.call_count, 0)
                self.assertEqual(self._rows(), after)

    def _seed_ending_at_the_password(self, version):
        """The skip result (single-threaded and worker) and refusal rows
        3.7.0 stored for a failed statement that ends at the password: the
        stored message stops at the statement's '[redacted]', without the
        ")." and the closing sentences (the 1231 refusal too)."""
        identity = {'channel': '', 'method': 'empty_gtid_transaction', 'server_identity': {'server_uuid': 'u1'},
                    'last_sql_error_timestamp': '2026-11-30 10:00:00', 'gtid': _SKIP_GTID,
                    'position': {'relay_log_file': 'r.1', 'relay_log_pos': 4, 'exec_file': 'b.1', 'exec_pos': 4},
                    'source': {'host': 'src', 'port': 3306, 'uuid': None, 'server_id': 1}}
        after = {'present': True, 'io_running': 'Yes', 'sql_running': 'No', 'lag_s': None, 'status': 'problem'}
        rows = {}
        for name, (errno, text) in _SKIP_AT_END.items():
            refused = dict(identity, last_sql_errno=1062, last_sql_error='old text',
                           worker_error={'errno': 1062, 'message': 'old worker text',
                                         'timestamp': '2026-11-30 10:00:00', 'table': None})
            rows[name + '/refused'] = dict(
                operation='replication_skip', status='refused', target=refused,
                message="Channel '' changed since you confirmed (the error number is now %d; the error message is "
                        "now %s[redacted]' at source log binlog.000002, end_log_pos 1189; %s" % (errno, text, text))
            if name == '1231':
                continue  # 3.7.0 hid its skip results from the value's quote on (no password left).
            rows[name + '/skip'] = dict(
                operation='replication_skip', status='error',
                target=dict(identity, last_sql_errno=errno, last_sql_error=text),
                after=dict(after, last_sql_errno=errno, last_sql_error=text, passed=False),
                message="The skip script completed for transaction %s on channel '' (error %d: %s"
                        % (_SKIP_GTID, errno, text))
            rows[name + '/worker'] = dict(
                operation='replication_skip', status='ok',
                target=dict(identity, last_sql_errno=3030, last_sql_error='Worker 2 stopped: an earlier failure.',
                            worker_error={'errno': errno, 'message': _SKIP_WORKER_PREFIX + text,
                                          'timestamp': '2026-11-30 10:00:00', 'table': None}),
                after=dict(after, last_sql_errno=0, last_sql_error=None, passed=True),
                message="Skipped transaction %s on channel '' (error %d: %s%s"
                        % (_SKIP_GTID, errno, _SKIP_WORKER_PREFIX, text))
        return self._store(rows, version)

    def test_3_7_0_messages_that_end_at_the_password_are_hidden(self):
        # FXSEC-R2 R2: without the closing mark the quoted text runs to the
        # end of the message. 7: a pre-release store marked done before this.
        from myflames.replication import TEXT_HIDDEN
        for version in (4, 7):
            with self.subTest(version=version):
                if self.path.exists():
                    self.path.unlink()
                ids, before = self._seed_ending_at_the_password(version)
                self.assertEqual(len(ids), 10)
                for name, row_id in ids.items():
                    self.assertIn(SKIP_PW, ' '.join(text or '' for text in before[row_id]), name)
                records = {record['id']: record for record in WorkspaceStore(self.path).audit_records()}
                rows = self._rows()
                for name, row_id in ids.items():
                    for label, text in zip(('target', 'after', 'message', 'record'),
                                           rows[row_id] + (json.dumps(records[row_id], ensure_ascii=False),)):
                        self.assertNotIn(SKIP_PW, text or '', '%s %s' % (name, label))
                    self.assertIn(TEXT_HIDDEN, records[row_id]['message'], name)
                self.assertNotIn(SKIP_PW.encode('utf-8'), self.path.read_bytes())
                self.assertEqual(records[ids['create/skip']]['message'],
                                 "The skip script completed for transaction %s on channel '' (error 1064: "
                                 "ERROR 1064: %s" % (_SKIP_GTID, TEXT_HIDDEN))
                self.assertEqual(records[ids['1231/refused']]['message'],
                                 "Channel '' changed since you confirmed (the error number is now 1231; the error "
                                 "message is now ERROR 1231: %s" % TEXT_HIDDEN)



CAPTURE_PW = 'CapturePw-1'
CAPTURE_QUERY = "SELECT id FROM app.users WHERE pw = PASSWORD('%s')" % CAPTURE_PW
L2_PW = 'L2Backlog-8'
L2_SQL = "ALTER USER app IDENTIFIED BY '%s'" % L2_PW
PLAN_RAW = (Path(__file__).resolve().parent / 'mysql-explain-json-sample.json').read_text(encoding='utf-8')


class TestInvestigationScrubFollowUp(unittest.TestCase):
    """FXSEC-AB L2 and L3: the capture statement of an investigation's plan,
    the scan order behind an audit backlog, a failed or unreadable row, and
    reads of rows the pass has not certified yet."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(os.environ, {'HOME': self.temp.name, 'USERPROFILE': self.temp.name,
                                           'MYFLAMES_SECRET_BACKEND': 'vault'})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('MYFLAMES_VAULT_PASSPHRASE', None)
        self.path = Path(self.temp.name) / '.myflames' / 'workspace.sqlite3'
        self.store = WorkspaceStore(self.path)
        self.store._connect().close()

    def _bundle(self, name, sql=L2_SQL, extra=(), capture_query=None):
        item = {'id': 'e1', 'kind': 'sessions', 'captured_at': '2026-12-01T10:00:00Z', 'title': 'Sessions',
                'text': sql, 'note': sql, 'data': {'sessions': [{'id': 1, 'info': sql}]}}
        plans = []
        if capture_query is not None:
            plans.append({'id': 'p1', 'name': 'Plan', 'raw': PLAN_RAW, 'notes': '',
                          'capture': {'schema_version': 'capture-1.0', 'mode': 'explain', 'raw': '',
                                      'query': capture_query, 'engine': 'mysql', 'server_version': '8.4.11',
                                      'captured_at': '', 'conditions': ''}})
        return {'schema_version': 'investigation-1.0', 'name': name, 'notes': '', 'tags': [], 'baseline_id': '',
                'plans': plans, 'evidence': [item] + list(extra)}

    def _sql(self, statement, args=(), commit=False):
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            rows = conn.execute(statement, args).fetchall()
            if commit:
                conn.commit()
            return rows

    def _insert(self, key, payload):
        """A row as 3.7.0 (or a damaged copy) left it, with no scrub marker,
        so the next open scans every source as for a 3.7.0 store."""
        self._sql("INSERT INTO records VALUES (?, 'investigation', '2026-12-01T00:00:00.000000+00:00', ?)",
                  (key, payload if isinstance(payload, str) else json.dumps(payload)), commit=True)
        self._forget_marker()

    def _forget_marker(self):
        self._sql('DELETE FROM settings WHERE key = ?', (workspace_store._AUDIT_REDACTION_SETTING,), commit=True)
        self.store.__dict__.pop('_audit_secret_scrub_state', None)

    def _payload(self, key):
        return self._sql('SELECT payload FROM records WHERE id = ?', (key,))[0][0]

    def _session_text(self):
        return self._sql('SELECT state FROM session')[0][0] or ''

    def _raw_session(self, sql=L2_SQL):
        self.store.load_session()
        self._sql('UPDATE session SET state = ? WHERE id = 1',
                  (json.dumps({'version': 1, 'editor': {'tabs': [{'id': 't1', 'name': 'x', 'sql': sql}]}}),),
                  commit=True)
        self._forget_marker()

    def _open(self):
        WorkspaceStore(self.path)._connect().close()

    def test_l3_capture_query_is_redacted_at_save_and_by_the_scrub(self):
        saved = self.store.save('investigation', self._bundle('saved', sql='SELECT 1', capture_query=CAPTURE_QUERY))
        payload = self._payload(saved['id'])
        self.assertNotIn(CAPTURE_PW, payload)
        self.assertIn("PASSWORD('[redacted]')", self.store.get('investigation', saved['id'])['plans'][0]['capture']['query'])
        self._insert('old', self._bundle('old', sql='SELECT 1', capture_query=CAPTURE_QUERY))
        self.assertIn(CAPTURE_PW, self._payload('old'))
        self._open()
        self.assertNotIn(CAPTURE_PW, self._payload('old'))
        self.assertNotIn(CAPTURE_PW.encode('utf-8'), self.path.read_bytes())
        # The record is still a valid bundle.
        workspace_store.validate_bundle(json.loads(self._payload('old')))

    def test_l2a_small_sources_are_scrubbed_on_the_first_open_behind_an_audit_backlog(self):
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            for n in range(400):
                _insert_raw_audit(conn, operation='editor_run',
                                  statements=['UPDATE t SET a = %d WHERE id = 1' % n])
            conn.commit()
        self._raw_session()
        self._insert('inv', self._bundle('inv'))
        # Each audit row costs 10 ms of the 0.5 s budget: the first open scans
        # about 50 of them.
        clock = [0.0]
        real = workspace_store._scrub_audit_row

        def slow(*args, **kwargs):
            clock[0] += 0.01
            return real(*args, **kwargs)
        with mock.patch('time.monotonic', side_effect=lambda: clock[0]), \
                mock.patch.object(workspace_store, '_scrub_audit_row', side_effect=slow):
            self._open()
        self.assertNotIn(L2_PW, self._payload('inv'))
        self.assertNotIn(L2_PW, self._session_text())
        self.assertFalse(json.loads(self._sql('SELECT value FROM settings WHERE key = ?', (
            workspace_store._AUDIT_REDACTION_SETTING,))[0][0])['done'], 'the audit backlog is still pending')

    def test_l2b_a_failed_row_is_retried_on_a_later_open(self):
        self._insert('a', self._bundle('a'))
        self._insert('b', self._bundle('b'))
        real, calls = workspace_store._scrub_investigation_row, []

        def boom(payload):
            calls.append(1)
            if len(calls) == 1:
                raise MemoryError('row too large')
            return real(payload)
        with mock.patch.object(workspace_store, '_scrub_investigation_row', side_effect=boom):
            self._open()
        self._open()
        for key in ('a', 'b'):
            self.assertNotIn(L2_PW, self._payload(key), key)
        self.assertNotIn(L2_PW.encode('utf-8'), self.path.read_bytes())

    def test_l2b_an_unreadable_evidence_item_is_blanked_and_its_neighbours_scrubbed(self):
        deep = current = {}
        for _ in range(260):
            current['k'] = {}
            current = current['k']
        current['info'] = L2_SQL
        self._insert('deep', self._bundle('deep', extra=[
            {'id': 'e2', 'kind': 'locks', 'captured_at': '2026-12-01T10:00:00Z', 'title': 'Locks',
             'text': 'locks ' + L2_SQL, 'data': deep}]))
        self._insert('bad', '{"evidence": [')
        self._insert('later', self._bundle('later'))
        self._open()
        for key in ('deep', 'later'):
            self.assertNotIn(L2_PW, self._payload(key), key)
        evidence = json.loads(self._payload('deep'))['evidence']
        self.assertIn('[redacted]', evidence[0]['text'])
        self.assertEqual(evidence[1]['data'], None)
        self.assertEqual(evidence[1]['text'], workspace_store.EVIDENCE_UNREADABLE_NOTE)
        self.assertEqual((evidence[1]['id'], evidence[1]['kind']), ('e2', 'locks'))
        self.assertTrue(self._sql('SELECT value FROM settings WHERE key = ?', (
            workspace_store._AUDIT_REDACTION_SETTING,)))

    def test_l2c_reads_project_rows_the_pass_has_not_certified(self):
        from myflames import ui
        self._raw_session()
        self._insert('inv', self._bundle('inv', capture_query=CAPTURE_QUERY))
        with mock.patch.object(WorkspaceStore, '_scrub_audit_secrets', lambda self, conn: None):
            store = WorkspaceStore(self.path)
            got = store.get('investigation', 'inv')
            ws = type('WS', (), {})()
            ws.store = store
            via_api = ui.api_response('/api/investigations/get', {'id': 'inv'}, ws)
            session = store.load_session()
            listed = store.list_investigations()
        self.assertEqual([item['id'] for item in listed['items']], ['inv'])
        for label, value in (('get', got), ('api', via_api), ('load_session', session), ('list', listed)):
            text = json.dumps(value, ensure_ascii=False)
            self.assertNotIn(L2_PW, text, label)
            self.assertNotIn(CAPTURE_PW, text, label)
        self.assertIn('[redacted]', got['evidence'][0]['text'])
        self.assertIn(L2_PW, self._payload('inv'), 'a read never rewrites the row')
        # Once certified, a read returns the stored record without redacting.
        self._open()
        store = WorkspaceStore(self.path)
        store._connect().close()
        with mock.patch.object(dbops, 'redact', wraps=dbops.redact) as redact:
            certified = store.get('investigation', 'inv')
            store.load_session()
        self.assertEqual(redact.call_count, 0)
        self.assertEqual(certified['evidence'], json.loads(self._payload('inv'))['evidence'])

    def test_r4_audit_reads_project_rows_behind_an_unfinished_pass(self):
        # FXSEC-R2 R4: the audit source is scanned after the investigations.
        # A 3.7.0 row the first open cannot reach reads as the pass would
        # store it, in the Audit log and in an object's change history.
        rds_pw = 'RdsPw-audit'
        rds_call = "CALL mysql.rds_set_external_source('h', 3306, 'repl', '%s', 'f', 4, 1)" % rds_pw
        index = {'schema': 's', 'table': 't', 'index': 'i'}
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            listed = _insert_raw_audit(conn, operation='editor_run', statements=[rds_call])
            changed = _insert_raw_audit(conn, operation='editor_run', target={'alter_table': index},
                                        statements=['ALTER TABLE s.t ADD INDEX i (a)', rds_call])
            conn.commit()
        self._insert('a', self._bundle('a'))
        self._insert('b', self._bundle('b'))
        # Each investigation costs a whole 0.5 s budget: every open stops
        # in that source, before the audit table.
        clock = [0.0]
        real = workspace_store._scrub_investigation_row

        def slow(payload):
            clock[0] += 1.0
            return real(payload)
        with mock.patch('time.monotonic', side_effect=lambda: clock[0]), \
                mock.patch.object(workspace_store, '_scrub_investigation_row', side_effect=slow):
            store = WorkspaceStore(self.path)
            records = store.audit_records()
            history = store.audit_object_records('db.local:3306', 'index', index)
        self.assertEqual(sorted(record['id'] for record in records), sorted([listed, changed]))
        self.assertEqual([record['id'] for record in history], [changed])
        for label, value in (('audit_records', records), ('audit_object_records', history)):
            self.assertNotIn(rds_pw, json.dumps(value, ensure_ascii=False), label)
        self.assertIn('[redacted]', ' '.join(records[0]['statements']))
        # The pass has not reached the audit rows: the read projected them.
        stored = self._sql('SELECT statements FROM audit')
        self.assertTrue(all(rds_pw in row[0] for row in stored))
        self.assertFalse(json.loads(self._sql('SELECT value FROM settings WHERE key = ?', (
            workspace_store._AUDIT_REDACTION_SETTING,))[0][0])['done'])

if __name__ == '__main__':
    unittest.main()
