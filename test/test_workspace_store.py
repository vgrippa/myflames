"""Local persistence remains explicit, bounded, and credential-free."""
import copy
import json
import os
import stat
import errno
from pathlib import Path
import contextlib
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from myflames import secret_store, workspace_store
from myflames.workspace_store import WorkspaceStore, validate_bundle

PLAN = (Path(__file__).parent / 'mysql-explain-json-sample.json').read_text(encoding="utf-8")


def bundle():
    return {'schema_version': 'investigation-1.0', 'name': 'Index experiment',
            'notes': 'Compare with warm cache', 'tags': ['checkout'], 'baseline_id': 'base',
            'plans': [{'id': 'base', 'name': 'Original', 'raw': PLAN}]}



def _abs(path):
    """A POSIX-style test path made absolute for this platform: unchanged on
    macOS and Linux, drive-absolute on Windows, where Python 3.13+ no longer
    treats a path that starts with one slash as absolute."""
    return os.path.abspath(path)

class TestWorkspaceStore(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = patch.dict(os.environ, {'HOME': self.temp.name, 'USERPROFILE': self.temp.name,
                                         'MYFLAMES_SECRET_BACKEND': 'vault'})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop('MYFLAMES_VAULT_PASSPHRASE', None)
        self.path = Path(self.temp.name) / 'private' / 'workspace.sqlite3'
        self.store = WorkspaceStore(self.path)
        secret_store._reset_windows_acl_cache()
        self.addCleanup(secret_store._reset_windows_acl_cache)

    def test_windows_concurrent_connections_apply_each_acl_once(self):
        # Set up SQLite before the race, then model a fresh backend process.
        # Only the Win32 ACL call is mocked; every connection is real.
        self.store._connect().close()
        secret_store._reset_windows_acl_cache()
        barrier = threading.Barrier(20, timeout=10)
        results, errors = [], []
        result_lock = threading.Lock()

        def connect():
            try:
                barrier.wait()
                with contextlib.closing(WorkspaceStore(self.path)._connect()) as conn:
                    value = conn.execute('SELECT 1').fetchone()[0]
                with result_lock:
                    results.append(value)
            except BaseException as exc:
                with result_lock:
                    errors.append(exc)

        def protect(path, directory=False):
            # A slow ACL call makes simultaneous cache misses overlap reliably.
            time.sleep(0.01)

        with patch.object(sys, 'platform', 'win32'), \
                patch.object(secret_store, '_windows_owner_only', side_effect=protect) as acl:
            threads = [threading.Thread(target=connect) for _ in range(20)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])
            self.assertEqual(results, [1] * 20)
            calls = [(Path(call[0][0]), bool(call[1].get('directory'))) for call in acl.call_args_list]
            self.assertCountEqual(calls, [(self.path.parent, True), (self.path, False)])
            # A warm connection must not write either ACL again.
            self.store._connect().close()
            self.assertEqual(acl.call_count, 2)

    def test_windows_replaced_database_gets_its_own_acl(self):
        self.store._connect().close()
        secret_store._reset_windows_acl_cache()
        with patch.object(sys, 'platform', 'win32'), \
                patch.object(secret_store, '_windows_owner_only') as acl:
            self.store._connect().close()
            self.store._connect().close()
            self.assertEqual(acl.call_count, 2)
            replacement = self.path.with_name('replacement.sqlite3')
            replacement.write_bytes(self.path.read_bytes())
            before, after = self.path.stat(), replacement.stat()
            self.assertNotEqual((before.st_dev, before.st_ino), (after.st_dev, after.st_ino))
            replacement.replace(self.path)
            self.store._connect().close()
            self.store._connect().close()
            calls = [(Path(call[0][0]), bool(call[1].get('directory'))) for call in acl.call_args_list]
            self.assertEqual(calls, [(self.path.parent, True), (self.path, False), (self.path, False)])

    def test_windows_failed_acl_is_retried_before_sqlite_connect(self):
        self.store._connect().close()
        secret_store._reset_windows_acl_cache()
        fail = [True]

        def protect(path, directory=False):
            if Path(path) == self.path and fail[0]:
                fail[0] = False
                raise secret_store.SecretStoreError('Cannot enforce owner-only Windows permissions')

        with patch.object(sys, 'platform', 'win32'), \
                patch.object(secret_store, '_windows_owner_only', side_effect=protect) as acl, \
                patch.object(workspace_store.sqlite3, 'connect', wraps=sqlite3.connect) as connect:
            with self.assertRaisesRegex(secret_store.SecretStoreError, 'Cannot enforce owner-only'):
                self.store._connect()
            connect.assert_not_called()
            self.store._connect().close()
            self.store._connect().close()
            self.assertEqual(connect.call_count, 2)
            calls = [(Path(call[0][0]), bool(call[1].get('directory'))) for call in acl.call_args_list]
            self.assertEqual(calls, [(self.path.parent, True), (self.path, False), (self.path, False)])

    def test_windows_cached_acl_still_rejects_links_and_wrong_file_types(self):
        self.store._connect().close()
        secret_store._reset_windows_acl_cache()
        real_lstat = os.lstat
        with patch.object(sys, 'platform', 'win32'), \
                patch.object(secret_store, '_windows_owner_only') as acl:
            self.store._connect().close()
            acl.reset_mock()
            for target in (self.path.parent, self.path):
                for mode in (stat.S_IFLNK, stat.S_IFREG if target == self.path.parent else stat.S_IFDIR):
                    # Keep the identity unchanged, so an early cache return
                    # would incorrectly bypass the refusal. No symlink privilege
                    # is needed to exercise this on the Windows CI runner.
                    def invalid(path, *args, **kwargs):
                        info = real_lstat(path, *args, **kwargs)
                        if str(path) == str(target):
                            fields = list(info)
                            fields[0] = mode | 0o600
                            return os.stat_result(fields)
                        return info

                    with self.subTest(target=target, mode=mode), \
                            patch.object(os, 'lstat', side_effect=invalid), \
                            patch.object(workspace_store.sqlite3, 'connect') as connect:
                        with self.assertRaisesRegex(secret_store.SecretStoreError, 'symbolic link|wrong file type'):
                            self.store._connect()
                        connect.assert_not_called()
                        acl.assert_not_called()

    def test_windows_cached_acl_still_checks_the_opened_database_identity(self):
        self.store._connect().close()
        secret_store._reset_windows_acl_cache()
        identity = self.path.stat()
        real_fstat = os.fstat
        descriptors = []

        def replaced(fd):
            info = real_fstat(fd)
            if (info.st_dev, info.st_ino) == (identity.st_dev, identity.st_ino):
                descriptors.append(fd)
                fields = list(info)
                fields[1] += 1
                return os.stat_result(fields)
            return info

        with patch.object(sys, 'platform', 'win32'), \
                patch.object(secret_store, '_windows_owner_only') as acl:
            self.store._connect().close()
            acl.reset_mock()
            with patch.object(os, 'fstat', side_effect=replaced), \
                    patch.object(workspace_store.sqlite3, 'connect') as connect:
                with self.assertRaisesRegex(secret_store.SecretStoreError, 'changed while it was being opened'):
                    self.store._connect()
                connect.assert_not_called()
                acl.assert_not_called()
        self.assertTrue(descriptors)
        for fd in set(descriptors):
            with self.assertRaises(OSError):
                real_fstat(fd)

    @unittest.skipUnless(os.name == 'posix', 'POSIX storage ownership')
    def test_windows_cached_acl_still_checks_posix_ownership(self):
        self.store._connect().close()
        secret_store._reset_windows_acl_cache()
        real_lstat = os.lstat
        with patch.object(sys, 'platform', 'win32'), \
                patch.object(secret_store, '_windows_owner_only') as acl:
            self.store._connect().close()
            acl.reset_mock()
            for target in (self.path.parent, self.path):
                def foreign(path, *args, **kwargs):
                    info = real_lstat(path, *args, **kwargs)
                    if str(path) == str(target):
                        fields = list(info)
                        fields[4] = os.geteuid() + 1
                        return os.stat_result(fields)
                    return info

                with self.subTest(target=target), patch.object(os, 'lstat', side_effect=foreign), \
                        patch.object(workspace_store.sqlite3, 'connect') as connect:
                    with self.assertRaisesRegex(secret_store.SecretStoreError, 'owned'):
                        self.store._connect()
                    connect.assert_not_called()
                    acl.assert_not_called()

    def test_gate65_session_restore_keeps_clauses_and_redacts_restarted_set(self):
        cases = (
            ("UPDATE cfg SET s3_secret_key = 'abc' WHERE id = 1",
             "UPDATE cfg SET s3_secret_key = '[redacted]' WHERE id = 1"),
            ("INSERT INTO cfg SET s3_secret_key = 'abc' ON DUPLICATE KEY UPDATE is_admin = 1",
             "INSERT INTO cfg SET s3_secret_key = '[redacted]' ON DUPLICATE KEY UPDATE is_admin = 1"),
            ("SET GLOBAL max_connections = 500\nSET GLOBAL wsrep_sst_auth = CONCAT('script-secret', 'tail')",
             'SET GLOBAL max_connections = 500\nSET GLOBAL wsrep_sst_auth = [redacted]'),
            ("DELIMITER //\nSET GLOBAL max_connections = 500//\n"
             "SET GLOBAL wsrep_sst_auth = CONCAT('script-secret', 'tail')",
             'DELIMITER //\nSET GLOBAL max_connections = 500//\nSET GLOBAL wsrep_sst_auth = [redacted]'),
        )
        state = {'tabs': [{'sql': sql} for sql, _ in cases]}
        expected = {'tabs': [{'sql': sql} for _, sql in cases]}
        self.assertEqual(workspace_store.validate_session_state(state), expected)
        self.store.save_session(state, 0)
        self.assertEqual(WorkspaceStore(self.path).load_session()['state'], expected)
        # Saving must not alter the editor's original in-memory SQL.
        self.assertEqual(state['tabs'][0]['sql'], cases[0][0])

    def test_gate65_session_restore_redacts_urls_names_echoes_and_comment_values(self):
        cases = (
            ("SELECT 'mysql://reader@h1,mysql://admin:PW@h2'",
             "SELECT 'mysql://reader@h1,mysql://admin:[redacted]@h2'"),
            ("SELECT 'mysql://app:2024/secret@db1:3306/shop'",
             "SELECT 'mysql://app:[redacted]@db1:3306/shop'"),
            ('SET GLOBAL "wsrep_sst_auth" = CONCAT(\'ansi-secret\', \'tail\')',
             'SET GLOBAL "wsrep_sst_auth" = [redacted]'),
            ('EXECUTE IMMEDIATE "SET GLOBAL wsrep_sst_auth = \'echo-secret\'"',
             'EXECUTE IMMEDIATE "SET GLOBAL wsrep_sst_auth = \'[redacted]\'"'),
            ('SET GLOBAL wsrep_sst_auth = /*!80000987654321*/',
             'SET GLOBAL wsrep_sst_auth = /*!80000[redacted]*/'),
            ("SELECT 2 */* it's */ 3; SET GLOBAL wsrep_sst_auth = CONCAT('marker-secret', 'tail')",
             "SELECT 2 */* it's */ 3; SET GLOBAL wsrep_sst_auth = [redacted]"),
        )
        # Every SQL-bearing session key uses the same storage boundary.
        fields = ('sql', 'text', 'query', 'statement', 'sql_text')
        state = {'tabs': [{key: sql for key in fields} for sql, _ in cases]}
        expected = {'tabs': [{key: sql for key in fields} for _, sql in cases]}
        self.assertEqual(workspace_store.validate_session_state(state), expected)
        self.store.save_session(state, 0)
        self.assertEqual(WorkspaceStore(self.path).load_session()['state'], expected)

    def test_g7_deleted_member_with_active_snapshot_is_a_clean_refusal(self):
        active = self.store.save('profile', dict(name='active', host='active', user='u', group='G'), 'active')
        member = self.store.save('profile', dict(name='member', host='member', user='u', group='G'), 'member')
        observation = self.store.begin_topology_observation()
        self.store.delete('profile', member['id'])
        self.store.record_topology_identity(member['id'], {'server_uuid': 'aaaaaaaa-0000-4000-8000-000000000001'},
                                            expected=member, observation=observation, active=active)
        self.assertIsNone(self.store.get('profile', member['id']))

    def test_g7_member_and_active_must_share_group_generation(self):
        active = self.store.save('profile', dict(name='active', host='active', user='u', group='G'), 'active')
        member = self.store.save('profile', dict(name='member', host='member', user='u', group='G'), 'member')
        # Model an old topology row beside a newly created group incarnation.
        with contextlib.closing(self.store._connect()) as conn, conn:
            row = conn.execute('SELECT payload FROM records WHERE id=?', (member['id'],)).fetchone()
            value = json.loads(row[0])
            value['group_generation'] = 'old-generation'
            conn.execute('UPDATE records SET payload=? WHERE id=?', (json.dumps(value), member['id']))
        member = self.store.get('profile', member['id'])
        self.store.record_topology_identity(member['id'], {'server_uuid': 'aaaaaaaa-0000-4000-8000-000000000001'},
                                            expected=member, active=active)
        self.assertNotIn('topology_identity', self.store.get('profile', member['id']))

    def test_topology_observations_keep_start_order_across_store_instances(self):
        profile = self.store.save('profile', {'name': 'db', 'host': 'db.example', 'user': 'monitor'}, 'db')
        older = self.store.begin_topology_observation()
        reopened = WorkspaceStore(self.path)
        newer = reopened.begin_topology_observation()
        reopened.record_topology_identity('db', {'server_uuid': 'aaaaaaaa-0000-4000-8000-000000000001'}, expected=profile, observation=newer)
        before = reopened._profile('db', include_updated=True)
        self.store.record_topology_identity('db', {'server_uuid': 'aaaaaaaa-0000-4000-8000-000000000002'}, expected=profile, observation=older)
        self.assertEqual(self.store._profile('db', include_updated=True), before)
        # Equal observations are idempotent, even if a caller supplies new data.
        self.store.record_topology_identity('db', {'server_uuid': 'aaaaaaaa-0000-4000-8000-000000000003'}, expected=profile, observation=newer)
        self.assertEqual(self.store._profile('db', include_updated=True), before)
        self.store.record_topology_identity('db', {'server_uuid': 'aaaaaaaa-0000-4000-8000-000000000004'}, expected=profile)
        self.assertEqual(self.store._profile('db')['topology_identity']['server_uuid'], 'aaaaaaaa-0000-4000-8000-000000000004')

    def test_review_identity_conflict_rolls_back_profile_observation_and_clock(self):
        target = self.store.save('profile', dict(name='target', host='target', user='u', group='G'), 'target')
        peer = self.store.save('profile', dict(name='peer', host='peer', user='u', group='G'), 'peer')
        own_uuid = 'aaaaaaaa-0000-4000-8000-000000000001'
        claimed_uuid = 'bbbbbbbb-0000-4000-8000-000000000002'

        def snapshot():
            with contextlib.closing(self.store._connect()) as conn:
                return tuple(conn.iterdump())

        for field in ('server_uuid', 'wsrep_node_uuid'):
            for saved_uuid in (claimed_uuid, claimed_uuid.upper(), ' ' + claimed_uuid.upper() + ' '):
                for reserve in (False, True):
                    with self.subTest(field=field, saved_uuid=saved_uuid, reserve=reserve):
                        self.store.record_topology_identity(target['id'], {field: own_uuid})
                        # Older saved claims need not already be canonical.
                        with contextlib.closing(self.store._connect()) as conn, conn:
                            kind, value = self.store._record(conn, peer['id'])
                            value['topology_identity'] = {field: saved_uuid}
                            conn.execute('UPDATE records SET payload=? WHERE id=?',
                                         (json.dumps(value), peer['id']))
                        observation = self.store.begin_topology_observation() if reserve else None
                        before = snapshot()
                        with self.assertRaisesRegex(workspace_store.TopologyIdentityConflict,
                                                    '^peer already identifies this server'):
                            self.store.record_topology_identity(target['id'], {field: claimed_uuid.upper()},
                                expected=target, observation=observation, refuse_conflicts=True)
                        self.assertEqual(snapshot(), before)

    def test_review_identity_allows_own_claim_and_claims_outside_its_group(self):
        own_uuid = 'aaaaaaaa-0000-4000-8000-000000000001'
        for target_group, peer_group in (('G', 'H'), ('G', ''), ('', '')):
            with self.subTest(target_group=target_group, peer_group=peer_group):
                target = self.store.save('profile', dict(name='target', host='target', user='u',
                                                       group=target_group), 'target')
                peer = self.store.save('profile', dict(name='peer', host='peer', user='u',
                                                     group=peer_group), 'peer')
                for field in ('server_uuid', 'wsrep_node_uuid'):
                    self.store.record_topology_identity(peer['id'], {field: own_uuid})
                    self.store.record_topology_identity(target['id'], {field: own_uuid})
                    self.store.record_topology_identity(target['id'], {field: own_uuid.upper(), 'last_role': 'node'},
                                                       expected=target, refuse_conflicts=True)
                    identity = self.store.get('profile', target['id'])['topology_identity']
                    self.assertEqual(identity[field], own_uuid)
                    self.assertEqual(identity['last_role'], 'node')

    def test_status_identity_observations_keep_existing_duplicate_claim_policy(self):
        identity = {'server_uuid': 'aaaaaaaa-0000-4000-8000-000000000001',
                    'wsrep_node_uuid': 'bbbbbbbb-0000-4000-8000-000000000002'}
        for pid in ('one', 'two'):
            profile = self.store.save('profile', dict(name=pid, host=pid, user='u', group='G'), pid)
            self.store.record_topology_identity(pid, identity, expected=profile)
        for pid in ('one', 'two'):
            saved = self.store.get('profile', pid)['topology_identity']
            self.assertEqual({field: saved[field] for field in identity}, identity)

    def test_topology_observation_rejects_tokens_from_another_store(self):
        self.store.save('profile', {'name': 'db', 'host': 'db.example', 'user': 'monitor'}, 'db')
        other = WorkspaceStore(self.path.parent / 'other.sqlite3')
        observation = other.begin_topology_observation()
        self.store.record_topology_identity('db', {'server_uuid': 'aaaaaaaa-0000-4000-8000-000000000005'}, observation=observation)
        self.assertNotIn('topology_identity', self.store._profile('db'))

    def test_newer_reserved_observation_can_finish_after_an_older_probe(self):
        profile = self.store.save('profile', {'name': 'db', 'host': 'db.example', 'user': 'monitor'}, 'db')
        older = workspace_store._topology_probe_observation(profile)
        newer = self.store.begin_topology_observation()
        self.store.record_topology_identity('db', {'server_uuid': 'aaaaaaaa-0000-4000-8000-000000000002', '_topology_observation': older},
                                            expected=profile)
        self.store.record_topology_identity('db', {'server_uuid': 'aaaaaaaa-0000-4000-8000-000000000001'}, expected=profile, observation=newer)
        before = self.store._profile('db', include_updated=True)
        self.assertEqual(before['topology_identity']['server_uuid'], 'aaaaaaaa-0000-4000-8000-000000000001')
        self.store.record_topology_identity('db', {'server_uuid': 'aaaaaaaa-0000-4000-8000-000000000003', '_topology_observation': older},
                                            expected=profile)
        self.assertEqual(self.store._profile('db', include_updated=True), before)

    def test_probe_rejects_a_changed_snapshot_from_another_process_epoch(self):
        profile = self.store.save('profile', {'name': 'db', 'host': 'db.example', 'user': 'monitor'}, 'db')
        older = workspace_store._topology_probe_observation(profile)
        # A separate workspace process has an unrelated monotonic origin.
        with patch.object(workspace_store, '_TOPOLOGY_EPOCH', 'another-process'):
            reopened = WorkspaceStore(self.path)
            reopened.record_topology_identity('db', {'server_uuid': 'aaaaaaaa-0000-4000-8000-000000000001'}, expected=profile)
        before = self.store._profile('db', include_updated=True)
        self.store.record_topology_identity('db', {'server_uuid': 'aaaaaaaa-0000-4000-8000-000000000002', '_topology_observation': older},
                                            expected=profile)
        self.assertEqual(self.store._profile('db', include_updated=True), before)

    def test_client_choice_read_and_clear_do_not_create_a_database(self):
        self.assertIsNone(self.store.client_choice('mysql'))
        self.assertIsNone(self.store.set_client_choice('mysql', None))
        self.assertFalse(self.path.exists())

    def test_client_choice_round_trip_and_clear(self):
        value = str(Path(self.temp.name) / 'client' / 'mysql')
        self.assertEqual(self.store.set_client_choice('mysql', value), value)
        self.assertEqual(WorkspaceStore(self.path).client_choice('mysql'), value)
        replacement = str(Path(self.temp.name) / 'mariadb')
        self.store.set_client_choice('mysql', replacement)
        self.assertEqual(WorkspaceStore(self.path).client_choice('mysql'), replacement)
        self.store.set_client_choice('mysql', None)
        self.assertIsNone(WorkspaceStore(self.path).client_choice('mysql'))

    def test_client_choice_refuses_invalid_types_without_changing_setting(self):
        self.store.set_client_choice('mysql', _abs('/chosen/mysql'))
        for value in ('', 3, True, {}, []):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.set_client_choice('mysql', value)
        self.assertEqual(self.store.client_choice('mysql'), _abs('/chosen/mysql'))

    def test_client_choice_does_not_allow_per_connection_binary_fields(self):
        self.store.set_client_choice('mysql', _abs('/chosen/mysql'))
        with self.assertRaises(ValueError):
            self.store.connection_with_saved_password({'host': 'localhost', 'binary': '/other/mysql'})

    def test_client_choices_are_independent_and_bundle_is_preserved(self):
        self.store.set_client_choice('mysql', 'bundled')
        self.store.set_client_choice('mariadb', _abs('/opt/mariadb/mysql'))
        self.assertEqual(self.store.client_choice('mysql'), 'bundled')
        self.assertEqual(self.store.client_choice('mariadb'), _abs('/opt/mariadb/mysql'))
        self.store.set_client_choice('mysql', None)
        self.assertIsNone(self.store.client_choice('mysql'))
        self.assertEqual(self.store.client_choice('mariadb'), _abs('/opt/mariadb/mysql'))
        for engine in ('other', None, ''):
            with self.assertRaises(ValueError):
                self.store.client_choice(engine)
            with self.assertRaises(ValueError):
                self.store.set_client_choice(engine, None)

    def test_migrate_legacy_client_choice_once_including_broken_and_bundled(self):
        from myflames import connector
        cases = [(_abs('/opt/mysql'), 'mysql Ver 8.4.13', 'mysql', _abs('/opt/mysql')),
                 (_abs('/opt/mysql'), 'mysql Distrib 11.4.2-MariaDB', 'mariadb', _abs('/opt/mysql')),
                 (_abs('/bundled/bin/mysql'), 'mysql Ver 8.4.13', 'mysql', 'bundled'),
                 (_abs('/gone/mariadb-old'), None, 'mariadb', _abs('/gone/mariadb-old')),
                 (_abs('/gone/mysql'), None, 'mysql', _abs('/gone/mysql'))]
        for i, (value, banner, engine, expected) in enumerate(cases):
            store = WorkspaceStore(Path(self.temp.name) / ('case%d.sqlite3' % i))
            with contextlib.closing(store._connect()) as conn, conn:
                conn.execute("INSERT INTO settings VALUES ('client_binary', ?)", (value,))
            probe = (patch.object(connector, 'probe_client', return_value={'version': banner}) if banner
                     else patch.object(connector, 'probe_client', side_effect=ValueError('unusable')))
            with probe, patch.dict(os.environ, {'MYFLAMES_BUNDLED_CLIENT_DIR': _abs('/bundled/bin')}):
                store.migrate_client_choices()
            self.assertEqual(store.client_choice(engine), expected)
            with contextlib.closing(store._connect()) as conn:
                self.assertIsNone(conn.execute("SELECT value FROM settings WHERE key='client_binary'").fetchone())
            store.set_client_choice(engine, None)
            store.migrate_client_choices()
            self.assertIsNone(store.client_choice(engine))

    def test_app_update_last_check_survives_a_restart(self):
        self.assertIsNone(self.store.app_update_last_check())
        self.assertFalse(self.path.exists(), 'reading the last check never creates the store')
        record = {'checked_at': '2026-10-20T10:42:00Z', 'outcome': 'up_to_date', 'current_version': '3.1.0',
                  'latest_version': '3.1.0', 'reason': None}
        self.assertEqual(self.store.set_app_update_last_check(record), record)
        self.assertEqual(WorkspaceStore(self.path).app_update_last_check(), record)
        newer = dict(record, checked_at='2026-10-21T08:00:00Z', outcome='failed', reason='offline')
        self.store.set_app_update_last_check(newer)
        self.assertEqual(WorkspaceStore(self.path).app_update_last_check(), newer)
        for bad in (None, [], {'outcome': 'up_to_date'}, dict(record, reason='x' * 5000)):
            with self.subTest(bad=type(bad)), self.assertRaises(ValueError):
                self.store.set_app_update_last_check(bad)
        self.assertEqual(self.store.app_update_last_check(), newer)
        # A damaged value reads as never checked, not as an error.
        # closing(): sqlite3's context manager commits but leaves the file open,
        # and Windows cannot remove an open file when the temporary folder goes.
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
            conn.execute("UPDATE settings SET value = 'not json' WHERE key = 'app_update_last_check'")
        self.assertIsNone(self.store.app_update_last_check())

    def test_app_update_auto_defaults_on_without_creating_storage(self):
        self.assertIs(self.store.app_update_auto(), True)
        self.assertFalse(self.path.exists())
        self.assertIs(self.store.set_app_update_auto(False), False)
        self.assertIs(WorkspaceStore(self.path).app_update_auto(), False)
        self.assertIs(self.store.set_app_update_auto(True), True)
        self.assertIs(WorkspaceStore(self.path).app_update_auto(), True)
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
            conn.execute("UPDATE settings SET value = 'unexpected' WHERE key = 'app_update_auto'")
        self.assertIs(self.store.app_update_auto(), True)

    def test_app_update_auto_rejects_non_boolean_values(self):
        for invalid in (None, 0, 1, 'on', 'off', [], {}):
            with self.subTest(value=invalid), self.assertRaisesRegex(ValueError, 'true or false'):
                self.store.set_app_update_auto(invalid)
        self.assertFalse(self.path.exists())

    def test_ui_preferences_read_never_creates_storage(self):
        self.assertEqual(self.store.ui_preferences(), workspace_store.UI_PREFERENCE_DEFAULTS)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.path.parent.exists())
        self.assertEqual(self.store.set_ui_preferences({}), workspace_store.UI_PREFERENCE_DEFAULTS)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.path.parent.exists())
        self.assertIsNone(self.store.ui_theme_for_index())
        self.assertFalse(self.path.exists())

    def test_ui_preferences_round_trip_and_partial_update(self):
        changes = dict(workspace_store.UI_PREFERENCE_DEFAULTS, theme='one-dark', sidebar_width=296,
                       inspector_width=420, explain_format='json', files_show_hidden=True,
                       files_transfers_open=False, server_nav_collapsed=False,
                       health_auto_production=30, health_auto_development=60)
        self.assertEqual(self.store.set_ui_preferences(changes), changes)
        self.assertEqual(WorkspaceStore(self.path).ui_preferences(), changes)
        self.assertEqual(self.store.set_ui_preferences({'health_auto_production': 0}), dict(changes, health_auto_production=0))
        for theme in workspace_store.UI_THEME_IDS:
            self.assertEqual(self.store.set_ui_preferences({'theme': theme})['theme'], theme)
        for width in (workspace_store.UI_SIDEBAR_MIN, workspace_store.UI_SIDEBAR_MAX):
            self.assertEqual(self.store.set_ui_preferences({'sidebar_width': width})['sidebar_width'], width)
        for key in ('health_auto_production', 'health_auto_development'):
            for auto in (-1, 0, 10, 30, 60):
                self.assertEqual(self.store.set_ui_preferences({key: auto})[key], auto)

    def test_ui_inspector_explain_and_file_choices(self):
        for width in (280, 340, 560):
            self.store.set_ui_preferences({'inspector_width': width})
            self.assertEqual(WorkspaceStore(self.path).ui_preferences()['inspector_width'], width)
        for fmt in ('table', 'tree', 'json'):
            self.assertEqual(self.store.set_ui_preferences({'explain_format': fmt})['explain_format'], fmt)
        for key in ('files_show_hidden', 'files_transfers_open', 'hide_secret_parameter_values'):
            for flag in (True, False):
                self.assertEqual(self.store.set_ui_preferences({key: flag})[key], flag)
        before = self.store.ui_preferences()
        for key, values in (('inspector_width', (279, 561, True, 340.0, '340', None)),
                            ('explain_format', ('JSON', 'analyze', '', None, [], {})),
                            ('files_show_hidden', (1, 'true', None)),
                            ('files_transfers_open', (0, 'false', None))):
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    self.store.set_ui_preferences({'theme': 'fire', key: value})
                self.assertEqual(self.store.ui_preferences(), before)

    def test_ui_preferences_validation_is_atomic_and_strict(self):
        invalid = [None, [], {'unknown': True}, {'theme': '<script>alert(1)</script>'},
                   {'theme': 'Dark'}, {'theme': None}, {'theme': ['dark']}, {'theme': {}},
                   {'sidebar_width': 207}, {'sidebar_width': 321}, {'sidebar_width': 208.0},
                   {'sidebar_width': True}, {'server_nav_collapsed': 1},
                   {'server_nav_collapsed': 'false'}, {'health_auto_production': True},
                   {'health_auto_production': 1}, {'health_auto_production': '30'}, {'health_auto_production': 30.0},
                   {'health_auto': 30}]
        invalid.extend({key: value} for key in ('health_auto_production', 'health_auto_development')
                       for value in (True, 1, '30', 30.0, {}, [], 10**400))
        invalid.extend({key: value} for key in ('theme', 'sidebar_width', 'server_nav_collapsed')
                       for value in ({}, [], 10**400, 0.5))
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.store.set_ui_preferences(changes)
        self.assertFalse(self.path.exists())
        self.store.set_ui_preferences({'theme': 'nord'})
        with self.assertRaises(ValueError):
            self.store.set_ui_preferences({'theme': 'light', 'health_auto_production': 99})
        self.assertEqual(self.store.ui_preferences()['theme'], 'nord')

    def test_diagram_zoom_speed_is_persisted_and_strict(self):
        self.assertEqual(self.store.ui_preferences()['diagram_zoom_speed'], 100)
        for speed in (25, 50, 100, 150, 200):
            with self.subTest(speed=speed):
                self.store.set_ui_preferences({'diagram_zoom_speed': speed})
                self.assertEqual(WorkspaceStore(self.path).ui_preferences()['diagram_zoom_speed'], speed)
        before = self.store.ui_preferences()
        for value in (0, 300, '100', True, False, 100.0, None, [], {}):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.store.set_ui_preferences({'theme': 'fire', 'diagram_zoom_speed': value})
                self.assertEqual(self.store.ui_preferences(), before)
                # Invalid persisted JSON also falls back to Normal.
                with contextlib.closing(self.store._connect()) as conn, conn:
                    conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                                 ('ui.diagram_zoom_speed', json.dumps(value)))
                self.assertEqual(self.store.ui_preferences()['diagram_zoom_speed'], 100)
                self.store.set_ui_preferences({'diagram_zoom_speed': before['diagram_zoom_speed']})

    def test_ui_font_and_text_size_preferences_are_persisted_and_strict(self):
        self.assertEqual(self.store.ui_preferences()['ui_font'], 'system')
        self.assertEqual(self.store.ui_preferences()['ui_text_size'], 13)
        self.assertEqual(self.store.ui_preferences()['code_font'], 'system')
        self.assertEqual(self.store.ui_preferences()['code_text_size'], 13)
        for font in workspace_store.UI_FONT_IDS:
            with self.subTest(font=font):
                self.assertEqual(self.store.set_ui_preferences({'ui_font': font})['ui_font'], font)
        for font in workspace_store.UI_CODE_FONT_IDS:
            with self.subTest(font=font):
                self.assertEqual(self.store.set_ui_preferences({'code_font': font})['code_font'], font)
        for size in (workspace_store.UI_TEXT_SIZE_MIN, 13, workspace_store.UI_TEXT_SIZE_MAX):
            self.store.set_ui_preferences({'ui_text_size': size})
            self.assertEqual(WorkspaceStore(self.path).ui_preferences()['ui_text_size'], size)
        for size in (workspace_store.UI_CODE_TEXT_SIZE_MIN, 13, workspace_store.UI_CODE_TEXT_SIZE_MAX):
            self.store.set_ui_preferences({'code_text_size': size})
            self.assertEqual(WorkspaceStore(self.path).ui_preferences()['code_text_size'], size)
        before = self.store.ui_preferences()
        # A font id is never free text: CSS, quotes and unknown ids are
        # refused, and sizes outside the range or not integers are refused.
        bad_fonts = ('inter; } body { display: none', '"inter"', "'inter", 'Inter', 'inter\', sans-serif',
                     'unknown-font', '', 'system-ui', None, 13, True, [], {})
        bad_sizes = (0, 11, 17, 100, 13.0, True, False, '13', '13px', None, [], {})
        bad_code_sizes = (0, 10, 21, 100, 13.5, True, '13', None, [], {})
        for value in bad_fonts:
            with self.subTest(key='ui_font', value=value), self.assertRaises(ValueError):
                self.store.set_ui_preferences({'theme': 'fire', 'ui_font': value})
            with self.subTest(key='code_font', value=value), self.assertRaises(ValueError):
                self.store.set_ui_preferences({'theme': 'fire', 'code_font': value})
        for value in bad_sizes:
            with self.subTest(key='ui_text_size', value=value), self.assertRaises(ValueError):
                self.store.set_ui_preferences({'theme': 'fire', 'ui_text_size': value})
        for value in bad_code_sizes:
            with self.subTest(key='code_text_size', value=value), self.assertRaises(ValueError):
                self.store.set_ui_preferences({'theme': 'fire', 'code_text_size': value})
        self.assertEqual(self.store.ui_preferences(), before)
        # A code font id is not an interface font id, and the other way round.
        with self.assertRaises(ValueError):
            self.store.set_ui_preferences({'ui_font': 'jetbrains-mono'})
        with self.assertRaises(ValueError):
            self.store.set_ui_preferences({'code_font': 'inter'})
        self.assertEqual(self.store.ui_preferences(), before)
        # Invalid persisted JSON also falls back to the defaults.
        for key, value in (('ui_font', 'inter; } body { display: none'), ('code_font', 'comic-sans'),
                           ('ui_text_size', 99), ('code_text_size', 7)):
            with contextlib.closing(self.store._connect()) as conn, conn:
                conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)', ('ui.' + key, json.dumps(value)))
            self.assertEqual(self.store.ui_preferences()[key], workspace_store.UI_PREFERENCE_DEFAULTS[key])
            with contextlib.closing(self.store._connect()) as conn, conn:
                conn.execute('DELETE FROM settings WHERE key = ?', ('ui.' + key,))

    def test_ui_preferences_ignore_malformed_and_unknown_rows(self):
        self.store.set_ui_preferences({'theme': 'dark', 'health_auto_production': 60})
        with contextlib.closing(self.store._connect()) as conn, conn:
            for key, value in [('theme', 'dark'), ('sidebar_width', 'true'),
                               ('server_nav_collapsed', '1'), ('health_auto_production', 'broken'), ('health_auto_development', 'true'),
                               ('unknown', '"dark"')]:
                conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)', ('ui.' + key, value))
        self.assertEqual(self.store.ui_preferences(), workspace_store.UI_PREFERENCE_DEFAULTS)

    def test_ui_preferences_ignore_case_variant_prefixes(self):
        with contextlib.closing(self.store._connect()) as conn, conn:
            for key in ('UI.theme', 'Ui.theme', 'uI.theme', 'ui.Theme'):
                conn.execute('INSERT INTO settings VALUES (?, ?)', (key, '"dark"'))
        self.assertEqual(self.store.ui_preferences(), workspace_store.UI_PREFERENCE_DEFAULTS)
        self.assertIsNone(self.store.ui_theme_for_index())

    def test_ui_preferences_ignore_invalid_stored_json_types(self):
        for key in workspace_store.UI_PREFERENCE_DEFAULTS:
            values = [{}, [], 10**400, 0.5, 1 if key in ('server_nav_collapsed', 'files_show_hidden', 'files_transfers_open') else True]
            for value in values:
                with self.subTest(key=key, value=value):
                    with contextlib.closing(self.store._connect()) as conn, conn:
                        conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                                     ('ui.' + key, json.dumps(value)))
                    self.assertEqual(self.store.ui_preferences(), workspace_store.UI_PREFERENCE_DEFAULTS)
                    self.assertIsNone(self.store.ui_theme_for_index())

    def test_editor_settings_default_without_creating_storage(self):
        self.assertEqual(self.store.editor_settings(), workspace_store.EDITOR_SETTING_DEFAULTS)
        self.assertFalse(self.path.exists())

    def test_editor_settings_round_trip(self):
        expected = dict(workspace_store.EDITOR_SETTING_DEFAULTS, soft_wrap=True, multi_cursor=False)
        self.assertEqual(self.store.set_editor_settings({'soft_wrap': True, 'multi_cursor': False}), expected)
        self.assertEqual(WorkspaceStore(self.path).editor_settings(), expected)
        # A partial write changes only the keys it names.
        self.store.set_editor_settings({'soft_wrap': False})
        self.assertEqual(WorkspaceStore(self.path).editor_settings(),
                         dict(workspace_store.EDITOR_SETTING_DEFAULTS, multi_cursor=False))

    def test_editor_settings_rejects_unknown_keys_and_non_boolean_values(self):
        for changes in ({'unknown_key': True}, {'soft_wrap': 'on'}, {'soft_wrap': None}, {'soft_wrap': 1},
                        {'hover_info': []}, ['soft_wrap']):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.store.set_editor_settings(changes)
        self.assertFalse(self.path.exists())

    def test_editor_settings_ignore_unknown_and_malformed_stored_rows(self):
        self.store.set_editor_settings({'hover_info': False})
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO settings VALUES ('editor.unknown', 'on')")
            conn.execute("INSERT OR REPLACE INTO settings VALUES ('editor.soft_wrap', 'unexpected')")
            conn.execute("INSERT OR REPLACE INTO settings VALUES ('editor.completion_auto', 'off')")
        expected = dict(workspace_store.EDITOR_SETTING_DEFAULTS, hover_info=False, completion_auto=False)
        self.assertEqual(self.store.editor_settings(), expected)

    def test_write_lock_timeout_closes_the_connection(self):
        # BEGIN IMMEDIATE raising (a busy timeout under write contention) must
        # not leak the connection, which no caller owns yet.
        self.store.save('investigation', bundle())
        opened = []
        real_connect = self.store._connect

        class Busy:
            def __init__(self, conn):
                self.conn, self.closed = conn, False
                self.isolation_level = None

            def execute(self, sql, *args):
                if sql == 'BEGIN IMMEDIATE':
                    raise sqlite3.OperationalError('database is locked')
                return self.conn.execute(sql, *args)

            def close(self):
                self.closed = True
                self.conn.close()

        def connect():
            wrapped = Busy(real_connect())
            opened.append(wrapped)
            return wrapped

        with patch.object(self.store, '_connect', connect):
            with self.assertRaises(sqlite3.OperationalError):
                self.store._transaction()
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].closed)

    @unittest.skipUnless(os.name == 'posix', 'POSIX storage safety')
    def test_security_symlinks_are_rejected_without_touching_targets(self):
        for suffix in ('directory', '', '-wal', '-shm', '-journal'):
            with self.subTest(suffix=suffix):
                folder = Path(self.temp.name) / ('case' + (suffix or 'db'))
                folder.mkdir()
                path = folder / 'workspace.sqlite3'
                target = Path(self.temp.name) / ('target' + (suffix or 'db'))
                if suffix == 'directory':
                    target.mkdir(mode=0o755)
                    folder.rmdir()
                    folder.symlink_to(target, target_is_directory=True)
                else:
                    target.write_bytes(b'do not change')
                    target.chmod(0o644)
                    Path(str(path) + suffix).symlink_to(target)
                before = target.stat().st_mode
                with patch.object(workspace_store.sqlite3, 'connect') as connect:
                    with self.assertRaises(ValueError):
                        WorkspaceStore(path)._connect()
                    connect.assert_not_called()
                self.assertEqual(target.stat().st_mode, before)
                if suffix != 'directory':
                    self.assertEqual(target.read_bytes(), b'do not change')

    @unittest.skipUnless(os.name == 'posix', 'POSIX storage ownership')
    def test_security_foreign_owner_is_rejected_before_chmod_or_sqlite(self):
        self.store._connect().close()
        real_lstat = os.lstat
        targets = [self.path.parent, self.path] + [Path(str(self.path) + suffix)
                                                  for suffix in ('-wal', '-shm', '-journal')]
        for target in targets[2:]:
            target.write_bytes(b'')
        for target in targets:
            def foreign(path, *args, **kwargs):
                result = real_lstat(path, *args, **kwargs)
                if str(path) == str(target):
                    fields = list(result)
                    fields[4] = os.geteuid() + 1
                    return os.stat_result(fields)
                return result
            with self.subTest(target=target), patch.object(os, 'lstat', side_effect=foreign), \
                    patch.object(workspace_store.sqlite3, 'connect') as connect:
                with self.assertRaisesRegex(ValueError, 'owner|owned'):
                    self.store._connect()
                connect.assert_not_called()

    @unittest.skipUnless(os.name == 'posix', 'POSIX open flags')
    def test_security_database_creation_is_exclusive_and_does_not_follow_links(self):
        real_open = os.open
        with patch.object(workspace_store.os, 'open', wraps=real_open) as opened:
            self.store._connect().close()
        flags = [call[0][1] for call in opened.call_args_list if str(call[0][0]) == str(self.path)]
        self.assertTrue(any(flag & os.O_EXCL and flag & os.O_CREAT for flag in flags))
        self.assertTrue(all(flag & os.O_NOFOLLOW for flag in flags))
        with patch.object(workspace_store.os, 'open', wraps=real_open) as opened:
            self.store._connect().close()
        flags = [call[0][1] for call in opened.call_args_list if str(call[0][0]) == str(self.path)]
        self.assertTrue(any(not flag & os.O_CREAT for flag in flags))
        self.assertTrue(all(flag & os.O_NOFOLLOW for flag in flags))

    def test_security_sqlite_setup_failures_close_the_connection(self):
        from unittest.mock import MagicMock
        for fail_at in range(1, 8):
            conn = MagicMock()
            calls = [0]
            def step(*args):
                calls[0] += 1
                if calls[0] == fail_at:
                    raise sqlite3.OperationalError('setup failed')
                return MagicMock(fetchone=lambda: (1,))
            conn.execute.side_effect = step
            conn.commit.side_effect = step
            with self.subTest(fail_at=fail_at), patch.object(workspace_store.sqlite3, 'connect', return_value=conn):
                with self.assertRaisesRegex(sqlite3.OperationalError, 'setup failed'):
                    self.store._connect()
                conn.close.assert_called_once()

    def test_read_and_delete_do_not_create_storage(self):
        self.assertEqual(self.store.list('investigation'), [])
        self.assertEqual(self.store.list('profile'), [])
        self.store.delete('investigation', 'missing')
        self.assertFalse(self.path.parent.exists())

    def test_save_update_reopen_and_delete(self):
        first = self.store.save('investigation', bundle())
        self.assertTrue(first['id'])
        self.assertTrue(first['updated_at'])
        changed = bundle()
        changed['notes'] = 'New measurement'
        second = self.store.save('investigation', changed, first['id'])
        rows = WorkspaceStore(self.path).list('investigation')
        self.assertEqual(rows, [second])
        self.assertEqual(rows[0]['notes'], 'New measurement')
        if os.name == 'posix':
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        self.store.delete('investigation', first['id'])
        self.assertEqual(self.store.list('investigation'), [])

    @unittest.skipUnless(os.name == 'posix', 'POSIX mode bits')
    def test_every_open_protects_existing_default_and_custom_storage(self):
        with patch.dict(os.environ, {'HOME': self.temp.name, 'USERPROFILE': self.temp.name,
                                     'MYFLAMES_SECRET_BACKEND': 'vault'}):
            for store in (WorkspaceStore(), self.store):
                with self.subTest(path=str(store.path)):
                    store.save('investigation', bundle())
                    for _ in range(2):
                        os.chmod(str(store.path.parent), 0o755)
                        os.chmod(str(store.path), 0o666)
                        store.list('investigation')
                        self.assertEqual(store.path.parent.stat().st_mode & 0o777, 0o700)
                        self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)

    @unittest.skipUnless(os.name == 'posix', 'POSIX mode bits')
    def test_sqlite_sidecars_are_protected_before_open(self):
        with patch.dict(os.environ, {'HOME': self.temp.name, 'USERPROFILE': self.temp.name,
                                     'MYFLAMES_SECRET_BACKEND': 'vault'}):
            self.store.save('investigation', bundle())
            paths = [Path(str(self.path) + suffix) for suffix in ('-wal', '-shm', '-journal')]
            for path in paths:
                path.write_bytes(b'')
                os.chmod(str(path), 0o666)
            connect = sqlite3.connect

            def checked_connect(*args, **kwargs):
                for path in paths:
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                return connect(*args, **kwargs)
            with patch.object(workspace_store.sqlite3, 'connect', side_effect=checked_connect):
                self.store.list('investigation')
            for path in paths:
                if path.exists():
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    @unittest.skipUnless(os.name == 'posix', 'POSIX mode bits')
    def test_live_wal_and_shm_are_protected_without_vault_access(self):
        self.store.save('investigation', bundle())
        conn = sqlite3.connect(str(self.path))
        self.addCleanup(conn.close)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute("INSERT INTO settings VALUES ('wal-test', '1')")
        conn.commit()
        paths = [Path(str(self.path) + suffix) for suffix in ('-wal', '-shm')]
        for path in paths:
            self.assertTrue(path.exists())
            os.chmod(str(path), 0o666)
        self.store.list('investigation')
        for path in paths:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    @unittest.skipUnless(os.name == 'posix', 'POSIX sidecar races')
    def test_concurrent_sidecar_unlink_and_rotation_do_not_fail_status_reads(self):
        import http.client
        import threading
        from myflames.ui import WorkspaceServer

        self.store.save('profile', {'name': 'Primary', 'host': 'db.example', 'user': 'reader'})
        journal = Path(str(self.path) + '-journal')
        real_open = os.open

        server = WorkspaceServer(store_path=self.path)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        # Case 1: SQLite commits and unlinks -journal right after os.open succeeds.
        journal.write_bytes(b'rollback')
        unlinked = []

        def unlink_after_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if str(path) == str(journal) and not unlinked:
                unlinked.append(True)
                journal.unlink()
            return fd

        headers = {
            'Content-Type': 'application/json',
            'X-Myflames-Token': server.token,
            'Origin': server.origin,
            'Cookie': server.cookie_name + '=' + server.session_secret,
        }
        with patch.object(os, 'open', side_effect=unlink_after_open):
            conn = http.client.HTTPConnection(*server.server_address, timeout=10)
            try:
                conn.request('POST', '/api/app/update/status', body='{}', headers=headers)
                response = conn.getresponse()
                status, body = response.status, response.read().decode('utf-8')
            finally:
                conn.close()
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)['schema_version'], 'app-update-status-1.0')
        self.assertEqual(unlinked, [True])

        # Case 2: SQLite unlinks -journal and a new transaction recreates it
        # with a different inode and wide mode right after os.open succeeds.
        journal.write_bytes(b'old-journal')
        rotated = []

        def rotate_after_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if str(path) == str(journal) and not rotated:
                rotated.append(True)
                journal.unlink()
                journal.write_bytes(b'new-journal')
                os.chmod(str(journal), 0o666)
            return fd

        # The replacement is checked again and tightened before SQLite opens
        # the database (SQLite then discards the invalid journal, so the mode
        # is read when sqlite3.connect is called).
        modes, journal_opens = [], []
        real_connect = workspace_store.sqlite3.connect

        def spy_open(path, flags, *args, **kwargs):
            if str(path) == str(journal):
                journal_opens.append(True)
            return rotate_after_open(path, flags, *args, **kwargs)

        def spy_connect(*args, **kwargs):
            if journal.exists():
                modes.append(journal.stat().st_mode & 0o777)
            return real_connect(*args, **kwargs)

        with patch.object(os, 'open', side_effect=spy_open), \
                patch.object(workspace_store.sqlite3, 'connect', side_effect=spy_connect):
            self.assertIs(self.store.app_update_auto(), True)
        self.assertEqual(rotated, [True])
        self.assertGreaterEqual(len(journal_opens), 2)
        self.assertTrue(modes, 'the replacement journal exists when SQLite connects')
        self.assertEqual(modes[0], 0o600)

    @unittest.skipUnless(os.name == 'posix', 'POSIX sidecar races')
    def test_sidecar_replaced_on_every_open_fails_closed(self):
        self.store.save('profile', {'name': 'Primary', 'host': 'db.example', 'user': 'reader'})
        journal = Path(str(self.path) + '-journal')
        journal.write_bytes(b'journal')
        real_open = os.open
        opens = []

        def rotate_always(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if str(path) == str(journal):
                opens.append(True)
                journal.unlink()
                journal.write_bytes(b'journal')
            return fd

        try:
            with patch.object(os, 'open', side_effect=rotate_always), \
                    patch.object(workspace_store.sqlite3, 'connect') as connect:
                with self.assertRaisesRegex(ValueError, 'changed while it was being opened'):
                    self.store._connect()
                connect.assert_not_called()
            self.assertEqual(len(opens), 9)
        finally:
            journal.unlink()

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'FIFOs')
    def test_fifo_sidecar_is_refused_without_blocking(self):
        self.store.save('profile', {'name': 'Primary', 'host': 'db.example', 'user': 'reader'})
        journal = Path(str(self.path) + '-journal')
        os.mkfifo(str(journal))
        try:
            with patch.object(workspace_store.sqlite3, 'connect') as connect:
                with self.assertRaisesRegex(ValueError, 'wrong file type'):
                    self.store._connect()
                connect.assert_not_called()
        finally:
            os.unlink(str(journal))

    @unittest.skipUnless(os.name == 'posix', 'POSIX sidecar security races')
    def test_security_sidecar_swap_to_symlink_or_foreign_owner_is_rejected(self):
        self.store.save('profile', {'name': 'Primary', 'host': 'db.example', 'user': 'reader'})
        journal = Path(str(self.path) + '-journal')
        target = Path(self.temp.name) / 'external-target'
        target.write_bytes(b'keep intact')
        os.chmod(str(target), 0o644)
        real_open = os.open
        real_lstat = os.lstat

        # Abuse 1: symlink swapped in between lstat and open (O_NOFOLLOW).
        journal.write_bytes(b'legit')
        swapped = []

        def swap_before_open(path, flags, *args, **kwargs):
            if str(path) == str(journal) and not swapped:
                swapped.append(True)
                journal.unlink()
                journal.symlink_to(target)
            return real_open(path, flags, *args, **kwargs)

        with patch.object(os, 'open', side_effect=swap_before_open), \
                patch.object(workspace_store.sqlite3, 'connect') as connect:
            with self.assertRaisesRegex(ValueError, 'link|symlink'):
                self.store._connect()
            connect.assert_not_called()
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)
        self.assertEqual(target.read_bytes(), b'keep intact')
        journal.unlink()

        # Abuse 2: symlink swapped in between open and post-open lstat.
        journal.write_bytes(b'legit')
        swapped_after = []

        def swap_after_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if str(path) == str(journal) and not swapped_after:
                swapped_after.append(True)
                journal.unlink()
                journal.symlink_to(target)
            return fd

        with patch.object(os, 'open', side_effect=swap_after_open), \
                patch.object(workspace_store.sqlite3, 'connect') as connect:
            with self.assertRaisesRegex(ValueError, 'link|symlink'):
                self.store._connect()
            connect.assert_not_called()
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)
        self.assertEqual(target.read_bytes(), b'keep intact')
        journal.unlink()

        # Abuse 3: foreign-owned file swapped in between open and post-open lstat.
        journal.write_bytes(b'legit')
        lstat_calls = [0]

        def foreign_after_open(path, *args, **kwargs):
            result = real_lstat(path, *args, **kwargs)
            if str(path) == str(journal):
                lstat_calls[0] += 1
                if lstat_calls[0] >= 2:
                    fields = list(result)
                    fields[4] = os.geteuid() + 1
                    return os.stat_result(fields)
            return result

        with patch.object(os, 'lstat', side_effect=foreign_after_open), \
                patch.object(workspace_store.sqlite3, 'connect') as connect:
            with self.assertRaisesRegex(ValueError, 'owner|owned'):
                self.store._connect()
            connect.assert_not_called()

    @unittest.skipUnless(os.name == 'posix', 'POSIX mode bits')
    def test_permission_failure_prevents_opening_database(self):
        self.store.save('investigation', bundle())
        os.chmod(str(self.path.parent), 0o755)
        with patch.object(workspace_store.os, 'fchmod', side_effect=PermissionError('cannot protect')), \
                patch.object(workspace_store.sqlite3, 'connect') as connect:
            with self.assertRaisesRegex(PermissionError, 'cannot protect'):
                self.store.list('investigation')
        connect.assert_not_called()

    def test_windows_sidecar_protection_is_a_noop(self):
        journal = Path(str(self.path) + '-journal')  # built before os.name changes
        with patch.object(workspace_store.os, 'name', 'nt'), patch.object(workspace_store.os, 'chmod') as chmod, \
                patch.object(workspace_store.os, 'open', side_effect=AssertionError('sidecar open on Windows')), \
                patch.object(workspace_store.os, 'lstat', side_effect=AssertionError('permission check on Windows')):
            workspace_store._protect_sidecar(journal, 0o600)
        chmod.assert_not_called()

    @unittest.skipUnless(os.name == 'posix', 'POSIX sidecar refusals')
    def test_refused_sidecar_is_never_retried_even_if_it_then_vanishes(self):
        self.store.save('profile', {'name': 'Primary', 'host': 'db.example', 'user': 'reader'})
        journal = Path(str(self.path) + '-journal')
        target = Path(self.temp.name) / 'elsewhere'
        target.write_bytes(b'keep')
        journal.symlink_to(target)
        real_lstat = os.lstat
        calls = []

        def vanish_after_refusal(path, *args, **kwargs):
            result = real_lstat(path, *args, **kwargs)
            if str(path) == str(journal):
                calls.append(True)
                if len(calls) == 1:
                    journal.unlink()
            return result

        with patch.object(os, 'lstat', side_effect=vanish_after_refusal):
            with self.assertRaisesRegex(ValueError, 'symbolic link'):
                workspace_store._protect_sidecar(journal, 0o600)
        self.assertEqual(len(calls), 1)

        # Refused at the second lstat (a link swapped in after the open), and
        # gone right after that refusal.
        journal.write_bytes(b'journal')
        real_open = os.open
        swapped, seen_link = [], []

        def swap_after_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if str(path) == str(journal) and not swapped:
                swapped.append(True)
                journal.unlink()
                journal.symlink_to(target)
            return fd

        def vanish_after_link(path, *args, **kwargs):
            result = real_lstat(path, *args, **kwargs)
            if str(path) == str(journal) and stat.S_ISLNK(result.st_mode) and not seen_link:
                seen_link.append(True)
                journal.unlink()
            return result

        with patch.object(os, 'open', side_effect=swap_after_open), \
                patch.object(os, 'lstat', side_effect=vanish_after_link):
            with self.assertRaisesRegex(ValueError, 'symbolic link'):
                workspace_store._protect_sidecar(journal, 0o600)
        self.assertEqual((swapped, seen_link), ([True], [True]))

        # Refused at the open (O_NOFOLLOW on a link swapped in after the first
        # lstat), and gone before anything could check again.
        journal.write_bytes(b'journal')

        def link_then_vanish(path, flags, *args, **kwargs):
            if str(path) == str(journal):
                journal.unlink()
                journal.symlink_to(target)
                journal.unlink()
                raise OSError(errno.ELOOP, 'Too many levels of symbolic links', str(path))
            return real_open(path, flags, *args, **kwargs)

        with patch.object(os, 'open', side_effect=link_then_vanish):
            with self.assertRaisesRegex(ValueError, 'symbolic link'):
                workspace_store._protect_sidecar(journal, 0o600)
        self.assertEqual(target.read_bytes(), b'keep')

    def test_record_kind_isolation(self):
        saved = self.store.save('investigation', bundle(), "id'; DROP TABLE records; --")
        self.store.delete('profile', saved['id'])
        self.assertEqual(len(self.store.list('investigation')), 1)
        self.assertEqual(self.store.list('profile'), [])
        with self.assertRaisesRegex(ValueError, 'type'):
            self.store.save('profile', {'host': 'localhost'}, saved['id'])
        with self.assertRaisesRegex(ValueError, 'Unknown'):
            self.store.save('unknown', {})

    def test_connections_close_after_read_write_and_delete(self):
        connections = []
        connect = sqlite3.connect
        def tracking_connect(*args, **kwargs):
            connection = connect(*args, **kwargs)
            connections.append(connection)
            return connection
        with patch('myflames.workspace_store.sqlite3.connect', side_effect=tracking_connect):
            saved = self.store.save('investigation', bundle())
            self.store.list('investigation')
            self.store.delete('investigation', saved['id'])
        self.assertEqual(len(connections), 3)
        for connection in connections:
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute('SELECT 1')

    def test_profiles_normalize_and_never_persist_password(self):
        # The value must not collide with field names such as secret_backend.
        saved = self.store.save('profile', {'name': 'Local', 'host': 'localhost',
            'port': '3307', 'user': 'reader', 'password': 'hunter2-for-test',
            'ssl_mode': 'REQUIRED', 'arbitrary': {'password': 'hunter2-for-test'}})
        self.assertEqual(saved['port'], 3307)
        self.assertEqual(saved['ssl_mode'], 'REQUIRED')
        self.assertNotIn('password', saved)
        self.assertNotIn('arbitrary', saved)
        self.assertNotIn(b'hunter2-for-test', self.path.read_bytes())
        self.assertFalse(saved['has_saved_password'])
        self.assertEqual(self.store.list('profile'), [saved])
        default = self.store.save('profile', {})
        self.assertEqual(default['host'], '127.0.0.1')
        self.assertEqual(default['port'], 3306)

    def test_bad_profile_does_not_create_database(self):
        for value in ({'port': 70000}, {'host': 'local\npassword=evil'},
                      {'ssl_mode': 'anything'}, {'name': {'password': 'secret'}}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.save('profile', value)
        self.assertFalse(self.path.exists())

    def test_bundle_validates_without_mutating_and_excludes_request_credentials(self):
        value = bundle()
        value['password'] = 'secret'
        value['connection'] = {'password': 'secret'}
        value['plans'][0]['password'] = 'secret'
        value['plans'][0]['capture'] = {'mode': 'analyze', 'engine': 'mysql',
            'conditions': 'Warm cache', 'password': 'secret', 'connection': {'password': 'secret'}}
        original = copy.deepcopy(value)
        result = validate_bundle(value)
        self.assertEqual(value, original)
        self.assertNotIn('secret', json.dumps(result))
        capture = result['plans'][0]['capture']
        self.assertEqual(capture['mode'], 'analyze')
        self.assertEqual(capture['engine'], 'mysql')
        self.assertEqual(capture['conditions'], 'Warm cache')
        self.assertEqual(capture['runs'], [])
        self.assertEqual(capture['warnings'], [])
        self.assertEqual(capture['measurements']['count'], 0)
        self.assertEqual(result['baseline_id'], 'base')

    def test_malformed_bundles_and_dangling_baseline_rejected(self):
        values = [None, [], {}, {'schema_version': 'future', 'plans': []}]
        for updates in ({'plans': None}, {'plans': [{}]}, {'tags': None}, {'tags': 'one'},
                        {'tags': [1]}, {'baseline_id': 'missing'}, {'plans': bundle()['plans'] * 31}):
            value = bundle()
            value.update(updates)
            values.append(value)
        for value in values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_bundle(value)

    def test_plan_ids_remain_unique_and_are_never_truncated(self):
        for plan_id in ('', 5, 'x' * 201):
            value = bundle()
            value['plans'][0]['id'] = plan_id
            with self.subTest(plan_id=plan_id), self.assertRaises(ValueError):
                validate_bundle(value)
        value = bundle()
        value['plans'].append(dict(value['plans'][0]))
        with self.assertRaises(ValueError):
            validate_bundle(value)

    def test_raw_plan_validation_reused(self):
        for raw in ('{}', '[]', 'not json', '{"operation":"Scan","actual_rows":NaN}'):
            value = bundle()
            value['plans'][0]['raw'] = raw
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                validate_bundle(value)

    def test_bundle_size_and_nonfinite_capture_are_bounded(self):
        value = bundle()
        raw = json.loads(PLAN)
        raw['metadata_padding'] = 'x' * 400000
        value['plans'] = [{'id': str(i), 'raw': json.dumps(raw)} for i in range(30)]
        value['baseline_id'] = '0'
        with self.assertRaisesRegex(ValueError, '10 MiB'):
            validate_bundle(value)
        value = bundle()
        value['plans'][0]['capture'] = {'runs': [{'total_time_ms': float('nan')}]}
        with self.assertRaises(ValueError):
            validate_bundle(value)

    def test_saved_capture_defaults_survive_round_trip(self):
        value = bundle()
        value['plans'][0]['capture'] = {'mode': 'analyze'}
        saved = self.store.save('investigation', value)
        loaded = self.store.list('investigation')[0]
        self.assertEqual(saved, loaded)
        self.assertEqual(loaded['plans'][0]['capture']['runs'], [])
        self.assertEqual(loaded['plans'][0]['capture']['measurements']['count'], 0)

    def test_bad_capture_is_rejected_before_creating_storage(self):
        for capture in ([], {'runs': 'wrong'}, {'runs': [{'total_time_ms': float('inf')}]},
                        {'runs': [{'plan': '{}'}]}, {'warnings': [{}]}):
            value = bundle()
            value['plans'][0]['capture'] = capture
            with self.subTest(capture=capture), self.assertRaises(ValueError):
                self.store.save('investigation', value)
        self.assertFalse(self.path.exists())

    def test_save_and_delete_connection_group(self):
        # Deleting a group before storage exists validates the name and does not create the database.
        with self.assertRaises(ValueError):
            self.store.delete_connection_group('')
        empty_del = self.store.delete_connection_group('nonexistent')
        self.assertEqual(empty_del['groups'], [])
        self.assertEqual(empty_del['profiles'], [])
        self.assertFalse(self.path.exists())

        p1 = self.store.save('profile', {'name': 'db-1', 'host': 'db1.example', 'user': 'dba'}, 'p1',
                             password='pw-1', remember=True)
        p2 = self.store.save('profile', {'name': 'db-2', 'host': 'db2.example', 'user': 'dba'}, 'p2',
                             password='pw-2', remember=True)
        p3 = self.store.save('profile', {'name': 'db-3', 'host': 'db3.example', 'user': 'dba'}, 'p3',
                             password='pw-3', remember=True)
        inv = self.store.save('investigation', bundle(), 'inv-1')

        saved = self.store.save_connection_group('  prod-eu  ', ['p1', 'p2'])
        self.assertEqual(saved['name'], 'prod-eu')
        self.assertEqual([g['name'] for g in saved['groups']], ['prod-eu'])
        self.assertEqual(saved['groups'][0]['profile_ids'], ['p1', 'p2'])

        # Rename prod-eu -> prod-global while adding p3 and removing p2.
        renamed = self.store.save_connection_group('prod-global', ['p1', 'p3'], previous_name='prod-eu')
        self.assertEqual(renamed['name'], 'prod-global')
        self.assertEqual([g['name'] for g in renamed['groups']], ['prod-global'])
        self.assertEqual(renamed['groups'][0]['profile_ids'], ['p1', 'p3'])
        self.assertEqual(self.store.get('profile', 'p2')['group'], '')

        # Non-profile record ID is refused atomically.
        with self.assertRaises(ValueError):
            self.store.save_connection_group('prod-global', ['p1', inv['id']], previous_name='prod-global')
        self.assertEqual({p['id'] for p in self.store.list('profile') if p['group'] == 'prod-global'}, {'p1', 'p3'})

        # Delete group keeps all profiles and their saved passwords.
        deleted = self.store.delete_connection_group('prod-global')
        self.assertTrue(deleted['deleted'])
        self.assertEqual(deleted['groups'], [])
        for pid, host, pw in (('p1', 'db1.example', 'pw-1'),
                              ('p2', 'db2.example', 'pw-2'),
                              ('p3', 'db3.example', 'pw-3')):
            prof = self.store.get('profile', pid)
            self.assertEqual(prof['group'], '')
            self.assertTrue(prof['has_saved_password'])
            filled = self.store.connection_with_saved_password({'profile_id': pid, 'host': host, 'port': 3306, 'user': 'dba'})
            self.assertEqual(filled['password'], pw)

    def test_typed_password_still_checks_group_membership(self):
        # A request that types the password is checked against the group too:
        # consent is the store, not the credential's origin.
        self.store.save('profile', {'name': 'db-1', 'host': 'db1.example', 'user': 'dba', 'group': 'G'}, 'p1',
                        password='pw-1', remember=True)
        request = {'profile_id': 'p1', 'host': 'db1.example', 'port': 3306, 'user': 'dba', 'group_name': 'G'}
        filled = self.store.connection_with_saved_password(dict(request, password='typed-pw'))
        self.assertEqual(filled['password'], 'typed-pw')
        self.assertEqual(self.store.connection_with_saved_password(dict(request))['password'], 'pw-1')
        # A member that left the group is refused with or without a typed
        # password, and so is a deleted profile.
        self.store.assign_profile_group(['p1'], 'H')
        for value in (dict(request, password='typed-pw'), dict(request)):
            with self.assertRaises(ValueError):
                self.store.connection_with_saved_password(value)
        self.store.delete('profile', 'p1')
        for value in (dict(request, password='typed-pw'), dict(request)):
            with self.assertRaises(ValueError):
                self.store.connection_with_saved_password(value)


class TestGaleraNodeStore(unittest.TestCase):
    """Node access is local evidence bound to one current saved profile."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myflames-galera-store-')
        self.addCleanup(self.temp.cleanup)
        patcher = patch.dict(os.environ, {'HOME': self.temp.name, 'USERPROFILE': self.temp.name,
                                         'MYFLAMES_SECRET_BACKEND': 'vault'})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = Path(self.temp.name) / 'private' / 'workspace.sqlite3'
        self.store = WorkspaceStore(self.path)

    def profile(self, key='p1', group='cluster', **changes):
        value = dict(name=key, host=key + '.example', user='reader', group=group)
        value.update(changes)
        return self.store.save('profile', value, key)

    @staticmethod
    def installation():
        return {'kind': 'systemd', 'unit': 'mariadb.service', 'os_user': 'mysql',
                'datadir': '/var/lib/mysql', 'state_dir': '/srv/provider',
                'config': {'wsrep_cluster_address': 'gcomm://db-1,db-2',
                           'wsrep_new_cluster': False, 'pc.ignore_sb': False,
                           'pc.ignore_quorum': False, 'defaults_file': '/etc/mysql.cnf',
                           'bootstrap_matches': True}}

    def value(self, **changes):
        result = {'ssh_connection_id': None, 'sftp_state_dir': '/data', 'sudo': False,
                  'install': self.installation(),
                  'install_provenance': {'state_dir': 'sql', 'at': '2026-11-29T00:00:00Z',
                                         'gcomm_uuid': '11111111-1111-1111-1111-111111111111'}}
        result.update(changes)
        return result

    def test_absent_node_reads_and_delete_never_create_storage(self):
        self.assertIsNone(self.store.galera_node_get('p1'))
        self.assertIsNone(self.store.galera_node_effective('p1'))
        self.assertEqual(self.store.galera_nodes_by_ssh_connection('a' * 32), [])
        self.assertTrue(self.store.galera_node_delete('p1')['deleted'])
        self.assertFalse(self.path.exists())
        self.assertFalse(self.path.parent.exists())

    def test_node_defaults_are_bound_without_overwriting_profile_or_opening_connections(self):
        from myflames import connector, sftp, ssh_connections
        profile = self.profile()
        with patch.object(sftp, 'SftpSession') as sftp_open, \
                patch.object(ssh_connections, 'open_session') as ssh_open, \
                patch.object(connector, 'MySQLConnection') as database_open, \
                patch.object(secret_store, 'get_secret') as secret_read:
            saved = self.store.galera_node_save('p1', {})
            self.assertEqual(self.store.galera_node_get('p1'), saved)
            self.assertEqual(self.store.galera_node_effective('p1'), saved)
            for factory in (sftp_open, ssh_open, database_open, secret_read):
                factory.assert_not_called()
        self.assertEqual(saved['profile_id'], 'p1')
        self.assertIsNone(saved['ssh_connection_id'])
        self.assertIsNone(saved['sftp_state_dir'])
        self.assertIs(saved['sudo'], False)
        self.assertIsNone(saved['install'])
        self.assertEqual(saved['install_provenance'], {})
        self.assertEqual(saved['revision'], 1)
        self.assertEqual(saved['bound'], {
            'endpoint_fingerprint': workspace_store._endpoint_fingerprint(profile),
            'group': profile['group'], 'group_generation': profile['group_generation']})
        self.assertEqual(self.store.get('profile', 'p1'), profile)
        self.assertEqual(len(self.store.list('galera_node')), 1)

    def test_node_round_trip_has_no_mutable_aliases_and_bumps_revision(self):
        self.profile()
        value = self.value()
        before = copy.deepcopy(value)
        saved = self.store.galera_node_save('p1', value)
        self.assertEqual(value, before)
        self.assertEqual(saved['install'], before['install'])
        self.assertEqual(WorkspaceStore(self.path).galera_node_get('p1'), saved)
        value['install']['config']['defaults_file'] = '/changed-input'
        saved['install']['config']['defaults_file'] = '/changed-result'
        saved['bound']['group'] = 'changed-result'
        current = self.store.galera_node_get('p1')
        self.assertEqual(current['install'], before['install'])
        self.assertEqual(current['bound']['group'], 'cluster')
        replaced = self.store.galera_node_save('p1', dict(current, sudo=True))
        self.assertIs(replaced['sudo'], True)
        self.assertEqual(replaced['revision'], current['revision'] + 1)
        with self.assertRaises(ValueError):
            self.store.galera_node_save('p1', current)
        self.assertEqual(self.store.galera_node_get('p1'), replaced)

    def test_null_systemd_helper_phases_match_the_recovery_schema(self):
        # Install validation accepts a systemd helper phase recorded without
        # facts as null; the published recovery response schema must accept
        # the same shape.
        from test_chart_data import validate
        root = Path(__file__).resolve().parent.parent
        schema = json.loads((root / 'docs/schemas/galera-recovery-1.0.json').read_text(encoding='utf-8'))
        install = workspace_store._galera_installation({
            'kind': 'systemd', 'unit': 'mariadb.service', 'os_user': 'mysql',
            'datadir': '/var/lib/mysql', 'state_dir': '/srv/provider',
            'config': {'systemd_helpers': {'unit': 'mariadb.service',
                                           'pre_start': None, 'recovery': None}}})
        install['provenance'] = {'at': '2026-11-29T00:00:00Z', 'gcomm_uuid': None}
        evidence = {'source': 'sql', 'state_uuid': None, 'seqno': None, 'conf_id': None,
                    'safe_to_bootstrap': None, 'cluster_status': None, 'local_state': None,
                    'gcomm_uuid': None, 'view': None, 'read_on': None,
                    'collected_at': '2026-11-29T00:00:00Z'}
        node = {'node': 'db-1', 'profile_id': 'p1', 'name': 'db-1', 'ssh_connection_id': None,
                'sftp_state_dir': '/data', 'sudo': False, 'revision': 1, 'ssh': 'none',
                'ssh_reason': None, 'limits': [], 'sql': 'read', 'sql_reason': None,
                'running': None, 'running_source': None, 'evidence': evidence,
                'install': install, 'verdict': 'unknown', 'why': '', 'needs': []}
        report = {'schema': 'galera-recovery-1.0', 'session': 's1', 'expires_in': 600,
                  'group_name': 'cluster', 'collected_at': '2026-11-29T00:00:00Z', 'mode': 'show',
                  'inventory_complete': True, 'acknowledged': False, 'nodes': [node],
                  'plan': {'decision': 'refuse', 'recommended': None, 'reasons': []}}
        validate(report, schema)
        # A recorded phase with explicit facts still matches exactly one branch.
        facts = {'datadir': '/var/lib/mysql', 'state_dir': '/srv/provider', 'os_user': 'mysql'}
        install['config']['systemd_helpers'] = {'unit': 'mariadb.service',
                                                'pre_start': dict(facts), 'recovery': dict(facts)}
        validate(report, schema)

    def test_node_delete_recreate_keeps_revision_monotonic(self):
        self.profile()
        first = self.store.galera_node_save('p1', self.value())
        removed = self.store.galera_node_delete('p1')
        self.assertTrue(removed['deleted'])
        self.assertGreater(removed['revision'], first['revision'])
        self.assertIsNone(self.store.galera_node_get('p1'))
        self.assertIsNone(self.store.galera_node_effective('p1'))
        again = WorkspaceStore(self.path).galera_node_save('p1', {})
        self.assertGreater(again['revision'], removed['revision'])
        with self.assertRaises(ValueError):
            self.store.galera_node_save('p1', first)

    def test_node_validation_is_atomic_for_every_access_and_binding_field(self):
        profile = self.profile()
        saved = self.store.galera_node_save('p1', self.value())
        bad_values = [None, [], 'node', {'unknown': True}, {'password': 'never-save-me'},
                      {'profile_id': 'p2'}, {'profile_id': None}, {'profile_id': True},
                      {'ssh_connection_id': ''}, {'ssh_connection_id': 'missing'},
                      {'ssh_connection_id': 'f' * 32}, {'ssh_connection_id': []},
                      {'ssh_connection_id': True}, {'sudo': 0}, {'sudo': 'false'},
                      {'sudo': None}, {'sudo': []}, {'revision': True}, {'revision': -1},
                      {'revision': 1.0}, {'revision': '1'}, {'revision': 999},
                      {'bound': None}, {'bound': []}, {'bound': {}},
                      {'bound': dict(saved['bound'], unknown='value')},
                      {'bound': dict(saved['bound'], endpoint_fingerprint='f' * 24)},
                      {'bound': dict(saved['bound'], group='another')},
                      {'bound': dict(saved['bound'], group_generation='f' * 32)}]
        for path in ('', 'relative', '../data', '/data/../secret', '/a..b', '/space here',
                     '/data\n', '/nul\x00', '/a\\b', '/é', '/' + 'x' * 4096, 42, []):
            bad_values.append({'sftp_state_dir': path})
        for value in bad_values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.galera_node_save('p1', value)
            self.assertEqual(self.store.galera_node_get('p1'), saved)
            self.assertEqual(self.store.get('profile', 'p1'), profile)

    def test_node_installation_validation_checks_nested_fields(self):
        self.profile()
        saved = self.store.galera_node_save('p1', self.value())
        invalid_installs = [True, [], {}, {'kind': 'other'},
                            dict(self.installation(), secret='never-save-me')]
        for field, bad in (('kind', 1), ('unit', 'mariadb.service;touch-pwned'),
                           ('unit', '*.service'), ('unit', True),
                           ('os_user', 'root user'), ('os_user', '-root'),
                           ('os_user', 123), ('datadir', 'relative'),
                           ('datadir', '/data/../other'), ('state_dir', '/data\n'),
                           ('state_dir', True), ('config', [])):
            invalid_installs.append(dict(self.installation(), **{field: bad}))
        for field, bad in (('defaults_file', '/etc/../secret'), ('defaults_file', []),
                           ('bootstrap_unit', 'mysql@*.service'),
                           ('wsrep_cluster_address', 123), ('wsrep_cluster_address', 'gcomm://db\n'),
                           ('wsrep_new_cluster', 'false'), ('pc.ignore_sb', 0),
                           ('pc.ignore_quorum', 'OFF'), ('bootstrap_matches', 1),
                           ('bootstrap_enabled', 'no'), ('systemd_helpers', []),
                           ('password', 'never-save-me')):
            inst = self.installation()
            inst['config'][field] = bad
            invalid_installs.append(inst)
        for install in invalid_installs:
            with self.subTest(install=install), self.assertRaises(ValueError):
                self.store.galera_node_save('p1', self.value(install=install))
            self.assertEqual(self.store.galera_node_get('p1'), saved)

    def test_node_startup_facts_round_trip_with_provenance(self):
        self.profile()
        addresses = ('gcomm://db-1', 'gcomm://db-1.example,db_2.example',
                     'gcomm://192.0.2.1:1,198.51.100.2:65535',
                     'gcomm://[2001:db8::1],db-2:4567',
                     'gcomm://[::1]:4567,[::ffff:192.0.2.1]:65535')
        # True is a valid reported fact even though the planner refuses a
        # normal start with a persistent bootstrap option.
        for address in addresses:
            for new_cluster in (False, True):
                for source in ('sql', 'user'):
                    with self.subTest(address=address, new_cluster=new_cluster, source=source):
                        install = self.installation()
                        install['config'].update(wsrep_cluster_address=address,
                                                 wsrep_new_cluster=new_cluster)
                        provenance = dict(self.value()['install_provenance'])
                        provenance.update({'config.wsrep_cluster_address': source,
                                           'config.wsrep_new_cluster': source})
                        saved = self.store.galera_node_save('p1', self.value(
                            install=install, install_provenance=provenance))
                        reopened = WorkspaceStore(self.path).galera_node_effective('p1')
                        self.assertEqual(reopened, saved)
                        self.assertEqual(reopened['install'], install)
                        self.assertEqual(reopened['install_provenance'], provenance)
                        self.assertIs(reopened['install']['config']['wsrep_new_cluster'], new_cluster)

    def test_node_startup_facts_preserve_null_and_absent_unknowns(self):
        self.profile()
        fields = ('wsrep_new_cluster', 'wsrep_cluster_address')
        for absent in (False, True):
            with self.subTest(absent=absent):
                install = self.installation()
                for field in fields:
                    if absent:
                        install['config'].pop(field)
                    else:
                        install['config'][field] = None
                saved = self.store.galera_node_save('p1', self.value(install=install))
                reopened = WorkspaceStore(self.path).galera_node_effective('p1')
                self.assertEqual(reopened, saved)
                self.assertEqual(reopened['install'], install)
                for field in fields:
                    if absent:
                        self.assertNotIn(field, reopened['install']['config'])
                    else:
                        self.assertIsNone(reopened['install']['config'][field])

    def test_node_cluster_address_rejects_invalid_peer_lists_atomically(self):
        profile = self.profile()
        saved = self.store.galera_node_save('p1', self.value())
        invalid = ('', 'db-1', 'tcp://db-1', 'GCOMM://db-1', 'gcomm://',
                   'gcomm://,db-1', 'gcomm://db-1,', 'gcomm://db-1,,db-2',
                   'gcomm://0.0.0.0', 'gcomm://db-1,0.0.0.0:4567',
                   'gcomm://[::]', 'gcomm://[0:0:0:0:0:0:0:0]:4567',
                   'gcomm://*', 'gcomm://0', 'gcomm://999.1.2.3', 'gcomm://192.0.2',
                   'gcomm://192.000.2.1', 'gcomm://[2001:db8:::1]', 'gcomm://[1:2]',
                   'gcomm://[::gg]', 'gcomm://[2001:db8::1%eth0]', 'gcomm://2001:db8::1',
                   'gcomm://db-1:0', 'gcomm://db-1:65536', 'gcomm://db-1:100000',
                   'gcomm://db-1:-1', 'gcomm://db-1:port', 'gcomm://db-1:',
                   'gcomm://db-1?pc.wait_prim=no', 'gcomm://db-1?',
                   'gcomm://user@db-1', 'gcomm://db-1/path', 'gcomm://db-1#fragment',
                   'gcomm://db-1, db-2', ' gcomm://db-1', 'gcomm://db-1 ',
                   'gcomm://db-1\t', 'gcomm://db-1\n', 'gcomm://db-1\x00',
                   'gcomm://' + 'x' * 4089, True, 1, [], {})
        # Address validation must not stop at an independently unsafe
        # wsrep_new_cluster value and accidentally accept malformed peers.
        for new_cluster in (False, True):
            for address in invalid:
                with self.subTest(address=address, new_cluster=new_cluster):
                    install = self.installation()
                    install['config'].update(wsrep_cluster_address=address,
                                             wsrep_new_cluster=new_cluster)
                    with self.assertRaises(ValueError):
                        self.store.galera_node_save('p1', self.value(install=install))
                    self.assertEqual(self.store.galera_node_get('p1'), saved)
                    self.assertEqual(self.store.get('profile', 'p1'), profile)

    def test_node_bootstrap_flag_rejects_non_boolean_values_atomically(self):
        self.profile()
        saved = self.store.galera_node_save('p1', self.value())
        for flag in (0, 1, -1, 0.0, 1.0, 'true', 'false', 'ON', 'OFF', '', [], {}):
            with self.subTest(flag=flag):
                install = self.installation()
                install['config']['wsrep_new_cluster'] = flag
                with self.assertRaises(ValueError):
                    self.store.galera_node_save('p1', self.value(install=install))
                self.assertEqual(self.store.galera_node_get('p1'), saved)

    def test_node_provenance_is_bounded_typed_and_credentials_free(self):
        self.profile()
        saved = self.store.galera_node_save('p1', self.value())
        provenance = self.value()['install_provenance']
        invalid = [None, [], 'sql', {'state_dir': 'shell'},
                   dict(provenance, state_dir=True), dict(provenance, at=1),
                   dict(provenance, at='not-a-time'), dict(provenance, at='x' * 1000),
                   dict(provenance, gcomm_uuid='not-a-uuid'),
                   dict(provenance, gcomm_uuid=True),
                   dict(provenance, password='never-save-me')]
        invalid.extend(dict(provenance, sql_at=bad) for bad in
                       (None, 1, True, [], 'not-a-time', '2026-11-29T00:00:00', 'x' * 65))
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.galera_node_save('p1', self.value(install_provenance=value))
            self.assertEqual(self.store.galera_node_get('p1'), saved)
        manual = self.value(install_provenance=dict(provenance, state_dir='user', gcomm_uuid=None))
        result = self.store.galera_node_save('p1', manual)
        self.assertEqual(result['install_provenance'], manual['install_provenance'])
        dated = self.value(install_provenance=dict(provenance, at='2026-11-30T01:02:03Z',
                                                  sql_at='2026-11-29T00:00:00Z'))
        result = self.store.galera_node_save('p1', dated)
        self.assertEqual(WorkspaceStore(self.path).galera_node_effective('p1')['install_provenance'],
                         dated['install_provenance'])

    def test_node_install_identity_round_trips_with_sql_and_user_provenance(self):
        self.profile()
        for engine, product, version in (('mariadb', 'galera', '11.8.3-MariaDB'),
                                         ('mysql', 'pxc', '8.4.6-6'),
                                         ('mysql', 'galera', '8.0.42')):
            for source in ('sql', 'user'):
                with self.subTest(engine=engine, product=product, source=source):
                    install = dict(self.installation(), engine=engine, product=product, version=version)
                    provenance = dict(self.value()['install_provenance'], engine=source,
                                      product=source, version=source)
                    saved = self.store.galera_node_save('p1', self.value(
                        install=install, install_provenance=provenance))
                    reopened = WorkspaceStore(self.path).galera_node_effective('p1')
                    self.assertEqual(reopened, saved)
                    self.assertEqual(reopened['install'], install)
                    self.assertEqual(reopened['install_provenance'], provenance)

    def test_node_install_identity_rejects_unknown_pairs_and_unbounded_version(self):
        self.profile()
        saved = self.store.galera_node_save('p1', self.value())
        invalid = [{'engine': 'postgres', 'product': 'galera'},
                   {'engine': 'mariadb', 'product': 'pxc'},
                   {'engine': 'mysql', 'product': 'unrecognized'},
                   {'engine': True, 'product': 'galera'},
                   {'engine': 'mariadb', 'product': []},
                   {'engine': 'mariadb'}, {'product': 'galera'}]
        invalid.extend({'engine': 'mariadb', 'product': 'galera', 'version': value}
                       for value in ('', 'x' * 129, '11.8\n', '11.8\x00', 11.8, [], True))
        for fields in invalid:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.store.galera_node_save('p1', self.value(install=dict(self.installation(), **fields)))
            self.assertEqual(self.store.galera_node_get('p1'), saved)

    def test_node_requires_current_group_member_and_valid_generation(self):
        with self.assertRaises(ValueError):
            self.store.galera_node_save('missing', {})
        self.profile(group='')
        with self.assertRaises(ValueError):
            self.store.galera_node_save('p1', {})
        self.store.assign_profile_group(['p1'], 'cluster')
        for generation in (None, True, '', 'bad-generation'):
            with contextlib.closing(self.store._connect()) as conn, conn:
                row = conn.execute("SELECT payload FROM records WHERE kind='profile' AND id='p1'").fetchone()
                payload = json.loads(row[0])
                payload['group_generation'] = generation
                conn.execute("UPDATE records SET payload=? WHERE kind='profile' AND id='p1'",
                             (json.dumps(payload),))
            with self.subTest(generation=generation), self.assertRaises(ValueError):
                self.store.galera_node_save('p1', {})

    def test_node_group_move_and_group_recreation_invalidate_effective_record(self):
        self.profile()
        original = self.store.galera_node_save('p1', self.value())
        self.store.assign_profile_group(['p1'], 'other')
        self.assertIsNone(self.store.galera_node_effective('p1'))
        self.assertEqual(self.store.galera_node_get('p1'), original)
        self.store.assign_profile_group(['p1'], 'cluster')
        current = self.store.get('profile', 'p1')
        self.assertNotEqual(current['group_generation'], original['bound']['group_generation'])
        self.assertIsNone(self.store.galera_node_effective('p1'))
        with self.assertRaises(ValueError):
            self.store.galera_node_save('p1', original)
        rebound = self.store.galera_node_save('p1', self.value())
        self.assertEqual(self.store.galera_node_effective('p1'), rebound)
        self.assertEqual(rebound['bound']['group_generation'], current['group_generation'])

    def test_node_endpoint_edit_or_profile_delete_invalidates_effective_record(self):
        self.profile()
        original = self.store.galera_node_save('p1', self.value())
        self.profile(name='Renamed')
        self.assertEqual(self.store.galera_node_effective('p1'), original)
        self.profile(host='another.example')
        self.assertIsNone(self.store.galera_node_effective('p1'))
        self.assertEqual(self.store.galera_node_get('p1'), original)
        self.store.delete('profile', 'p1')
        self.assertIsNone(self.store.galera_node_effective('p1'))
        self.assertIsNone(self.store.galera_node_get('p1'))

    def test_deleted_profile_cannot_restore_node_access_in_the_same_group(self):
        from myflames import connector, sftp, ssh_connections
        first_profile = self.profile()
        self.profile('p2')  # Keep the existing group incarnation alive.
        neighbor = self.store.galera_node_save('p2', self.value())
        ssh = ssh_connections.save(self.store, {'connection': {
            'name': 'Node host', 'host': 'ssh.example', 'user': 'operator', 'auth': 'agent'}})['connection']
        first = self.store.galera_node_save('p1', self.value(
            ssh_connection_id=ssh['id'], sudo=True))
        with patch.object(sftp, 'SftpSession') as sftp_open, \
                patch.object(ssh_connections, 'open_session') as ssh_open, \
                patch.object(connector, 'MySQLConnection') as database_open, \
                patch.object(secret_store, 'get_secret') as secret_read:
            self.assertTrue(self.store.delete('profile', 'p1')['deleted'])
            reopened = WorkspaceStore(self.path)
            self.assertIsNone(reopened.get('profile', 'p1'))
            self.assertIsNone(reopened.galera_node_get('p1'))
            self.assertIsNone(reopened.galera_node_effective('p1'))
            recreated = self.profile()
            self.assertEqual(recreated['group_generation'], first_profile['group_generation'])
            self.assertIsNone(reopened.galera_node_effective('p1'))
            with self.assertRaisesRegex(ValueError, 'changed'):
                reopened.galera_node_save('p1', first)
            fresh = reopened.galera_node_save('p1', {})
            self.assertGreater(fresh['revision'], first['revision'])
            self.assertIsNone(fresh['ssh_connection_id'])
            self.assertFalse(fresh['sudo'])
            self.assertIsNone(fresh['install'])
            self.assertEqual(fresh['install_provenance'], {})
            self.assertEqual(reopened.galera_node_effective('p2'), neighbor)
            self.assertIsNotNone(reopened.get('ssh_connection', ssh['id']))
            for factory in (sftp_open, ssh_open, database_open, secret_read):
                factory.assert_not_called()

    def test_profile_and_node_deletion_share_one_transaction(self):
        self.profile()
        original = self.store.galera_node_save('p1', self.value(sudo=True))
        remove = self.store._remove_galera_node

        def fail_after_node_delete(conn, key):
            remove(conn, key)
            raise RuntimeError('cannot finish transaction')

        with patch.object(self.store, '_remove_galera_node', side_effect=fail_after_node_delete), \
                self.assertRaisesRegex(RuntimeError, 'cannot finish'):
            self.store.delete('profile', 'p1')
        self.assertIsNotNone(self.store.get('profile', 'p1'))
        self.assertEqual(self.store.galera_node_effective('p1'), original)

    def test_legacy_profile_id_without_node_access_can_still_be_deleted(self):
        # Profile IDs predate the stricter node-access ID validation.
        self.profile('legacy\nprofile', name='Legacy profile', host='legacy.example')
        self.assertTrue(self.store.delete('profile', 'legacy\nprofile')['deleted'])
        self.assertIsNone(self.store.get('profile', 'legacy\nprofile'))

    def test_node_parallel_saves_get_distinct_monotonic_revisions(self):
        self.profile()
        first = self.store.galera_node_save('p1', {})
        count = 6
        barrier = threading.Barrier(count, timeout=10)
        saved, errors = [], []
        lock = threading.Lock()

        def update(index):
            try:
                barrier.wait()
                result = WorkspaceStore(self.path).galera_node_save('p1', {'sftp_state_dir': '/data/%d' % index})
                with lock:
                    saved.append(result)
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        workers = [threading.Thread(target=update, args=(index,)) for index in range(count)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(20)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(errors, [])
        self.assertEqual(sorted(value['revision'] for value in saved),
                         list(range(first['revision'] + 1, first['revision'] + count + 1)))
        final = self.store.galera_node_get('p1')
        self.assertEqual(final['revision'], first['revision'] + count)
        self.assertEqual(final, next(value for value in saved if value['revision'] == final['revision']))

    def test_galera_node_state_distinguishes_absent_damaged_and_valid(self):
        # 1. Absent (before store creation, and with a profile that has no node record).
        self.assertEqual(self.store.galera_node_state('p1'), ('absent', None))
        self.assertEqual(self.store.galera_node_effective_state('p1'), ('absent', None))
        self.assertFalse(self.path.exists())
        self.profile()
        self.assertEqual(self.store.galera_node_state('p1'), ('absent', None))
        self.assertEqual(self.store.galera_node_effective_state('p1'), ('absent', None))

        # 2. Valid record (both current and stale bindings remain distinguishable from damaged).
        saved = self.store.galera_node_save('p1', self.value())
        self.assertEqual(self.store.galera_node_state('p1'), ('valid', saved))
        self.assertEqual(self.store.galera_node_effective_state('p1'), ('valid', saved))
        self.profile(host='moved.example')
        self.assertEqual(self.store.galera_node_state('p1'), ('valid', saved))
        self.assertEqual(self.store.galera_node_effective_state('p1'), ('stale', None))
        self.assertIsNone(self.store.galera_node_effective('p1'))
        self.profile()
        self.assertEqual(self.store.galera_node_effective_state('p1'), ('valid', saved))

        # 3. Damaged persisted payloads (corrupt JSON, truncated JSON, wrong types, missing keys, wrong kind).
        key = workspace_store._galera_key('p1')
        valid_json = json.dumps(saved)
        damaged_payloads = [
            ('corrupt_json', '{not-json'),
            ('truncated_json', valid_json[:len(valid_json) // 2]),
            ('wrong_type_list', '[1, 2, 3]'),
            ('wrong_type_int', '42'),
            ('wrong_type_string', '"galera"'),
            ('missing_all_keys', '{}'),
            ('missing_revision', json.dumps({k: v for k, v in saved.items() if k != 'revision'})),
            ('missing_bound', json.dumps({k: v for k, v in saved.items() if k != 'bound'})),
            ('wrong_field_sudo', json.dumps(dict(saved, sudo='yes'))),
            ('wrong_field_revision', json.dumps(dict(saved, revision='1'))),
            ('wrong_profile_id', json.dumps(dict(saved, profile_id='other'))),
        ]
        for label, payload in damaged_payloads:
            with self.subTest(case=label):
                with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
                    conn.execute('UPDATE records SET kind=?, payload=? WHERE id=?',
                                 (workspace_store.GALERA_NODE_KIND, payload, key))
                self.assertEqual(self.store.galera_node_state('p1'), ('damaged', None))
                self.assertEqual(self.store.galera_node_effective_state('p1'), ('damaged', None))
                self.assertIsNone(self.store.galera_node_get('p1'))
                self.assertIsNone(self.store.galera_node_effective('p1'))

        with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
            conn.execute('UPDATE records SET kind=?, payload=? WHERE id=?',
                         ('profile', valid_json, key))
        self.assertEqual(self.store.galera_node_state('p1'), ('damaged', None))
        self.assertEqual(self.store.galera_node_effective_state('p1'), ('damaged', None))

        # 4. Truncated SQLite database file on disk also reports damaged rather than absent.
        raw_db = self.path.read_bytes()
        for cut in (16, 100, len(raw_db) // 2):
            with self.subTest(truncated_bytes=cut):
                trunc_path = Path(self.temp.name) / ('trunc_%d.sqlite3' % cut)
                trunc_path.write_bytes(raw_db[:cut])
                trunc_store = WorkspaceStore(trunc_path)
                self.assertEqual(trunc_store.galera_node_state('p1'), ('damaged', None))
                self.assertEqual(trunc_store.galera_node_effective_state('p1'), ('damaged', None))
                self.assertIsNone(trunc_store.galera_node_get('p1'))

        # 5. Re-saving or deleting cleanly recovers from a damaged row without regressing revision.
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
            conn.execute('UPDATE records SET kind=?, payload=? WHERE id=?',
                         (workspace_store.GALERA_NODE_KIND, '{not-json', key))
        recovered = self.store.galera_node_save('p1', self.value())
        self.assertGreater(recovered['revision'], saved['revision'])
        self.assertEqual(self.store.galera_node_state('p1'), ('valid', recovered))
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
            conn.execute('UPDATE records SET payload=? WHERE id=?', ('{not-json', key))
        deleted = self.store.galera_node_delete('p1')
        self.assertTrue(deleted['deleted'])
        self.assertGreater(deleted['revision'], recovered['revision'])
        self.assertEqual(self.store.galera_node_state('p1'), ('absent', None))

    def test_galera_host_command_preference_is_explicit_strict_and_persistent(self):
        self.assertEqual(self.store.ui_preferences()['galera_host_commands'], 'show')
        self.assertFalse(self.path.exists())
        for mode in ('ssh_after_review', 'show'):
            self.store.set_ui_preferences({'galera_host_commands': mode})
            self.assertEqual(WorkspaceStore(self.path).ui_preferences()['galera_host_commands'], mode)
        self.store.set_ui_preferences({'theme': 'dark', 'galera_host_commands': 'ssh_after_review'})
        before = self.store.ui_preferences()
        for bad in ('run', 'ssh', 'SHOW', '', True, False, 0, 1, None, [], {}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.store.set_ui_preferences({'theme': 'light', 'galera_host_commands': bad})
            self.assertEqual(self.store.ui_preferences(), before)
            with contextlib.closing(self.store._connect()) as conn, conn:
                conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                             ('ui.galera_host_commands', json.dumps(bad)))
            self.assertEqual(self.store.ui_preferences()['galera_host_commands'], 'show')
            self.store.set_ui_preferences({'galera_host_commands': 'ssh_after_review'})
