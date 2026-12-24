"""Legacy audit rows redact independently, without rewriting unrelated history."""
from contextlib import closing
import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from unittest import mock

from myflames import dbops, variables, workspace_store
from myflames.workspace_store import WorkspaceStore


SECRET_NAME = 'telemetry.otel_exporter_otlp_logs_headers'
MARKER = 'audit-row-secret-Q7Z'
UNREADABLE = '[redacted: unreadable audit details]'
DETAIL_COLUMNS = ('statements', 'target', 'verified', 'policy', 'message', 'after')


class TestAuditRedactionRows(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='audit-redaction-rows-')
        self.addCleanup(self.directory.cleanup)
        env = mock.patch.dict(os.environ, {
            'HOME': self.directory.name,
            'USERPROFILE': self.directory.name,
            'MYFLAMES_SECRET_BACKEND': 'vault',
        })
        env.start()
        self.addCleanup(env.stop)
        self.store = WorkspaceStore()
        # Finish the empty-store scrub first. Raw inserts below exercise the
        # next open's incremental scrub as well as read-time redaction.
        self.store._connect().close()

    def row(self, **overrides):
        statement = "SET GLOBAL %s = '%s'" % (SECRET_NAME, MARKER)
        row = dict.fromkeys(workspace_store.AUDIT_COLUMNS)
        row.update({
            'id': uuid.uuid4().hex,
            'attempted_at': '2026-11-28T12:00:00.000000+00:00',
            'finished_at': '2026-11-28T12:00:01.000000+00:00',
            'status': 'ok', 'outcome': 'changed', 'surface': 'ui',
            'operation': 'set_global', 'host': 'db.local', 'port': 3306,
            'engine': 'mysql', 'read_only': 0,
            'statements': json.dumps([statement]),
            'target': json.dumps({'name': SECRET_NAME, 'requested': MARKER}),
            'verified': json.dumps({'global_value': MARKER}),
            'policy': json.dumps({'action': 'confirm'}),
            'message': 'The server reported ' + MARKER,
            'after': json.dumps({'global': MARKER}),
        })
        row.update(overrides)
        return row

    def insert(self, row):
        with closing(sqlite3.connect(str(self.store.path))) as conn, conn:
            conn.execute(
                'INSERT INTO audit (%s) VALUES (%s)' % (
                    ', '.join(workspace_store.AUDIT_COLUMNS),
                    ', '.join('?' for _ in workspace_store.AUDIT_COLUMNS)),
                [row[column] for column in workspace_store.AUDIT_COLUMNS])
        return row['id']

    def stored_details(self, row_id):
        with closing(sqlite3.connect(str(self.store.path))) as conn:
            result = conn.execute(
                'SELECT %s FROM audit WHERE id = ?' % ', '.join(DETAIL_COLUMNS),
                (row_id,)).fetchone()
        return dict(zip(DETAIL_COLUMNS, result))

    def scrub(self, row, with_operation=True):
        args = [row[column] for column in DETAIL_COLUMNS]
        kwargs = {'operation': row['operation']} if with_operation else {}
        return workspace_store._scrub_audit_row(*args, **kwargs)

    def reopen_for_scrub(self):
        with closing(sqlite3.connect(str(self.store.path))) as conn, conn:
            conn.execute('DELETE FROM settings WHERE key = ?',
                         (workspace_store._AUDIT_REDACTION_SETTING,))
        return WorkspaceStore(self.store.path)

    def assert_public_reads_hide_marker(self, store, expected_ids):
        records = store.audit_records()
        self.assertEqual({item['id'] for item in records}, set(expected_ids))
        self.assertNotIn(MARKER, json.dumps(records))
        for fmt in ('json', 'csv'):
            with self.subTest(format=fmt):
                content = dbops.audit_export(store, fmt=fmt)['content']
                self.assertNotIn(MARKER, content)
        objects = store.audit_object_records(
            'db.local:3306', 'parameter', {'name': SECRET_NAME})
        self.assertNotIn(MARKER, json.dumps(objects))
        return records, objects

    def test_truncated_target_redacts_reads_exports_and_other_columns(self):
        expect = {'name': SECRET_NAME, 'requested': MARKER + 'x' * dbops._TEXT_CAP}
        truncated = json.dumps(expect)[:dbops._TEXT_CAP]
        with self.assertRaises(ValueError):
            json.loads(truncated)
        bad = self.row(target=truncated)
        self.insert(bad)
        # A valid target with an unreadable after-state proves object history
        # also redacts rows it actually returns, not just excluded bad targets.
        visible = self.row(after='{"global": "' + MARKER)
        self.insert(visible)

        # Check the read boundary before any store open can rewrite the row.
        self.assertIn(MARKER, self.stored_details(bad['id'])['target'])
        read_only = workspace_store._audit_record(bad)
        self.assertEqual(read_only['target'], UNREADABLE)
        self.assertNotIn(MARKER, json.dumps(read_only))

        records, objects = self.assert_public_reads_hide_marker(
            self.store, (bad['id'], visible['id']))
        by_id = {item['id']: item for item in records}
        self.assertEqual(by_id[bad['id']]['target'], UNREADABLE)
        self.assertEqual(by_id[visible['id']]['after'], UNREADABLE)
        self.assertEqual([item['id'] for item in objects], [visible['id']])
        self.assertEqual(objects[0]['after'], UNREADABLE)
        # Public reads open the store and scrub the newly inserted rows too.
        self.assertEqual(json.loads(self.stored_details(bad['id'])['target']), UNREADABLE)
        self.assertNotIn(MARKER, json.dumps(self.stored_details(bad['id'])))

        changes = self.scrub(bad)
        self.assertEqual(json.loads(changes['target']), UNREADABLE)
        self.assertIn('statements', changes)
        self.assertNotIn(MARKER, changes['statements'])
        self.assertNotIn(MARKER, json.dumps(changes))

        reopened = self.reopen_for_scrub()
        self.assert_public_reads_hide_marker(reopened, (bad['id'], visible['id']))
        for row in (bad, visible):
            self.assertNotIn(MARKER, json.dumps(self.stored_details(row['id'])))

    def test_each_unreadable_secret_column_is_removed_independently(self):
        for column in ('statements', 'target', 'verified', 'policy', 'after'):
            with self.subTest(column=column):
                broken = '{"value": "' + MARKER
                if column == 'target':
                    broken = '{"name": "%s", "requested": "%s' % (SECRET_NAME, MARKER)
                row = self.row(**{column: broken})
                self.insert(row)
                record = self.store.audit_records(record_id=row['id'])[0]
                self.assertEqual(record[column], UNREADABLE)
                self.assertNotIn(MARKER, json.dumps(record))
                changes = self.scrub(row)
                self.assertEqual(json.loads(changes[column]), UNREADABLE)
                self.assertNotIn(MARKER, json.dumps(changes))
                if column != 'statements':
                    self.assertIn('statements', changes)
                    self.assertIn(dbops.REDACTED, changes['statements'])

    def test_raw_target_inventory_is_case_insensitive_for_all_variable_operations(self):
        broken = '{"name": "%s", "requested": "%s' % (SECRET_NAME.upper(), MARKER)
        for operation in variables.OPERATIONS.values():
            with self.subTest(operation=operation):
                row = self.row(operation=operation, target=broken)
                self.insert(row)
                record = self.store.audit_records(record_id=row['id'])[0]
                self.assertEqual(record['target'], UNREADABLE)
                self.assertNotIn(MARKER, json.dumps(record))
                self.assertEqual(json.loads(self.scrub(row)['target']), UNREADABLE)

    def test_scrub_without_operation_uses_raw_target_inventory(self):
        row = self.row(target='{"name": "%s", "value": "%s' % (SECRET_NAME, MARKER))
        changes = self.scrub(row, with_operation=False)
        self.assertEqual(json.loads(changes['target']), UNREADABLE)
        self.assertIn('statements', changes)
        self.assertNotIn(MARKER, json.dumps(changes))

    def test_decoded_target_name_also_identifies_a_secret_row(self):
        # The inventory name is absent as a contiguous raw substring.
        target = json.dumps({'name': SECRET_NAME, 'requested': MARKER})
        target = target.replace('.', '\\u002e')
        self.assertNotIn(SECRET_NAME, target)
        row = self.row(target=target)
        self.insert(row)
        record = self.store.audit_records(record_id=row['id'])[0]
        self.assertEqual(record['target']['name'], SECRET_NAME)
        self.assertEqual(record['target']['requested'], dbops.REDACTED)
        self.assertNotIn(MARKER, json.dumps(record))
        self.assertNotIn(MARKER, self.scrub(row)['target'])

    def test_nonvariable_operation_uses_text_redaction_without_hiding_other_values(self):
        note = 'Public historical value'
        row = self.row(operation='editor_run',
                       target=json.dumps({'name': SECRET_NAME, 'requested': note}),
                       verified=None, after=None, message='Public historical message')
        self.insert(row)
        record = self.store.audit_records(record_id=row['id'])[0]
        self.assertEqual(record['target']['requested'], note)
        self.assertEqual(record['message'], row['message'])
        self.assertNotIn(MARKER, json.dumps(record))
        changes = self.scrub(row)
        self.assertNotIn('target', changes)
        self.assertNotIn('message', changes)
        self.assertNotIn(MARKER, changes['statements'])
        stored = self.stored_details(row['id'])
        self.assertEqual(stored['target'], row['target'])
        self.assertEqual(stored['message'], row['message'])
        self.assertNotIn(MARKER, json.dumps(stored))

    def test_malformed_nonvariable_details_are_redacted_as_text(self):
        raw = "SET GLOBAL wsrep_sst_auth = '%s'" % MARKER
        row = self.row(operation='editor_run', target=raw, statements='["SELECT 1"]',
                       verified=None, after=None, message=None)
        self.insert(row)
        record = self.store.audit_records(record_id=row['id'])[0]
        self.assertEqual(record['target'], dbops.redact(raw))
        self.assertNotEqual(record['target'], UNREADABLE)
        changes = self.scrub(row)
        self.assertEqual(workspace_store._loads(changes['target']), dbops.redact(raw))
        self.assertNotIn(MARKER, changes['target'])
        self.assertEqual(self.stored_details(row['id'])['target'], dbops.redact(raw))
        self.assertNotIn(MARKER, json.dumps(self.stored_details(row['id'])))

    def test_invalid_utf8_blob_details_are_redacted_as_text(self):
        raw = b'legacy \xff\xfe SET GLOBAL wsrep_sst_auth = ' + (
            "'%s'" % MARKER).encode('utf-8')
        row = self.row(operation='editor_run', target=raw, statements='["SELECT 1"]',
                       verified=None, policy=None, after=None, message=None)
        self.insert(row)
        self.assertIsInstance(self.stored_details(row['id'])['target'], bytes)
        records, objects = self.assert_public_reads_hide_marker(self.store, (row['id'],))
        self.assertEqual(objects, [])
        self.assertIsInstance(records[0]['target'], str)
        self.assertEqual(records[0]['target'], dbops.redact(raw.decode('utf-8', errors='replace')))
        self.assertIn(dbops.REDACTED, records[0]['target'])
        changes = self.scrub(row)
        self.assertIsInstance(changes['target'], str)
        self.assertNotIn(MARKER, changes['target'])
        self.assertIn(dbops.REDACTED, changes['target'])
        self.assertEqual(self.stored_details(row['id'])['target'], records[0]['target'])
        self.assertNotIn(MARKER, json.dumps(self.stored_details(row['id'])))

    def test_sensitive_messages_keep_only_distinct_fixed_refusal_texts(self):
        prefix = workspace_store._SENSITIVE_AUDIT_MESSAGE
        texts = list(variables._SENSITIVE_PROBLEM_TEXT.values())
        messages = [prefix] + [prefix + ' ' + text for text in texts]
        messages += [prefix + ' ' + ' '.join(texts), prefix + ' ' + ' '.join(reversed(texts))]
        expected = {}
        for message in messages:
            row = self.row(message=message)
            expected[self.insert(row)] = message
            # The read boundary also preserves the safe text before a scrub.
            record = workspace_store._audit_record(row)
            self.assertEqual(record['message'], message)
            self.assertNotIn(MARKER, json.dumps(record))
        records, _ = self.assert_public_reads_hide_marker(self.store, expected)
        for record in records:
            self.assertEqual(record['message'], expected[record['id']])
            stored = self.stored_details(record['id'])
            self.assertEqual(stored['message'], expected[record['id']])
            self.assertNotIn(MARKER, json.dumps(stored))

    def test_sensitive_messages_reject_extra_text_duplicates_and_whitespace(self):
        prefix = workspace_store._SENSITIVE_AUDIT_MESSAGE
        text = variables._SENSITIVE_PROBLEM_TEXT['invalid_value']
        valid = prefix + ' ' + text
        messages = (
            valid + ' ' + MARKER, MARKER + valid, valid + '\n' + MARKER,
            valid + ' ' + text, prefix + '  ' + text, prefix + '\t' + text,
            prefix + '\n' + text, valid + ' ', valid + '\x00', text,
            prefix.lower(), prefix + text, None, '',
            prefix + ' ' + variables._SENSITIVE_PROBLEM_FALLBACK,
        )
        ids = []
        for message in messages:
            row = self.row(message=message)
            ids.append(self.insert(row))
            record = workspace_store._audit_record(row)
            self.assertEqual(record['message'], prefix)
            self.assertNotIn(MARKER, json.dumps(record))
        records, _ = self.assert_public_reads_hide_marker(self.store, ids)
        for record in records:
            self.assertEqual(record['message'], prefix)
            stored = self.stored_details(record['id'])
            self.assertEqual(stored['message'], prefix)
            self.assertNotIn(MARKER, json.dumps(stored))

    def test_unrelated_values_are_preserved_on_read_and_byte_for_byte_on_disk(self):
        fields = {
            'statements': '[  "SELECT 1"  ]',
            'target': '{"name": "max_connections",  "note": "password=abc", '
                      '"value": "MASTER_PASSWORD = \'abc\'"}',
            'verified': '[ "password=abc",  "password=\'abc\'" ]',
            'policy': '{"text":  "password=abc"}',
            'message': 'password=abc',
            'after': '{"value":  "password=abc"}',
        }
        row = self.row(**fields)
        self.insert(row)
        for store in (self.store, self.reopen_for_scrub()):
            record = store.audit_records(record_id=row['id'])[0]
            for column, raw in fields.items():
                expected = raw if column == 'message' else json.loads(raw)
                self.assertEqual(record[column], expected, column)
            self.assertEqual(self.stored_details(row['id']), fields)
        self.assertEqual(self.scrub(row), {})
        self.assertEqual(self.scrub(row, with_operation=False), {})

    def test_long_unrelated_spaces_and_quotes_are_preserved(self):
        padding = ' ' * dbops._TEXT_CAP + '\"\'' * dbops._TEXT_CAP
        target = {'name': 'max_connections', 'note': padding + 'password=abc'}
        row = self.row(operation='editor_run', target=json.dumps(target),
                       statements='["SELECT 1"]', verified=None, policy=None,
                       after=None, message='Public historical message')
        self.insert(row)
        record = self.store.audit_records(record_id=row['id'])[0]
        self.assertEqual(record['target'], target)
        self.assertEqual(record['message'], row['message'])
        self.assertEqual(self.stored_details(row['id'])['target'], row['target'])
        self.assertEqual(self.scrub(row), {})
        self.assertEqual(self.scrub(row, with_operation=False), {})

    def test_1200_levels_of_stored_nesting_are_replaced_without_a_read_error(self):
        deep = '[' * 1200 + json.dumps(MARKER) + ']' * 1200
        row = self.row(after=deep)
        self.insert(row)
        record = self.store.audit_records(record_id=row['id'])[0]
        self.assertEqual(record['after'], UNREADABLE)
        self.assertNotIn(MARKER, json.dumps(record))
        self.assertEqual(json.loads(self.scrub(row)['after']), UNREADABLE)
        self.assert_public_reads_hide_marker(self.store, (row['id'],))

    def test_redact_strings_bounds_already_decoded_nesting(self):
        value = MARKER
        for index in range(1200):
            value = [value] if index % 2 else {'nested': value}
        clean = workspace_store._redact_strings(value, dbops.redact)
        depth = 0
        cursor = clean
        while isinstance(cursor, (list, dict)):
            depth += 1
            self.assertLessEqual(depth, 65)
            cursor = cursor[0] if isinstance(cursor, list) else cursor['nested']
        self.assertEqual(cursor, UNREADABLE)
        self.assertNotIn(MARKER, json.dumps(clean))

    def test_unexpected_read_error_keeps_metadata_and_removes_all_details(self):
        row = self.row(status='unknown', outcome='timeout', os_user='tester',
                       profile_id='legacy-profile', profile_name='Primary',
                       connection_type='production', db_user='dba',
                       server_version='8.4.11', ssh='admin@bastion:22',
                       error_code=2013, duration_ms=1200.0)
        # Open before inserting through a separate connection so the failure
        # below exercises only the read boundary, not the per-open scrub.
        read_connection = self.store._connect()
        self.addCleanup(read_connection.close)
        self.insert(row)
        # Inject only an unexpected workspace boundary failure. The SQL
        # classifier, dbops redaction and policy checks remain real.
        with mock.patch.object(self.store, '_connect', return_value=read_connection), \
                mock.patch.object(workspace_store, '_redact_audit_fields',
                               side_effect=RuntimeError('unexpected ' + MARKER)) as failure:
            records = self.store.audit_records(record_id=row['id'])
        failure.assert_called_once()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record['statements'], [])
        for column in ('target', 'verified', 'policy', 'after'):
            self.assertIsNone(record[column], column)
        self.assertEqual(record['message'],
                         'Audit record could not be read; its details were removed.')
        for column in ('id', 'attempted_at', 'finished_at', 'status', 'outcome',
                       'surface', 'os_user', 'operation', 'error_code', 'duration_ms'):
            self.assertEqual(record[column], row[column], column)
        self.assertTrue(record['outcome_unknown'])
        self.assertEqual(record['connection'], {
            'profile_id': row['profile_id'], 'profile_name': row['profile_name'],
            'type': row['connection_type'], 'read_only': False,
            'host': row['host'], 'port': row['port'], 'user': row['db_user'],
            'engine': row['engine'], 'server_version': row['server_version'], 'ssh': row['ssh'],
        })
        self.assertNotIn(MARKER, json.dumps(record))
        self.assertIn(MARKER, json.dumps(self.stored_details(row['id'])))
        self.store._connect().close()
        self.assertNotIn(MARKER, json.dumps(self.stored_details(row['id'])))

    def test_history_list_redacts_legacy_wsrep_sql_and_preserves_run_metadata(self):
        sql = "SET GLOBAL wsrep_sst_auth = '%s'; SELECT 1;" % MARKER
        entry = {
            'at': '2026-11-28T12:00:00+00:00',
            'connection': {'profile_id': 'legacy-profile', 'host': 'db.local', 'port': 3306},
            'sql': sql, 'statements': 2, 'statements_run': 2, 'status': 'done',
        }
        key = uuid.uuid4().hex
        with closing(sqlite3.connect(str(self.store.path))) as conn, conn:
            conn.execute('INSERT INTO records (id, kind, updated, payload) VALUES (?, ?, ?, ?)',
                         (key, workspace_store.HISTORY_KIND, entry['at'], json.dumps(entry)))
        for profile_id in (None, 'legacy-profile'):
            with self.subTest(profile_id=profile_id):
                result = self.store.history_list(profile_id=profile_id)
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]['sql'], dbops.redact(sql))
                self.assertNotIn(MARKER, json.dumps(result))
                self.assertEqual(result[0]['statements'], 2)
                self.assertEqual(result[0]['connection'], entry['connection'])
                self.assertEqual(result[0]['id'], key)
        self.assertEqual(self.store.history_list(profile_id='another-profile'), [])


if __name__ == '__main__':
    unittest.main()
