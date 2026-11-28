"""Audit JSON remains parseable when redacted values exceed the text cap."""
import contextlib
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from myflames import dbops
from myflames.workspace_store import WorkspaceStore


class TestAuditJsonCap(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        env = mock.patch.dict(os.environ, {'HOME': self.directory.name, 'USERPROFILE': self.directory.name,
                                           'MYFLAMES_SECRET_BACKEND': 'vault'})
        env.start()
        self.addCleanup(env.stop)
        self.store = WorkspaceStore()

    def assert_truncated(self, stored, serialized):
        self.assertLessEqual(len(stored), dbops._TEXT_CAP)
        parsed = json.loads(stored)
        self.assertEqual(set(parsed), {'truncated', 'original_length', 'preview'})
        self.assertIs(parsed['truncated'], True)
        self.assertEqual(parsed['original_length'], len(serialized))
        self.assertTrue(parsed['preview'])
        self.assertLess(len(parsed['preview']), len(serialized))
        self.assertTrue(serialized.startswith(parsed['preview']))
        return parsed

    def test_large_target_is_valid_bounded_json(self):
        target = {'name': 'x' * 50000}
        serialized = json.dumps(target, ensure_ascii=False, allow_nan=False, default=str)
        self.assert_truncated(dbops._json(target, None), serialized)

    def test_escaped_previews_still_fit(self):
        for sample in ('"', '\\', '\x00\x01\b\f\n\r\t', 'é漢😀', '"\\\n\x00é漢😀'):
            with self.subTest(sample=repr(sample)):
                target = {'name': sample * 25000}
                serialized = json.dumps(target, ensure_ascii=False, allow_nan=False, default=str)
                parsed = self.assert_truncated(dbops._json(target, None), serialized)
                if 'é' in sample:
                    self.assertIn('é', parsed['preview'])

    def test_small_value_is_unchanged(self):
        value = {'name': 'café', 'values': [True, None, 10], 'quoted': '"\\\n'}
        expected = json.dumps(value, ensure_ascii=False, allow_nan=False, default=str)
        self.assertEqual(dbops._json(value, None), expected)

    def test_value_exactly_at_cap_is_unchanged(self):
        value = 'x' * (dbops._TEXT_CAP - 2)
        expected = json.dumps(value, ensure_ascii=False)
        self.assertEqual(len(expected), dbops._TEXT_CAP)
        self.assertEqual(dbops._json(value, None), expected)

    def test_none_stays_sql_null(self):
        self.assertIsNone(dbops._json(None, None))

    def test_oversized_preview_cannot_leak_password(self):
        # Hostile target text must be redacted before becoming a preview.
        password = 'audit-private-password'
        value = {'password': password, 'name': password + ' ' + 'x' * 50000}
        stored = dbops._json(value, password)
        serialized = json.dumps({'name': dbops.REDACTED + ' ' + 'x' * 50000},
                                ensure_ascii=False, allow_nan=False)
        parsed = self.assert_truncated(stored, serialized)
        self.assertNotIn(password, stored)
        self.assertIn(dbops.REDACTED, parsed['preview'])
        self.assertNotIn('"password"', parsed['preview'])

    def stored_fields(self, audit_id):
        with contextlib.closing(sqlite3.connect(str(self.store.path))) as connection:
            return connection.execute('SELECT target, verified, policy, after FROM audit WHERE id = ?',
                                      (audit_id,)).fetchone()

    def test_outcome_persists_parseable_huge_target(self):
        target = {'name': 'x' * 50000}
        trail = dbops.AuditTrail(self.store, 'kill', 'ui', policy=target)
        audit_id = trail.outcome(['KILL QUERY 1'], 'refused', target=target, verified=target)
        self.assertIsNotNone(audit_id)
        row = self.stored_fields(audit_id)
        self.assertIsNotNone(row)
        serialized = json.dumps(target, ensure_ascii=False)
        for stored in row[:3]:
            self.assert_truncated(stored, serialized)
        self.assertIsNone(row[3])
        self.assertIs(self.store.audit_records()[0]['target']['truncated'], True)

    def test_completion_persists_parseable_huge_after(self):
        value = {'name': '"\\\n漢' * 25000}
        trail = dbops.AuditTrail(self.store, 'kill', 'ui')
        audit_id = trail.attempt(['KILL QUERY 1'], target=value, verified=value)
        trail.complete('ok', after=value)
        row = self.stored_fields(audit_id)
        self.assertIsNotNone(row)
        serialized = json.dumps(value, ensure_ascii=False)
        for index in (0, 1, 3):
            self.assert_truncated(row[index], serialized)
        self.assertIsNone(row[2])


if __name__ == '__main__':
    unittest.main()
