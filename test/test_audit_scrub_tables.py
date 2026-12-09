"""Legacy history and snapshots share the audit scrub's durable lifecycle."""
from contextlib import closing
import itertools
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
from unittest import mock
import zlib

from myflames import dbops, param_compare, workspace_store
from myflames.workspace_store import WorkspaceStore
from test_audit_secret_scrub import _insert_raw_audit, _intercept_execute


MARKER = 'history-snapshot-secret-G4P'
STAMP = '2026-11-28T12:00:00+00:00'
SECRET_NAME = 'vsql_rest.jwt_secret'


def _snapshot(name=SECRET_NAME, value=MARKER):
    return {
        'schema_version': param_compare.SNAPSHOT_SCHEMA,
        'server': {'host': 'db.local', 'port': 3306, 'engine': 'mysql'},
        'captured_at': STAMP, 'label': 'Legacy parameters', 'complete': True,
        'notes': [],
        'items': [{'name': name, 'value': value, 'default': value,
                   'type': 'string', 'values': [value]}],
    }


class TestAuditScrubTables(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='audit-scrub-tables-')
        self.addCleanup(self.directory.cleanup)
        env = mock.patch.dict(os.environ, {
            'HOME': self.directory.name, 'USERPROFILE': self.directory.name,
            'MYFLAMES_SECRET_BACKEND': 'vault',
        })
        env.start()
        self.addCleanup(env.stop)
        self.path = Path(self.directory.name) / 'workspace.sqlite3'
        self.store = WorkspaceStore(self.path)
        self.store._connect().close()

    def insert_history(self, conn, sql=None, payload=None, kind=None):
        key = uuid.uuid4().hex
        entry = {
            'at': STAMP, 'connection': {'profile_id': 'legacy', 'host': 'db.local', 'port': 3306},
            'sql': sql if sql is not None else "SET GLOBAL wsrep_sst_auth = '%s'; SELECT 1;" % MARKER,
            'statements': 2, 'statements_run': 2, 'status': 'done', 'duration_ms': 31.5,
        }
        if payload is None:
            payload = json.dumps(entry, ensure_ascii=False)
        conn.execute('INSERT INTO records (id, kind, updated, payload) VALUES (?, ?, ?, ?)',
                     (key, kind or workspace_store.HISTORY_KIND, STAMP, payload))
        return key, entry, payload

    def insert_snapshot(self, conn, snapshot=None, payload=None):
        key = uuid.uuid4().hex
        snapshot = _snapshot() if snapshot is None else snapshot
        source = param_compare.source_key(snapshot)
        number = conn.execute('SELECT COALESCE(MAX(number), 0) + 1 FROM parameter_snapshots '
                              'WHERE source_key = ?', (source,)).fetchone()[0]
        summary = {'server': snapshot['server'], 'captured_at': snapshot['captured_at'],
                   'complete': snapshot['complete'], 'count': len(snapshot['items'])}
        if payload is None:
            # Stored DEFLATE blocks make the old secret visible in file bytes,
            # so the physical-cleanup assertion cannot pass by compression alone.
            payload = zlib.compress(json.dumps(snapshot, ensure_ascii=False).encode('utf-8'), level=0)
        conn.execute('INSERT INTO parameter_snapshots '
                     '(id, saved_at, source_key, number, label, summary, payload) VALUES (?, ?, ?, ?, ?, ?, ?)',
                     (key, STAMP, source, number, snapshot['label'], json.dumps(summary), payload))
        return key, snapshot, payload

    def marker(self):
        with closing(sqlite3.connect(str(self.path))) as conn:
            value = conn.execute('SELECT value FROM settings WHERE key = ?',
                                 (workspace_store._AUDIT_REDACTION_SETTING,)).fetchone()[0]
        return json.loads(value)

    def assert_clean_files(self):
        with closing(sqlite3.connect(str(self.path))) as conn:
            checkpoint = conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
            self.assertEqual(checkpoint[0], 0)
        for path in (self.path, Path(str(self.path) + '-wal')):
            if path.exists():
                contents = path.read_bytes()
                self.assertNotIn(MARKER.encode('utf-8'), contents, str(path))
                self.assertNotIn(MARKER.encode('utf-8').hex().encode('ascii'), contents.lower(), str(path))

    def assert_rows_clean(self, history_id, snapshot_id):
        with closing(sqlite3.connect(str(self.path))) as conn:
            history_payload = conn.execute('SELECT payload FROM records WHERE id = ?',
                                           (history_id,)).fetchone()[0]
            snapshot_payload = conn.execute('SELECT payload FROM parameter_snapshots WHERE id = ?',
                                            (snapshot_id,)).fetchone()[0]
        history = json.loads(history_payload)
        snapshot = json.loads(zlib.decompress(snapshot_payload).decode('utf-8'))
        self.assertNotIn(MARKER, history_payload)
        self.assertNotIn(MARKER, json.dumps(snapshot))
        self.assertIn(dbops.REDACTED, history['sql'])
        self.assertEqual(snapshot['items'][0]['value'], dbops.REDACTED)
        self.assertEqual(snapshot['items'][0]['default'], dbops.REDACTED)
        self.assertIsNone(snapshot['items'][0]['values'])
        self.assertTrue(snapshot['items'][0]['redacted'])
        return history, snapshot

    def test_reopen_scrubs_history_and_snapshots_in_database_and_wal(self):
        for wal in (False, True):
            with self.subTest(wal=wal):
                self.path = Path(self.directory.name) / ('wal-%s' % wal) / 'workspace.sqlite3'
                self.store = WorkspaceStore(self.path)
                self.store._connect().close()
                with closing(sqlite3.connect(str(self.path))) as holder:
                    if wal:
                        holder.execute('PRAGMA journal_mode = WAL')
                        holder.execute('PRAGMA wal_autocheckpoint = 0')
                    history_id, entry, _ = self.insert_history(holder)
                    snapshot_id, original, _ = self.insert_snapshot(holder)
                    holder.commit()
                    history_metadata = holder.execute('SELECT id, kind, updated FROM records WHERE id = ?',
                                                      (history_id,)).fetchone()
                    snapshot_metadata = holder.execute(
                        'SELECT id, saved_at, source_key, number, label, summary FROM parameter_snapshots WHERE id = ?',
                        (snapshot_id,)).fetchone()
                    before = self.path.read_bytes()
                    wal_path = Path(str(self.path) + '-wal')
                    if wal_path.exists():
                        before += wal_path.read_bytes()
                    self.assertIn(MARKER.encode('utf-8'), before)

                    self.store._connect().close()
                    history, snapshot = self.assert_rows_clean(history_id, snapshot_id)
                    self.assertEqual(history, dict(entry, sql=dbops.redact(entry['sql'])))
                    self.assertEqual(snapshot, param_compare.validate_snapshot(original))
                    self.assertEqual(holder.execute('SELECT id, kind, updated FROM records WHERE id = ?',
                                                    (history_id,)).fetchone(), history_metadata)
                    self.assertEqual(holder.execute(
                        'SELECT id, saved_at, source_key, number, label, summary FROM parameter_snapshots WHERE id = ?',
                        (snapshot_id,)).fetchone(), snapshot_metadata)
                    self.assertTrue(self.marker()['done'])
                    self.assert_clean_files()

                public_history = self.store.history_list(profile_id='legacy')
                self.assertEqual(public_history, [dict(history, id=history_id)])
                self.assertEqual(self.store.parameter_snapshot_get(snapshot_id)['snapshot'], snapshot)
                self.assertNotIn(MARKER, json.dumps(public_history))

    def test_clean_payload_bytes_and_unrelated_record_kinds_are_unchanged(self):
        normal_snapshot = param_compare.validate_snapshot(_snapshot('max_connections', '500'))
        snapshot_payload = zlib.compress(json.dumps(normal_snapshot, indent=3).encode('utf-8'), level=0)
        history_payload = '{ "sql": "SELECT  1", "status" : "done" }'
        other_payload = json.dumps({'sql': "SET GLOBAL wsrep_sst_auth = '%s'" % MARKER})
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            history_id, _, _ = self.insert_history(conn, payload=history_payload)
            snapshot_id, _, _ = self.insert_snapshot(conn, snapshot=normal_snapshot, payload=snapshot_payload)
            other_id, _, _ = self.insert_history(conn, payload=other_payload, kind='investigation')
        changes = []

        def track_updates(conn, statement, parameters):
            if statement.lstrip().upper().startswith(('UPDATE RECORDS ', 'UPDATE PARAMETER_SNAPSHOTS ')):
                changes.append(statement)

        with _intercept_execute(track_updates):
            self.store._connect().close()
        self.assertEqual(changes, [])
        with closing(sqlite3.connect(str(self.path))) as conn:
            self.assertEqual(conn.execute('SELECT payload FROM records WHERE id = ?',
                                          (history_id,)).fetchone()[0], history_payload)
            self.assertEqual(conn.execute('SELECT payload FROM records WHERE id = ?',
                                          (other_id,)).fetchone()[0], other_payload)
            self.assertEqual(conn.execute('SELECT payload FROM parameter_snapshots WHERE id = ?',
                                          (snapshot_id,)).fetchone()[0], snapshot_payload)
        before = self.path.read_bytes()
        with closing(self.store._connect()) as conn:
            self.assertEqual(conn.total_changes, 0)
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_snapshot_payloads_are_unchanged_and_do_not_block_later_rows(self):
        payloads = (
            b'not a zlib stream',
            zlib.compress(b'{"broken":'),
            zlib.compress(b'\xff'),
            zlib.compress(b'[]'),
            zlib.compress(b'{}') + b'trailing bytes',
            zlib.compress(b' ' * (param_compare.MAX_FILE_BYTES + 1)),
            zlib.compress(('[' * 1200 + '0' + ']' * 1200).encode('ascii')),
        )
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            corrupt_ids = [self.insert_snapshot(conn, payload=payload)[0] for payload in payloads]
            history_id, _, _ = self.insert_history(conn)
            snapshot_id, _, _ = self.insert_snapshot(conn)
        self.store._connect().close()
        with closing(sqlite3.connect(str(self.path))) as conn:
            for key, payload in zip(corrupt_ids, payloads):
                self.assertEqual(conn.execute('SELECT payload FROM parameter_snapshots WHERE id = ?',
                                              (key,)).fetchone()[0], payload)
        self.assert_rows_clean(history_id, snapshot_id)
        self.assertTrue(self.marker()['done'])
        self.assert_clean_files()

    def test_invalid_history_payloads_do_not_block_later_history_or_snapshots(self):
        payloads = ('{"broken":', '[]', '{"sql": 7}', '[' * 1200 + '0' + ']' * 1200)
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            corrupt_ids = [self.insert_history(conn, payload=payload)[0] for payload in payloads]
            history_id, _, _ = self.insert_history(conn)
            snapshot_id, _, _ = self.insert_snapshot(conn)
        self.store._connect().close()
        with closing(sqlite3.connect(str(self.path))) as conn:
            for key, payload in zip(corrupt_ids, payloads):
                self.assertEqual(conn.execute('SELECT payload FROM records WHERE id = ?',
                                              (key,)).fetchone()[0], payload)
        self.assert_rows_clean(history_id, snapshot_id)
        self.assertTrue(self.marker()['done'])
        self.assert_clean_files()

    def test_one_batch_budget_covers_all_tables_and_cleanup_waits_for_the_tail(self):
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            for _ in range(2):
                _insert_raw_audit(conn, statements=["SET GLOBAL %s = '%s'" % (SECRET_NAME, MARKER)],
                                  target={'name': SECRET_NAME, 'value': MARKER})
            history_ids = [self.insert_history(conn)[0] for _ in range(3)]
            snapshot_ids = [self.insert_snapshot(conn)[0] for _ in range(3)]
        updates, vacuums = [], []

        def track_pass(conn, statement, parameters):
            sql = statement.strip().upper()
            if sql.startswith('UPDATE AUDIT '):
                updates.append('audit')
            elif sql.startswith('UPDATE RECORDS '):
                updates.append('history')
            elif sql.startswith('UPDATE PARAMETER_SNAPSHOTS '):
                updates.append('snapshots')
            elif sql == 'VACUUM':
                # Cleanup is allowed only after every table's live rows are safe.
                for row in conn.execute('SELECT payload FROM records WHERE kind = ?',
                                        (workspace_store.HISTORY_KIND,)).fetchall():
                    self.assertNotIn(MARKER, row[0])
                for row in conn.execute('SELECT payload FROM parameter_snapshots').fetchall():
                    self.assertNotIn(MARKER.encode('utf-8'), zlib.decompress(row[0]))
                vacuums.append(statement)

        # The scrub imports time locally. One clock tick per row makes its
        # per-row deadline expire exactly at the three-row batch boundary.
        with mock.patch.object(workspace_store, '_AUDIT_SCRUB_BATCH', 3), \
                mock.patch.object(workspace_store, '_AUDIT_SCRUB_BUDGET_SECONDS', 3.0), \
                mock.patch('time.monotonic', side_effect=itertools.count()), \
                _intercept_execute(track_pass):
            # Sources are scanned small first (history before audit), the
            # parameter snapshots last.
            for count, expected in ((3, (0, 3, 0)), (6, (2, 3, 1))):
                self.store._connect().close()
                self.assertEqual(len(updates), count)
                self.assertEqual(tuple(updates.count(table) for table in ('audit', 'history', 'snapshots')), expected)
                marker = self.marker()
                self.assertEqual(marker['phase'], 'scan')
                self.assertFalse(marker['done'])
                self.assertTrue(marker['needs_vacuum'])
                self.assertEqual(marker['scrubbed_rowid'], 0)
                self.assertEqual(marker['history_scrubbed_rowid'], 0)
                self.assertEqual(marker['snapshots_scrubbed_rowid'], 0)
                self.assertEqual(vacuums, [])
            self.store._connect().close()
            self.assertEqual(len(updates), 8)
            self.assertEqual(len(vacuums), 1)
            marker = self.marker()
            self.assertEqual(marker['phase'], 'done')
            self.assertTrue(marker['done'])
            self.assertEqual(marker['scrubbed_rowid'], 2)
            self.assertEqual(marker['history_scrubbed_rowid'], 3)
            self.assertEqual(marker['snapshots_scrubbed_rowid'], 3)
            self.store._connect().close()
            self.assertEqual(len(updates), 8)
            self.assertEqual(len(vacuums), 1)
        for history_id, snapshot_id in zip(history_ids, snapshot_ids):
            self.assert_rows_clean(history_id, snapshot_id)
        self.assert_clean_files()

    def test_vacuum_failure_keeps_all_table_progress_pending_until_retry(self):
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            history_id, _, _ = self.insert_history(conn)
            snapshot_id, _, _ = self.insert_snapshot(conn)

        def fail_cleanup(conn, statement, parameters):
            if statement.strip().upper() == 'VACUUM':
                raise sqlite3.OperationalError('cleanup is busy')

        with _intercept_execute(fail_cleanup):
            with closing(self.store._connect()) as conn:
                self.assertFalse(conn.in_transaction)
        pending = self.marker()
        self.assertEqual(pending['phase'], 'vacuum')
        self.assertFalse(pending['done'])
        self.assertGreater(pending['history_last_rowid'], 0)
        self.assertGreater(pending['snapshots_last_rowid'], 0)
        self.assertFalse(hasattr(self.store, '_audit_secret_scrubbed'))
        self.assert_rows_clean(history_id, snapshot_id)
        self.store._connect().close()
        finished = self.marker()
        self.assertEqual(finished['phase'], 'done')
        self.assertTrue(finished['done'])
        self.assertEqual(finished['history_scrubbed_rowid'], pending['history_last_rowid'])
        self.assertEqual(finished['snapshots_scrubbed_rowid'], pending['snapshots_last_rowid'])
        self.assert_clean_files()

    def test_same_store_scrubs_new_history_and_snapshots_after_completion(self):
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            first_history, _, _ = self.insert_history(conn)
            first_snapshot, _, _ = self.insert_snapshot(conn)
        self.store._connect().close()
        before = self.marker()
        self.assertTrue(before['done'])
        self.assert_rows_clean(first_history, first_snapshot)
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            next_history, _, _ = self.insert_history(conn)
            next_snapshot, _, _ = self.insert_snapshot(conn)
        self.assertIn(MARKER.encode('utf-8'), self.path.read_bytes())
        self.store._connect().close()
        self.assert_rows_clean(next_history, next_snapshot)
        after = self.marker()
        self.assertGreater(after['history_scrubbed_rowid'], before['history_scrubbed_rowid'])
        self.assertGreater(after['snapshots_scrubbed_rowid'], before['snapshots_scrubbed_rowid'])
        self.assertTrue(after['done'])
        self.assert_clean_files()

    def test_audit_only_completion_marker_still_scrubs_other_tables(self):
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            history_id, _, _ = self.insert_history(conn)
            snapshot_id, _, _ = self.insert_snapshot(conn)
            legacy = {'inventory': workspace_store._secret_inventory_hash(), 'phase': 'done',
                      'done': True, 'scrubbed_rowid': 0}
            conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                         (workspace_store._AUDIT_REDACTION_SETTING, json.dumps(legacy)))
        self.store._connect().close()
        self.assert_rows_clean(history_id, snapshot_id)
        marker = self.marker()
        self.assertTrue(marker['done'])
        self.assertEqual(marker['phase'], 'done')
        self.assertGreater(marker['history_scrubbed_rowid'], 0)
        self.assertGreater(marker['snapshots_scrubbed_rowid'], 0)
        self.assert_clean_files()

    def test_invalid_table_progress_cannot_skip_unscrubbed_payloads(self):
        for prefix in ('history_', 'snapshots_'):
            for field, phase in (('scrubbed_rowid', 'done'), ('last_rowid', 'scan'),
                                 ('last_rowid', 'vacuum')):
                for invalid in (2 ** 70, -1, True, '2', 1.5, None):
                    with self.subTest(prefix=prefix, field=field, phase=phase, invalid=invalid):
                        marker = self.marker()
                        marker.update(phase=phase, done=phase == 'done', needs_vacuum=True)
                        for table_prefix in ('', 'history_', 'snapshots_'):
                            marker[table_prefix + 'last_rowid'] = marker[table_prefix + 'scrubbed_rowid']
                        marker[prefix + field] = invalid
                        with closing(sqlite3.connect(str(self.path))) as conn, conn:
                            history_id, _, _ = self.insert_history(conn)
                            snapshot_id, _, _ = self.insert_snapshot(conn)
                            conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                                         (workspace_store._AUDIT_REDACTION_SETTING, json.dumps(marker)))
                        self.store._connect().close()
                        self.assert_rows_clean(history_id, snapshot_id)
                        finished = self.marker()
                        self.assertTrue(finished['done'])
                        for table_prefix in ('history_', 'snapshots_'):
                            watermark = finished[table_prefix + 'scrubbed_rowid']
                            self.assertIs(type(watermark), int)
                            self.assertGreater(watermark, 0)
                            self.assertLessEqual(watermark, 2 ** 63 - 1)
                        self.assert_clean_files()

    def test_inventory_change_revisits_history_and_snapshot_watermarks(self):
        future_name = 'vsql_future.api_secret'
        sql = "SET GLOBAL %s = '%s'" % (future_name, MARKER)
        with closing(sqlite3.connect(str(self.path))) as conn, conn:
            history_id, _, _ = self.insert_history(conn, sql=sql)
            snapshot_id, _, _ = self.insert_snapshot(conn, snapshot=_snapshot(future_name))
        self.store._connect().close()
        before = self.marker()
        self.assertTrue(before['done'])
        with closing(sqlite3.connect(str(self.path))) as conn:
            self.assertIn(MARKER, conn.execute('SELECT payload FROM records WHERE id = ?',
                                              (history_id,)).fetchone()[0])
            payload = conn.execute('SELECT payload FROM parameter_snapshots WHERE id = ?',
                                   (snapshot_id,)).fetchone()[0]
            self.assertIn(MARKER.encode('utf-8'), zlib.decompress(payload))

        expanded = dbops._SECRET_VARIABLES | frozenset((future_name,))
        with mock.patch.object(dbops, '_SECRET_VARIABLES', expanded):
            self.store._connect().close()
            history, snapshot = self.assert_rows_clean(history_id, snapshot_id)
            self.assertEqual(history['sql'], dbops.redact(sql))
            self.assertEqual(snapshot['items'][0]['name'], future_name)
            after = self.marker()
            self.assertTrue(after['done'])
            self.assertNotEqual(after['inventory'], before['inventory'])
        self.assert_clean_files()


if __name__ == '__main__':
    unittest.main()
