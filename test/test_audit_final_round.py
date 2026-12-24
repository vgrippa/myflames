"""Regression cases for legacy preview secrets and resumable at-rest cleanup."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
from unittest import mock
import zlib

from myflames import dbops, param_compare, variables, workspace_store
from myflames.workspace_store import WorkspaceStore
from test_audit_secret_scrub import _insert_raw_audit, _intercept_execute


SECRET_NAME = 'vsql_rest.jwt_secret'
SECRET = 'final-round-private-value-7H2'
STAMP = '2026-11-28T12:00:00.000000+00:00'
UNREADABLE = '[redacted: unreadable audit details]'
DETAILS = ('statements', 'target', 'verified', 'policy', 'message', 'after')


def _legacy_json(value):
    # This is the actual truncation writer, with the old release's lack of
    # inventory redaction simulated only while constructing the legacy row.
    with mock.patch.object(dbops, 'redact', side_effect=lambda text, password=None, **kwargs: text):
        return dbops._json(value, None)


def _snapshot():
    return {
        'schema_version': param_compare.SNAPSHOT_SCHEMA,
        'server': {'host': 'db.local', 'port': 3306, 'engine': 'mysql'},
        'captured_at': STAMP, 'label': 'Legacy parameters', 'complete': True,
        'notes': [],
        'items': [{'name': SECRET_NAME, 'value': SECRET, 'default': SECRET,
                   'type': 'string', 'values': [SECRET]}],
    }


class TestAuditFinalRound(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='audit-final-round-')
        self.addCleanup(self.directory.cleanup)
        env = mock.patch.dict(os.environ, {
            'HOME': self.directory.name, 'USERPROFILE': self.directory.name,
            'MYFLAMES_SECRET_BACKEND': 'vault',
        })
        env.start()
        self.addCleanup(env.stop)
        self.new_store('main')

    def new_store(self, label):
        self.path = Path(self.directory.name) / label / 'workspace.sqlite3'
        self.store = WorkspaceStore(self.path)
        self.store._connect().close()

    def marker(self):
        with closing(sqlite3.connect(str(self.path))) as conn:
            raw = conn.execute('SELECT value FROM settings WHERE key = ?',
                               (workspace_store._AUDIT_REDACTION_SETTING,)).fetchone()[0]
        return json.loads(raw)

    def finish_scrub(self):
        # Deterministic completion does not depend on machine load; the
        # deadline-specific tests below separately advance the real clock API.
        with mock.patch('time.monotonic', return_value=0.0):
            self.store._connect().close()
        self.assertTrue(self.marker()['done'])

    def insert_history(self, conn):
        key = uuid.uuid4().hex
        payload = json.dumps({'sql': "SET GLOBAL %s = '%s'" % (SECRET_NAME, SECRET),
                              'at': STAMP, 'status': 'done'})
        conn.execute('INSERT INTO records (id, kind, updated, payload) VALUES (?, ?, ?, ?)',
                     (key, workspace_store.HISTORY_KIND, STAMP, payload))
        return key

    def insert_snapshot(self, conn):
        key, snapshot = uuid.uuid4().hex, _snapshot()
        source = param_compare.source_key(snapshot)
        number = conn.execute('SELECT COALESCE(MAX(number), 0) + 1 FROM parameter_snapshots '
                              'WHERE source_key = ?', (source,)).fetchone()[0]
        summary = {'server': snapshot['server'], 'captured_at': STAMP,
                   'complete': True, 'count': len(snapshot['items'])}
        # Uncompressed DEFLATE blocks make raw-file assertions meaningful.
        payload = zlib.compress(json.dumps(snapshot).encode('utf-8'), level=0)
        conn.execute('INSERT INTO parameter_snapshots '
                     '(id, saved_at, source_key, number, label, summary, payload) '
                     'VALUES (?, ?, ?, ?, ?, ?, ?)',
                     (key, STAMP, source, number, snapshot['label'], json.dumps(summary), payload))
        return key

    def insert_audit(self, conn, **fields):
        defaults = {
            'statements': ["SET GLOBAL %s = '%s'" % (SECRET_NAME, SECRET)],
            'target': {'name': SECRET_NAME, 'requested': SECRET},
            'verified': {'global_value': SECRET},
            'after': {'global': SECRET},
            'message': 'Server kept ' + SECRET,
            'attempted_at': STAMP,
        }
        defaults.update(fields)
        return _insert_raw_audit(conn, **defaults)

    def raw_details(self, key):
        with closing(sqlite3.connect(str(self.path))) as conn:
            row = conn.execute('SELECT %s FROM audit WHERE id = ?' % ', '.join(DETAILS),
                               (key,)).fetchone()
        return dict(zip(DETAILS, row))

    def assert_public_audit_clean(self, keys):
        records = self.store.audit_records()
        self.assertEqual({row['id'] for row in records}, set(keys))
        self.assertNotIn(SECRET, json.dumps(records))
        for fmt in ('json', 'csv'):
            with self.subTest(format=fmt):
                self.assertNotIn(SECRET, dbops.audit_export(self.store, fmt=fmt)['content'])
        return {row['id']: row for row in records}

    def assert_files_clean(self):
        with closing(sqlite3.connect(str(self.path))) as conn:
            self.assertEqual(conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0], 0)
        for path in (self.path, Path(str(self.path) + '-wal')):
            if path.exists():
                self.assertNotIn(SECRET.encode('utf-8'), path.read_bytes(), str(path))

    def test_real_legacy_wrappers_are_hidden_on_read_export_and_disk(self):
        target = _legacy_json({'name': SECRET_NAME, 'requested': SECRET,
                               'padding': 'x' * (dbops._TEXT_CAP * 2)})
        late_name = _legacy_json({'requested': SECRET, 'padding': 'x' * (dbops._TEXT_CAP * 2),
                                  'name': SECRET_NAME})
        after = _legacy_json({'global': SECRET, 'padding': 'x' * (dbops._TEXT_CAP * 2)})
        verified = _legacy_json({'global_value': SECRET, 'padding': 'x' * (dbops._TEXT_CAP * 2)})
        self.assertNotIn(SECRET_NAME, late_name)
        for payload in (target, late_name, after, verified):
            self.assertIs(json.loads(payload)['truncated'], True)
            self.assertIn(SECRET, json.loads(payload)['preview'])
        expected = {}
        with closing(sqlite3.connect(str(self.path))) as holder:
            holder.execute('PRAGMA journal_mode = WAL')
            holder.execute('PRAGMA wal_autocheckpoint = 0')
            for column, payload in (('target', target), ('target', late_name),
                                    ('after', after), ('verified', verified)):
                expected[self.insert_audit(holder, **{column: payload})] = column
            holder.commit()
            holder.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            self.assertIn(SECRET.encode('utf-8'), self.path.read_bytes())

            # Prove the view/export boundary independently of disk cleanup.
            with mock.patch.object(WorkspaceStore, '_scrub_audit_secrets'):
                records = self.assert_public_audit_clean(expected)
            for key, column in expected.items():
                self.assertEqual(records[key][column], UNREADABLE)
                self.assertIn(SECRET, self.raw_details(key)[column])

            self.finish_scrub()
            self.assert_public_audit_clean(expected)
            for key, column in expected.items():
                fields = self.raw_details(key)
                self.assertEqual(json.loads(fields[column]), UNREADABLE)
                self.assertNotIn(SECRET, json.dumps(fields))
            self.assert_files_clean()

    def test_every_detail_column_can_identify_a_secret_variable_row(self):
        late_name = _legacy_json({'requested': SECRET, 'padding': 'x' * (dbops._TEXT_CAP * 2),
                                  'name': SECRET_NAME})
        self.assertNotIn(SECRET_NAME, late_name)
        keys = []
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            for operation in variables.OPERATIONS.values():
                for column in DETAILS:
                    fields = {'operation': operation, 'target': late_name, 'statements': [],
                              'verified': None, 'policy': None, 'message': None, 'after': None}
                    if column == 'target':
                        fields[column] = _legacy_json({'name': SECRET_NAME, 'requested': SECRET,
                                                       'padding': 'x' * (dbops._TEXT_CAP * 2)})
                    elif column == 'statements':
                        fields[column] = ['SET GLOBAL %s = \'[redacted]\'' % SECRET_NAME]
                    elif column == 'message':
                        fields[column] = 'Setting ' + SECRET_NAME
                    else:
                        fields[column] = {'name': SECRET_NAME}
                    keys.append(self.insert_audit(conn, **fields))
        with mock.patch.object(WorkspaceStore, '_scrub_audit_secrets'):
            records = self.assert_public_audit_clean(keys)
        for row in records.values():
            self.assertEqual(row['target'], UNREADABLE)
        self.finish_scrub()
        for key in keys:
            self.assertEqual(json.loads(self.raw_details(key)['target']), UNREADABLE)
        self.assert_files_clean()

    def test_public_wrappers_remain_readable_for_other_operations_and_variables(self):
        cases = (('editor_run', SECRET_NAME), ('set_global', 'max_connections'))
        expected = {}
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            for operation, name in cases:
                payload = _legacy_json({'name': name, 'requested': 'public value',
                                        'padding': 'x' * (dbops._TEXT_CAP * 2)})
                key = self.insert_audit(conn, operation=operation, target=payload, statements=['SELECT 1'],
                                        verified=None, after=None, message='Public message')
                expected[key] = json.loads(payload)
        self.finish_scrub()
        records = self.assert_public_audit_clean(expected)
        for key, value in expected.items():
            self.assertEqual(records[key]['target'], value)
            self.assertEqual(json.loads(self.raw_details(key)['target']), value)

    def test_decoded_inventory_name_still_hides_late_name_preview_and_after(self):
        target = _legacy_json({'requested': SECRET, 'padding': 'x' * (dbops._TEXT_CAP * 2),
                               'name': SECRET_NAME})
        statements = json.dumps(["SET GLOBAL %s = '[redacted]'" % SECRET_NAME]).replace('.', '\\u002e')
        self.assertNotIn(SECRET_NAME, target)
        self.assertNotIn(SECRET_NAME, statements)
        self.assertIn(SECRET_NAME, json.loads(statements)[0])
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            key = self.insert_audit(conn, target=target, statements=statements)
        with mock.patch.object(WorkspaceStore, '_scrub_audit_secrets'):
            record = self.assert_public_audit_clean([key])[key]
        self.assertEqual(record['target'], UNREADABLE)
        self.assertEqual(record['after']['global'], dbops.REDACTED)
        self.finish_scrub()
        fields = self.raw_details(key)
        self.assertEqual(json.loads(fields['target']), UNREADABLE)
        self.assertEqual(json.loads(fields['after'])['global'], dbops.REDACTED)
        self.assertNotIn(SECRET, json.dumps(fields))
        self.assert_files_clean()

    def test_only_exact_true_truncation_wrappers_are_unreadable(self):
        shapes = (
            {'truncated': False, 'original_length': 12, 'preview': 'public'},
            {'truncated': 1, 'original_length': 12, 'preview': 'public'},
            {'truncated': True, 'original_length': 12, 'preview': 'public', 'extra': 'metadata'},
        )
        expected = {}
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            for shape in shapes:
                expected[self.insert_audit(conn, verified=shape)] = shape
        self.finish_scrub()
        records = self.assert_public_audit_clean(expected)
        for key, value in expected.items():
            self.assertEqual(records[key]['verified'], value)
            self.assertEqual(json.loads(self.raw_details(key)['verified']), value)

    def test_preview_redacts_strings_created_by_json_default_after_slicing(self):
        class ServerText(object):
            def __str__(self):
                return "SET GLOBAL %s = '%s%s'" % (SECRET_NAME, SECRET, 'x' * (dbops._TEXT_CAP * 2))

        # default=str runs after redact_value, so the serialized prefix needs
        # its own text redaction even when earlier string values were safe.
        stored = dbops._json({'diagnostic': ServerText()}, None)
        self.assertLessEqual(len(stored), dbops._TEXT_CAP)
        wrapper = json.loads(stored)
        self.assertIs(wrapper['truncated'], True)
        self.assertNotIn(SECRET, stored)
        self.assertIn(dbops.REDACTED, wrapper['preview'])

    def test_completed_previous_scrub_version_revisits_legacy_preview(self):
        wrapper = _legacy_json({'name': SECRET_NAME, 'requested': SECRET,
                                'padding': 'x' * (dbops._TEXT_CAP * 2)})
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            key = self.insert_audit(conn, target=wrapper)
            maximum = conn.execute('SELECT MAX(rowid) FROM audit').fetchone()[0]
            old = {'inventory': workspace_store._secret_inventory_hash(), 'version': 2,
                   'phase': 'done', 'done': True, 'scrubbed_rowid': maximum,
                   'history_scrubbed_rowid': 0, 'snapshots_scrubbed_rowid': 0}
            conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                         (workspace_store._AUDIT_REDACTION_SETTING, json.dumps(old)))
        self.finish_scrub()
        self.assertEqual(json.loads(self.raw_details(key)['target']), UNREADABLE)
        self.assert_files_clean()

    def seed_all_sources(self):
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            audit_id = self.insert_audit(conn)
            history_id = self.insert_history(conn)
            snapshot_id = self.insert_snapshot(conn)
        self.finish_scrub()
        # Include both fields even in a completed marker, so deletion must
        # reset the resume cursor as well as the completed watermark.
        state = self.marker()
        for prefix in ('', 'history_', 'snapshots_'):
            state[prefix + 'last_rowid'] = state[prefix + 'scrubbed_rowid']
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            conn.execute('UPDATE settings SET value = ? WHERE key = ?',
                         (json.dumps(state), workspace_store._AUDIT_REDACTION_SETTING))
        return audit_id, history_id, snapshot_id

    def delete_source(self, operation, history_id, snapshot_id):
        if operation == 'history_clear':
            self.store.history_clear()
        elif operation == 'history_delete':
            self.store.delete(workspace_store.HISTORY_KIND, history_id)
        elif operation == 'history_prune':
            self.store.history_add({'sql': 'SELECT 1'}, max_entries=0, max_bytes=100000)
        else:
            self.store.parameter_snapshot_delete(snapshot_id)

    def test_every_history_and_snapshot_delete_resets_reused_rowid(self):
        for operation in ('history_clear', 'history_delete', 'history_prune', 'snapshot_delete'):
            with self.subTest(operation=operation):
                self.new_store(operation)
                _, history_id, snapshot_id = self.seed_all_sources()
                before = self.marker()
                prefix = 'snapshots_' if operation == 'snapshot_delete' else 'history_'
                table = 'parameter_snapshots' if prefix == 'snapshots_' else 'records'
                self.delete_source(operation, history_id, snapshot_id)
                reset = self.marker()
                self.assertEqual(reset.get(prefix + 'scrubbed_rowid'), 0)
                self.assertEqual(reset.get(prefix + 'last_rowid'), 0)
                for other in ('', 'history_', 'snapshots_'):
                    if other != prefix:
                        self.assertEqual(reset[other + 'scrubbed_rowid'], before[other + 'scrubbed_rowid'])
                        self.assertEqual(reset[other + 'last_rowid'], before[other + 'last_rowid'])
                # A pre-upgrade writer knows nothing about the marker and
                # inserts naturally at the old maximum after deleting the tail.
                with closing(sqlite3.connect(str(self.path))) as conn, conn:
                    key = self.insert_snapshot(conn) if prefix == 'snapshots_' else self.insert_history(conn)
                    rowid = conn.execute('SELECT rowid FROM %s WHERE id = ?' % table, (key,)).fetchone()[0]
                self.assertEqual(rowid, before[prefix + 'scrubbed_rowid'])
                self.finish_scrub()
                with closing(sqlite3.connect(str(self.path))) as conn:
                    raw = conn.execute('SELECT payload FROM %s WHERE id = ?' % table, (key,)).fetchone()[0]
                if prefix == 'snapshots_':
                    raw = zlib.decompress(raw).decode('utf-8')
                self.assertNotIn(SECRET, raw)
                self.assertIn(dbops.REDACTED, raw)
                self.assert_files_clean()

    def test_delete_and_watermark_reset_roll_back_together(self):
        for operation in ('history_clear', 'history_delete', 'history_prune', 'snapshot_delete'):
            with self.subTest(operation=operation):
                self.new_store('rollback-' + operation)
                _, history_id, snapshot_id = self.seed_all_sources()
                before = self.marker()
                table = 'parameter_snapshots' if operation == 'snapshot_delete' else 'records'
                key = snapshot_id if operation == 'snapshot_delete' else history_id
                reset_attempts = []

                def fail_marker(conn, statement, parameters):
                    if statement.upper().startswith('INSERT OR REPLACE INTO SETTINGS') \
                            and parameters[0] == workspace_store._AUDIT_REDACTION_SETTING:
                        reset_attempts.append(True)
                        self.assertEqual(conn.execute('SELECT COUNT(*) FROM %s WHERE id = ?' % table,
                                                      (key,)).fetchone()[0], 0)
                        raise sqlite3.OperationalError('simulated marker write failure')

                with _intercept_execute(fail_marker):
                    with self.assertRaises(sqlite3.OperationalError):
                        self.delete_source(operation, history_id, snapshot_id)
                self.assertEqual(reset_attempts, [True])
                self.assertEqual(self.marker(), before)
                with closing(sqlite3.connect(str(self.path))) as conn:
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM %s WHERE id = ?' % table,
                                                  (key,)).fetchone()[0], 1)

    def test_deadline_commits_mid_batch_and_next_open_resumes_each_source(self):
        sources = (
            ('audit', '', '_scrub_audit_row'),
            ('records', 'history_', '_scrub_history_row'),
            ('parameter_snapshots', 'snapshots_', '_scrub_parameter_snapshot'),
        )
        for table, prefix, helper_name in sources:
            with self.subTest(source=table):
                self.new_store('deadline-' + table)
                with closing(sqlite3.connect(str(self.path))) as conn, conn:
                    for _ in range(4):
                        if table == 'audit':
                            self.insert_audit(conn)
                        elif table == 'records':
                            self.insert_history(conn)
                        else:
                            self.insert_snapshot(conn)
                    rowids = [row[0] for row in conn.execute('SELECT rowid FROM %s ORDER BY rowid' % table)]
                processed = [0]
                real_scrub = getattr(workspace_store, helper_name)

                def scrub_row(*args, **kwargs):
                    result = real_scrub(*args, **kwargs)
                    processed[0] += 1
                    return result

                # The second row pushes this open beyond its half-second
                # budget while the 200-row batch still has an unprocessed tail.
                with mock.patch.object(workspace_store, helper_name, side_effect=scrub_row) as scrub, \
                        mock.patch('time.monotonic', side_effect=lambda: 1.0 if processed[0] >= 2 else 0.0):
                    with closing(self.store._connect()) as conn:
                        self.assertFalse(conn.in_transaction)
                    self.assertEqual(scrub.call_count, 2)
                pending = self.marker()
                self.assertEqual(pending['phase'], 'scan')
                self.assertFalse(pending['done'])
                self.assertEqual(pending[prefix + 'last_rowid'], rowids[1])
                self.assertEqual(pending[prefix + 'scrubbed_rowid'], 0)
                with closing(sqlite3.connect(str(self.path))) as conn:
                    column = 'target' if table == 'audit' else 'payload'
                    rows = conn.execute('SELECT %s FROM %s ORDER BY rowid' % (column, table)).fetchall()
                values = [zlib.decompress(row[0]).decode('utf-8') if table == 'parameter_snapshots'
                          else row[0] for row in rows]
                self.assertTrue(all(SECRET not in value for value in values[:2]))
                self.assertTrue(all(SECRET in value for value in values[2:]))
                with mock.patch.object(workspace_store, helper_name, wraps=real_scrub) as resumed:
                    self.finish_scrub()
                self.assertEqual(resumed.call_count, 2)
                self.assertEqual(self.marker()[prefix + 'scrubbed_rowid'], rowids[-1])
                self.assert_files_clean()


if __name__ == '__main__':
    unittest.main()
