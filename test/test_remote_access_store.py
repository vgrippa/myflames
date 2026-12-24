"""Remote management metadata and Galera's shared SSH link, without logins.

Real SQLite transactions exercise revisions, migration and cascades. Transport
and credential seams are asserted unused for ordinary link operations.
"""
import contextlib
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from myflames import connector, remote_service, secret_store, sftp, ssh_connections, workspace_store
from myflames.workspace_store import RemoteAccessConflict, WorkspaceStore


class RemoteAccessStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myflames-remote-store-')
        self.addCleanup(self.temp.cleanup)
        environment = patch.dict(os.environ, HOME=self.temp.name, USERPROFILE=self.temp.name,
                                 MYFLAMES_SECRET_BACKEND='vault')
        environment.start()
        self.addCleanup(environment.stop)
        self.path = Path(self.temp.name) / 'private' / 'workspace.sqlite3'
        self.store = WorkspaceStore(self.path)

    def profile(self, key='p1', group='cluster', **changes):
        value = dict(name=key, host=key + '.example', user='reader', group=group)
        value.update(changes)
        return self.store.save('profile', value, key)

    def ssh(self, name='Host', host='ssh.example'):
        return ssh_connections.save(self.store, {'connection': {
            'name': name, 'host': host, 'user': 'operator', 'auth': 'agent'}})['connection']

    def save_access(self, ssh_id=None, unit=None, previous=None, profile_id='p1'):
        return self.store.remote_access_save(profile_id, {'ssh_connection_id': ssh_id, 'unit': unit},
                                             expect_revision=previous['revision'] if previous else None)

    def forget_remote_row(self, profile_id='p1'):
        """Model a legacy store, before the new kind existed."""
        key = workspace_store._remote_key(profile_id)
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
            conn.execute('DELETE FROM records WHERE id=?', (key,))
            conn.execute('DELETE FROM settings WHERE key=?', (key + '.revision',))

    def test_absent_reads_do_not_create_storage(self):
        self.assertIsNone(self.store.remote_access_get('p1'))
        self.assertIsNone(self.store.remote_access_effective('p1'))
        self.assertFalse(self.path.exists())
        self.assertFalse(self.path.parent.exists())

    def test_record_key_binding_round_trip_and_no_logins_or_secrets(self):
        profile = self.profile(group='', read_only=True)
        ssh = self.ssh()
        value = {'ssh_connection_id': ssh['id'], 'unit': 'mysql@main.service'}
        original = copy.deepcopy(value)
        with patch.object(sftp, 'SftpSession') as files, \
                patch.object(ssh_connections, 'open_session') as login, \
                patch.object(connector, 'MySQLConnection') as sql, \
                patch.object(secret_store, 'get_secret') as credentials:
            saved = self.store.remote_access_save('p1', value, expect_revision=None)
            self.assertEqual(self.store.remote_access_get('p1'), saved)
            self.assertEqual(self.store.remote_access_effective('p1'), saved)
            for seam in (files, login, sql, credentials):
                seam.assert_not_called()
        self.assertEqual(value, original)
        self.assertEqual(set(saved), {'profile_id', 'ssh_connection_id', 'unit', 'bound', 'revision', 'last_proved'})
        self.assertIsNone(saved['last_proved'])
        self.assertEqual(saved['bound'], {'endpoint_fingerprint': workspace_store._endpoint_fingerprint(profile)})
        self.assertEqual(saved['revision'], 1)
        expected_key = 'remote_access.' + hashlib.sha256(b'p1').hexdigest()
        self.assertEqual(workspace_store._remote_key('p1'), expected_key)
        with contextlib.closing(self.store._connect()) as conn:
            self.assertEqual(conn.execute('SELECT kind FROM records WHERE id=?', (expected_key,)).fetchone(),
                             ('remote_access',))
        saved['bound']['endpoint_fingerprint'] = 'f' * 24
        self.assertNotEqual(self.store.remote_access_get('p1')['bound'], saved['bound'])
        self.assertEqual(self.store.get('profile', 'p1'), profile)

    def test_unit_pattern_accepts_only_literal_service_names(self):
        self.profile()
        previous = None
        for unit in (None, 'a.service', '0.service', 'mysql.service', 'mysql@instance_1-2.3.service',
                     'a' * 200 + '.service'):
            with self.subTest(unit=unit):
                previous = self.save_access(unit=unit, previous=previous)
                self.assertEqual(previous['unit'], unit)
        rejected = ('mysql.service; rm -rf /', '-H', '--now', r'a\x2db.service',
                    'a' * 201 + '.service', '', '.service', 'mysql', '*.service',
                    'mysql.service\n', 'mysql.service\x00', 'mysql service', 'é.service',
                    '/mysql.service', '=mysql.service', True, [], 1)
        with patch.object(sftp, 'SftpSession') as files, \
                patch.object(connector, 'MySQLConnection') as sql:
            for unit in rejected:
                with self.subTest(unit=repr(unit)), self.assertRaises(ValueError):
                    self.save_access(unit=unit, previous=previous)
                self.assertEqual(self.store.remote_access_get('p1'), previous)
            files.assert_not_called()
            sql.assert_not_called()

    def test_unknown_keys_ids_and_bound_fields_are_rejected_atomically(self):
        self.profile()
        ssh = self.ssh()
        previous = self.save_access(ssh['id'], 'mysql.service')
        bad_values = [None, [], 'ssh', {'unknown': True}, {'password': 'do-not-store'},
                      {'sudo': True}, {'profile_id': 'p2'}, {'profile_id': None},
                      {'ssh_connection_id': ''}, {'ssh_connection_id': True},
                      {'ssh_connection_id': []}, {'ssh_connection_id': 'missing'},
                      {'ssh_connection_id': 'f' * 32}, {'bound': None}, {'bound': {}},
                      {'bound': {'endpoint_fingerprint': 'invalid'}},
                      {'bound': dict(previous['bound'], group='cluster')},
                      {'bound': {'endpoint_fingerprint': 'f' * 24}},
                      {'revision': True}, {'revision': 0}, {'revision': '1'}]
        for value in bad_values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.remote_access_save('p1', value, expect_revision=previous['revision'])
            self.assertEqual(self.store.remote_access_get('p1'), previous)
        for profile_id in (None, '', True, [], 'x' * 201, 'p\n', '\ud800'):
            for method in (self.store.remote_access_get, self.store.remote_access_effective):
                with self.subTest(profile_id=repr(profile_id)), self.assertRaises(ValueError):
                    method(profile_id)
            with self.assertRaises(ValueError):
                self.store.remote_access_save(profile_id, {})
        with self.assertRaises(ValueError):
            self.store.remote_access_save('missing', {})

    def test_expect_revision_conflicts_and_delete_recreate_clock(self):
        self.profile()
        first = self.save_access(unit='mysql.service')
        for revision in (None, first['revision'] + 1):
            with self.subTest(revision=revision), self.assertRaises(RemoteAccessConflict):
                self.store.remote_access_save('p1', {}, expect_revision=revision)
            with self.assertRaises(RemoteAccessConflict):
                self.store.remote_access_delete('p1', expect_revision=revision)
        for revision in (True, False, 0, -1, 1.0, '1', []):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                self.store.remote_access_save('p1', {}, expect_revision=revision)
            with self.assertRaises(ValueError):
                self.store.remote_access_delete('p1', expect_revision=revision)
        second = self.save_access(unit='mariadb.service', previous=first)
        self.assertGreater(second['revision'], first['revision'])
        with self.assertRaises(RemoteAccessConflict):
            self.store.remote_access_save('p1', {}, expect_revision=first['revision'])
        self.assertEqual(self.store.remote_access_delete('p1', expect_revision=second['revision']),
                         {'deleted': True})
        self.assertIsNone(self.store.remote_access_get('p1'))
        reopened = WorkspaceStore(self.path)
        with self.assertRaises(RemoteAccessConflict):
            reopened.remote_access_save('p1', {}, expect_revision=second['revision'])
        third = reopened.remote_access_save('p1', {}, expect_revision=None)
        self.assertGreater(third['revision'], second['revision'] + 1)

    def test_endpoint_edits_invalidate_but_name_group_and_policy_do_not(self):
        self.profile()
        first = self.save_access(unit='mysql.service')
        self.profile(name='Renamed', group='other', read_only=True, type='development')
        self.assertEqual(self.store.remote_access_effective('p1'), first)
        self.profile(host='new.example', group='other')
        self.assertIsNone(self.store.remote_access_effective('p1'))
        self.assertEqual(self.store.remote_access_get('p1'), first)
        rebound = self.save_access(unit='mysql.service', previous=first)
        self.assertEqual(self.store.remote_access_effective('p1'), rebound)
        self.assertNotEqual(rebound['bound'], first['bound'])

    def test_profile_delete_removes_both_links_and_recreation_advances_clock(self):
        self.profile()
        ssh = self.ssh()
        node = self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id'], 'sudo': True})
        access = self.store.remote_access_get('p1')
        self.store.delete('profile', 'p1')
        self.assertIsNone(self.store.remote_access_get('p1'))
        self.assertIsNone(self.store.galera_node_get('p1'))
        self.profile()
        new_access = self.save_access()
        new_node = self.store.galera_node_save('p1', {})
        self.assertGreater(new_access['revision'], access['revision'])
        self.assertGreater(new_node['revision'], node['revision'])
        self.assertIsNone(new_access['ssh_connection_id'])

    def test_ssh_delete_clears_and_bumps_both_records_without_affecting_neighbors(self):
        self.profile()
        self.profile('p2')
        ssh, other = self.ssh(), self.ssh('Other', 'other.example')
        node = self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id'], 'sudo': True})
        access = self.store.remote_access_get('p1')
        access = self.save_access(ssh['id'], 'mysql.service', previous=access)
        node = self.store.galera_node_get('p1')
        neighbor = self.store.galera_node_save('p2', {'ssh_connection_id': other['id'], 'sudo': True})
        neighbor_access = self.store.remote_access_get('p2')
        self.store.delete('ssh_connection', ssh['id'])
        current, current_node = self.store.remote_access_get('p1'), self.store.galera_node_get('p1')
        self.assertIsNone(current['ssh_connection_id'])
        self.assertIsNone(current_node['ssh_connection_id'])
        self.assertGreater(current['revision'], access['revision'])
        self.assertGreater(current_node['revision'], node['revision'])
        self.assertEqual(current['unit'], 'mysql.service')
        # Retain the established SSH-delete behavior of the Galera writer.
        self.assertFalse(current_node['sudo'])
        self.assertEqual(self.store.galera_node_get('p2'), neighbor)
        self.assertEqual(self.store.remote_access_get('p2'), neighbor_access)
        self.assertIsNone(self.store.get('ssh_connection', ssh['id']))

    def test_galera_saves_update_remote_link_and_preserve_saved_unit(self):
        self.profile()
        ssh, other = self.ssh(), self.ssh('Other', 'other.example')
        node = self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id'], 'sudo': True})
        access = self.store.remote_access_get('p1')
        self.assertEqual(access['ssh_connection_id'], node['ssh_connection_id'])
        access = self.save_access(ssh['id'], 'mysql@main.service', previous=access)
        node = self.store.galera_node_get('p1')
        self.assertTrue(node['sudo'])
        next_node = self.store.galera_node_save('p1', dict(node, ssh_connection_id=other['id']))
        next_access = self.store.remote_access_get('p1')
        self.assertEqual(next_access['ssh_connection_id'], next_node['ssh_connection_id'])
        self.assertEqual(next_access['unit'], access['unit'])
        self.assertGreater(next_access['revision'], access['revision'])
        cleared_node = self.store.galera_node_save('p1', dict(next_node, ssh_connection_id=None))
        self.assertEqual(self.store.remote_access_get('p1')['ssh_connection_id'], cleared_node['ssh_connection_id'])

    def raw_remote_row(self, profile_id='p1'):
        key = workspace_store._remote_key(profile_id)
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn:
            return conn.execute('SELECT kind, updated, payload FROM records WHERE id=?', (key,)).fetchone()

    def test_remote_saves_and_delete_clear_sudo_on_link_change_and_keep_it_on_unit_save(self):
        self.profile()
        ssh, other = self.ssh(), self.ssh('Other', 'other.example')
        node = self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id'], 'sudo': True,
                                                 'sftp_state_dir': '/srv/provider'})
        access = self.store.remote_access_get('p1')
        # A unit-only save keeps the unchanged link's sudo opt-in.
        unit_only = self.save_access(ssh['id'], 'mysql.service', previous=access)
        after_unit = self.store.galera_node_get('p1')
        self.assertEqual(after_unit['ssh_connection_id'], ssh['id'])
        self.assertGreater(after_unit['revision'], node['revision'])
        self.assertTrue(after_unit['sudo'])
        self.assertEqual(after_unit['sftp_state_dir'], node['sftp_state_dir'])
        # Moving the link to another SSH connection clears sudo.
        replacement = self.save_access(other['id'], 'mariadb.service', previous=unit_only)
        updated = self.store.galera_node_get('p1')
        self.assertEqual(updated['ssh_connection_id'], replacement['ssh_connection_id'])
        self.assertGreater(updated['revision'], after_unit['revision'])
        self.assertFalse(updated['sudo'])
        self.assertEqual(updated['sftp_state_dir'], node['sftp_state_dir'])
        with self.assertRaises(ValueError):
            self.store.galera_node_save('p1', node)
        # Re-opting into sudo, then deleting and relinking leaves sudo False.
        opted_in = self.store.galera_node_save('p1', dict(updated, sudo=True))
        self.assertTrue(opted_in['sudo'])
        self.store.remote_access_delete('p1', expect_revision=replacement['revision'])
        cleared = WorkspaceStore(self.path).galera_node_get('p1')
        self.assertIsNone(cleared['ssh_connection_id'])
        self.assertGreater(cleared['revision'], opted_in['revision'])
        self.assertFalse(cleared['sudo'])
        self.assertIsNone(WorkspaceStore(self.path).remote_access_get('p1'))
        relinked_access = self.save_access(other['id'], None, previous=None)
        relinked = self.store.galera_node_get('p1')
        self.assertEqual(relinked['ssh_connection_id'], other['id'])
        self.assertFalse(relinked['sudo'])
        # Clearing ssh_connection_id to None in place also clears sudo.
        opted_again = self.store.galera_node_save('p1', dict(relinked, sudo=True))
        self.assertTrue(opted_again['sudo'])
        self.save_access(None, 'mariadb.service', previous=relinked_access)
        unlinked = self.store.galera_node_get('p1')
        self.assertIsNone(unlinked['ssh_connection_id'])
        self.assertFalse(unlinked['sudo'])

    def test_migration_is_idempotent_and_keeps_node_endpoint_without_mutating_galera(self):
        self.profile('p1')
        current_profile = self.profile('p2')
        ssh = self.ssh()
        stale_node = self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id'], 'sudo': True})
        current_node = self.store.galera_node_save('p2', {'ssh_connection_id': ssh['id'], 'sudo': True})
        self.profile('p1', host='edited.example')
        self.forget_remote_row('p1')
        self.forget_remote_row('p2')
        reopened = WorkspaceStore(self.path)
        migrated_stale = reopened.remote_access_get('p1')
        self.assertEqual(migrated_stale['profile_id'], 'p1')
        self.assertEqual(migrated_stale['ssh_connection_id'], ssh['id'])
        self.assertIsNone(migrated_stale['unit'])
        self.assertEqual(migrated_stale['bound'],
                         {'endpoint_fingerprint': stale_node['bound']['endpoint_fingerprint']})
        migrated_current = reopened.remote_access_get('p2')
        self.assertEqual(migrated_current['bound'],
                         {'endpoint_fingerprint': workspace_store._endpoint_fingerprint(current_profile)})
        for _ in range(3):
            next_store = WorkspaceStore(self.path)
            self.assertEqual(next_store.remote_access_get('p1'), migrated_stale)
            self.assertEqual(next_store.galera_node_get('p1'), stale_node)
            self.assertEqual(next_store.remote_access_get('p2'), migrated_current)
            self.assertEqual(next_store.galera_node_get('p2'), current_node)
        self.assertIsNone(reopened.remote_access_effective('p1'))
        self.assertIsNone(reopened.galera_node_effective('p1'))
        self.assertEqual(reopened.remote_access_effective('p2'), migrated_current)
        self.assertTrue(remote_service.access(reopened, 'p2')['valid'])
        self.assertEqual(remote_service.base_report(reopened, 'p2')['state'], 'ready')

    def test_migration_abuse_stale_base_store_and_repeated_collect_saves(self):
        # Model a base-release store where p1 had a Galera SSH link with sudo,
        # then the owner edited p1's host so the Galera link became stale.
        self.profile('p1', host='db-a.example', port=3306, user='app', group='G')
        ssh = self.ssh('ssh-a', 'db-a.example')
        node = self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id'], 'sudo': True})
        self.profile('p1', host='db-b.example', port=3306, user='app', group='G')
        self.forget_remote_row('p1')
        reopened = WorkspaceStore(self.path)
        migrated = reopened.remote_access_get('p1')
        self.assertIsNotNone(migrated)
        self.assertEqual(migrated['ssh_connection_id'], ssh['id'])
        self.assertEqual(migrated['bound'], {'endpoint_fingerprint': node['bound']['endpoint_fingerprint']})
        self.assertIsNone(reopened.remote_access_effective('p1'))
        self.assertFalse(remote_service.access(reopened, 'p1')['valid'])
        self.assertEqual(remote_service.base_report(reopened, 'p1')['state'], 'invalid_link')
        self.assertEqual(reopened.galera_node_get('p1'), node)
        self.assertIsNone(reopened.galera_node_effective('p1'))
        raw_before = self.raw_remote_row('p1')
        # First Collect-style save (omits ssh_connection_id): saves without SSH
        # and leaves the stale remote_access row untouched.
        first_collect = reopened.galera_node_save('p1', {
            'install': {'kind': 'unknown', 'config': {}},
            'install_provenance': {},
            'bound': reopened._galera_profile_bound(reopened.get('profile', 'p1')),
        })
        self.assertIsNone(first_collect['ssh_connection_id'])
        self.assertFalse(first_collect['sudo'])
        self.assertEqual(reopened.galera_node_effective('p1'), first_collect)
        self.assertEqual(reopened.remote_access_get('p1'), migrated)
        self.assertEqual(self.raw_remote_row('p1'), raw_before)
        self.assertIsNone(reopened.remote_access_effective('p1'))
        self.assertEqual(remote_service.base_report(reopened, 'p1')['state'], 'invalid_link')
        # Second Collect-style save (copies ssh_connection_id=None from the
        # effective Galera record): still leaves the node unlinked and the stale
        # remote_access row untouched.
        second_collect = reopened.galera_node_save('p1', dict(
            first_collect, install={'kind': 'systemd', 'datadir': '/var/lib/mysql'}))
        self.assertIsNone(second_collect['ssh_connection_id'])
        self.assertFalse(second_collect['sudo'])
        self.assertEqual(reopened.galera_node_effective('p1'), second_collect)
        self.assertEqual(reopened.remote_access_get('p1'), migrated)
        self.assertEqual(self.raw_remote_row('p1'), raw_before)
        self.assertIsNone(reopened.remote_access_effective('p1'))
        self.assertEqual(remote_service.base_report(reopened, 'p1')['state'], 'invalid_link')

    def test_migration_skips_malformed_records_without_failing_connect(self):
        self.profile('p_good')
        self.profile('p_bad_profile')
        self.profile('p_bad_rev')
        ssh = self.ssh()
        self.store.galera_node_save('p_good', {'ssh_connection_id': ssh['id']})
        self.store.galera_node_save('p_bad_profile', {'ssh_connection_id': ssh['id']})
        self.store.galera_node_save('p_bad_rev', {'ssh_connection_id': ssh['id']})
        for profile_id in ('p_good', 'p_bad_profile', 'p_bad_rev'):
            self.forget_remote_row(profile_id)
        with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
            conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)',
                         ('galera_node.bad_json', workspace_store.GALERA_NODE_KIND,
                          '2026-12-06T00:00:00Z', '{not-json'))
            conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)',
                         ('galera_node.non_dict', workspace_store.GALERA_NODE_KIND,
                          '2026-12-06T00:00:00Z', '[1, 2, 3]'))
            conn.execute("UPDATE records SET payload=? WHERE id='p_bad_profile' AND kind='profile'",
                         ('{not-json',))
            conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)',
                         (workspace_store._remote_key('p_bad_rev') + '.revision', 'corrupt'))
        reopened = WorkspaceStore(self.path)
        self.assertIsNotNone(reopened.remote_access_effective('p_good'))
        self.assertEqual(reopened.remote_access_effective('p_good')['ssh_connection_id'], ssh['id'])
        self.assertIsNone(reopened.remote_access_get('p_bad_profile'))
        self.assertIsNone(reopened.remote_access_get('p_bad_rev'))

    def test_migration_does_not_replace_existing_access_or_create_link_for_unlinked_node(self):
        self.profile()
        self.profile('p2')
        ssh = self.ssh()
        self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id']})
        access = self.store.remote_access_get('p1')
        access = self.save_access(ssh['id'], 'mysql.service', previous=access)
        self.store.galera_node_save('p2', {})
        self.assertIsNone(self.store.remote_access_get('p2'))
        reopened = WorkspaceStore(self.path)
        self.assertEqual(reopened.remote_access_get('p1'), access)
        self.assertIsNone(reopened.remote_access_get('p2'))

    def test_galera_save_without_ssh_does_not_create_phantom_remote_access(self):
        self.profile()
        self.store.galera_node_save('p1', {})
        self.assertIsNone(self.store.remote_access_get('p1'))
        self.assertIsNone(self.raw_remote_row('p1'))
        with contextlib.closing(self.store._connect()) as conn:
            rev = conn.execute('SELECT value FROM settings WHERE key=?',
                               (workspace_store._remote_key('p1') + '.revision',)).fetchone()
        self.assertIsNone(rev)
        self.store.galera_node_save('p1', {'ssh_connection_id': None,
                                           'install': {'kind': 'systemd', 'datadir': '/var/lib/mysql'}})
        self.assertIsNone(self.store.remote_access_get('p1'))
        self.assertIsNone(self.raw_remote_row('p1'))
        # After deleting an existing remote_access link, an unlinked Galera save
        # still does not create a phantom remote_access row.
        ssh = self.ssh()
        access = self.save_access(ssh['id'], 'mysql.service')
        self.store.remote_access_delete('p1', expect_revision=access['revision'])
        self.store.galera_node_save('p1', {'install': {'kind': 'unknown', 'config': {}}})
        self.assertIsNone(self.store.remote_access_get('p1'))
        self.assertIsNone(self.raw_remote_row('p1'))

    def test_galera_save_rolls_back_if_shared_link_write_fails(self):
        self.profile()
        ssh, other = self.ssh(), self.ssh('Other', 'other.example')
        node = self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id'], 'sudo': True})
        access = self.store.remote_access_get('p1')
        original = self.store._write_remote_access

        def fail_after_write(conn, value):
            original(conn, value)
            raise RuntimeError('synthetic shared-link write failure')

        with patch.object(self.store, '_write_remote_access', side_effect=fail_after_write), \
                self.assertRaisesRegex(RuntimeError, 'shared-link'):
            self.store.galera_node_save('p1', dict(node, ssh_connection_id=other['id']))
        self.assertEqual(self.store.remote_access_get('p1'), access)
        self.assertEqual(self.store.galera_node_get('p1'), node)

    def test_remote_save_rolls_back_if_galera_write_fails(self):
        self.profile()
        ssh, other = self.ssh(), self.ssh('Other', 'other.example')
        node = self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id'], 'sudo': True})
        access = self.store.remote_access_get('p1')
        original = self.store._write_galera_node

        def fail_after_write(conn, key, value):
            original(conn, key, value)
            raise RuntimeError('synthetic Galera write failure')

        with patch.object(self.store, '_write_galera_node', side_effect=fail_after_write), \
                self.assertRaisesRegex(RuntimeError, 'Galera write'):
            self.save_access(other['id'], 'mysql.service', previous=access)
        self.assertEqual(self.store.remote_access_get('p1'), access)
        self.assertEqual(self.store.galera_node_get('p1'), node)

    def test_ssh_delete_rolls_back_both_links_and_connection_on_cascade_failure(self):
        self.profile()
        ssh = self.ssh()
        node = self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id'], 'sudo': True})
        access = self.store.remote_access_get('p1')
        original = self.store._write_galera_node

        def fail_after_write(conn, key, value):
            original(conn, key, value)
            raise RuntimeError('synthetic cascade failure')

        with patch.object(self.store, '_write_galera_node', side_effect=fail_after_write), \
                self.assertRaisesRegex(RuntimeError, 'cascade failure'):
            self.store.delete('ssh_connection', ssh['id'])
        self.assertIsNotNone(self.store.get('ssh_connection', ssh['id']))
        self.assertEqual(self.store.remote_access_get('p1'), access)
        self.assertEqual(self.store.galera_node_get('p1'), node)

    def test_profile_delete_rolls_back_both_records_on_remote_removal_failure(self):
        profile = self.profile()
        ssh = self.ssh()
        node = self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id']})
        access = self.store.remote_access_get('p1')
        original = self.store._remove_remote_access

        def fail_after_remove(conn, key):
            original(conn, key)
            raise RuntimeError('synthetic link removal failure')

        with patch.object(self.store, '_remove_remote_access', side_effect=fail_after_remove), \
                self.assertRaisesRegex(RuntimeError, 'link removal'):
            self.store.delete('profile', 'p1')
        self.assertEqual(self.store.get('profile', 'p1'), profile)
        self.assertEqual(self.store.remote_access_get('p1'), access)
        self.assertEqual(self.store.galera_node_get('p1'), node)

    def test_remote_record_key_collision_is_refused(self):
        self.profile()
        ssh = self.ssh()
        key = workspace_store._remote_key('p1')
        with contextlib.closing(self.store._connect()) as conn, conn:
            conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)',
                         (key, 'other_kind', '2026-12-06T00:00:00Z', json.dumps({'keep': True})))
        with self.assertRaises(ValueError):
            self.store.remote_access_save('p1', {}, expect_revision=None)
        with self.assertRaises(ValueError):
            self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id']})
        self.assertIsNone(self.store.galera_node_get('p1'))
        with contextlib.closing(self.store._connect()) as conn:
            self.assertEqual(conn.execute('SELECT kind, payload FROM records WHERE id=?', (key,)).fetchone(),
                             ('other_kind', json.dumps({'keep': True})))

    def test_first_time_galera_save_without_ssh_field_preserves_remote_link(self):
        self.profile()
        ssh = self.ssh()
        access = self.save_access(ssh['id'], 'mariadb.service')
        node = self.store.galera_node_save('p1', {'install': {'kind': 'systemd', 'datadir': '/var/lib/mysql'}})
        self.assertEqual(node['ssh_connection_id'], ssh['id'])
        self.assertEqual(self.store.remote_access_get('p1'), access)

    def test_galera_saves_preserve_stale_remote_link_and_refuse_non_null_ssh(self):
        self.profile()
        ssh, other = self.ssh(), self.ssh('Other', 'other.example')
        access = self.save_access(ssh['id'], 'mariadb.service')
        self.profile(host='edited.example')
        raw_before = self.raw_remote_row('p1')
        # A Galera save with a non-null SSH id while remote_access is stale is refused.
        for candidate in (ssh['id'], other['id']):
            with self.subTest(ssh_id=candidate), \
                    self.assertRaisesRegex(ValueError, 'Remote management endpoint changed'):
                self.store.galera_node_save('p1', {'ssh_connection_id': candidate})
            self.assertIsNone(self.store.galera_node_get('p1'))
            self.assertEqual(self.raw_remote_row('p1'), raw_before)
        # First Collect-style save (omitting ssh_connection_id) succeeds with
        # ssh_connection_id=None and leaves the stale remote_access untouched.
        first = self.store.galera_node_save('p1', {'install': {'kind': 'systemd', 'datadir': '/var/lib/mysql'}})
        self.assertIsNone(first['ssh_connection_id'])
        self.assertFalse(first['sudo'])
        self.assertEqual(self.store.galera_node_effective('p1'), first)
        self.assertEqual(self.store.remote_access_get('p1'), access)
        self.assertEqual(self.raw_remote_row('p1'), raw_before)
        self.assertIsNone(self.store.remote_access_effective('p1'))
        self.assertEqual(remote_service.base_report(self.store, 'p1')['state'], 'invalid_link')
        # Second Collect-style save (copying ssh_connection_id=None) also leaves
        # the stale remote_access row untouched.
        second = self.store.galera_node_save('p1', dict(
            first, install={'kind': 'systemd', 'datadir': '/srv/mysql'}))
        self.assertIsNone(second['ssh_connection_id'])
        self.assertFalse(second['sudo'])
        self.assertEqual(second['revision'], first['revision'] + 1)
        self.assertEqual(self.store.remote_access_get('p1'), access)
        self.assertEqual(self.raw_remote_row('p1'), raw_before)
        self.assertIsNone(self.store.remote_access_effective('p1'))
        self.assertEqual(remote_service.base_report(self.store, 'p1')['state'], 'invalid_link')
        # Non-null SSH id is still refused once the node exists until the owner
        # saves the link again in Remote management.
        with self.assertRaisesRegex(ValueError, 'Remote management endpoint changed'):
            self.store.galera_node_save('p1', dict(second, ssh_connection_id=other['id']))
        self.assertEqual(self.store.galera_node_effective('p1'), second)
        self.assertEqual(self.raw_remote_row('p1'), raw_before)
        rebound = self.save_access(other['id'], 'mariadb.service', previous=access)
        self.assertEqual(self.store.remote_access_effective('p1'), rebound)
        self.assertEqual(self.store.galera_node_effective('p1')['ssh_connection_id'], other['id'])

    def test_group_move_keeps_remote_link_on_collect_without_restoring_sudo_or_node_facts(self):
        self.profile('p1', host='db-a.example', group='cluster')
        link = self.ssh('A', 'db-a.example')
        self.store.galera_node_save('p1', {
            'ssh_connection_id': link['id'],
            'sudo': True,
            'sftp_state_dir': '/srv/provider',
            'install': {
                'kind': 'systemd',
                'unit': 'mariadb.service',
                'os_user': 'mysql',
                'datadir': '/var/lib/mysql',
                'state_dir': '/srv/provider',
                'config': {'wsrep_new_cluster': False},
            },
            'install_provenance': {'at': '2026-12-06T00:00:00Z', 'unit': 'user', 'os_user': 'user'},
        })
        access = self.store.remote_access_get('p1')
        # Move the profile to another group while keeping its endpoint unchanged.
        self.profile('p1', host='db-a.example', group='other')
        self.assertIsNone(self.store.galera_node_effective('p1'))
        self.assertEqual(self.store.remote_access_effective('p1'), access)
        # A Collect-style save (no ssh_connection_id) re-attaches the valid
        # shared SSH link, but never brings back sudo, sftp_state_dir or old node facts.
        saved = self.store.galera_node_save('p1', {
            'install': {'kind': 'unknown', 'config': {}},
            'install_provenance': {},
            'bound': self.store._galera_profile_bound(self.store.get('profile', 'p1')),
        })
        self.assertEqual(saved['ssh_connection_id'], link['id'])
        self.assertFalse(saved['sudo'])
        self.assertIsNone(saved['sftp_state_dir'])
        self.assertEqual(saved['install'], {
            'kind': 'unknown', 'unit': None, 'os_user': None,
            'datadir': None, 'state_dir': None, 'config': {},
        })
        self.assertEqual(saved['install_provenance'], {})
        self.assertEqual(saved['bound']['group'], 'other')
        self.assertEqual(self.store.galera_node_effective('p1'), saved)
        self.assertEqual(self.store.remote_access_effective('p1'), access)

    def test_ssh_delete_cascade_skips_malformed_records(self):
        self.profile('p1')
        self.profile('p2')
        self.profile('p_bad_rev')
        ssh, other = self.ssh('Removed', 'removed.example'), self.ssh('Kept', 'kept.example')
        node = self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id'], 'sudo': True})
        access = self.store.remote_access_get('p1')
        access = self.save_access(ssh['id'], 'mariadb.service', previous=access)
        node = self.store.galera_node_get('p1')
        neighbor = self.store.galera_node_save('p2', {'ssh_connection_id': other['id'], 'sudo': True})
        neighbor_access = self.store.remote_access_get('p2')
        self.store.galera_node_save('p_bad_rev', {'ssh_connection_id': ssh['id'], 'sudo': True})
        bad_remote_key = workspace_store._remote_key('p_bad_rev')
        bad_galera_key = workspace_store._galera_key('p_bad_rev')
        with contextlib.closing(self.store._connect()) as conn, conn:
            conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)',
                         ('remote_access.bad_json', workspace_store.REMOTE_ACCESS_KIND,
                          '2026-12-06T00:00:00Z', '{not-json'))
            conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)',
                         ('remote_access.non_dict', workspace_store.REMOTE_ACCESS_KIND,
                          '2026-12-06T00:00:00Z', '[1, 2, 3]'))
            conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)',
                         ('remote_access.wrong_key', workspace_store.REMOTE_ACCESS_KIND,
                          '2026-12-06T00:00:00Z', json.dumps({
                              'profile_id': 'p_wrong', 'ssh_connection_id': ssh['id'],
                              'unit': None, 'bound': {'endpoint_fingerprint': 'a' * 24}, 'revision': 1})))
            conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)',
                         (workspace_store._remote_key('p_invalid_field'), workspace_store.REMOTE_ACCESS_KIND,
                          '2026-12-06T00:00:00Z', json.dumps({
                              'profile_id': 'p_invalid_field', 'ssh_connection_id': ssh['id'],
                              'unit': 'bad unit', 'bound': {'endpoint_fingerprint': 'a' * 24}, 'revision': 1})))
            conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)',
                         ('galera_node.bad_json', workspace_store.GALERA_NODE_KIND,
                          '2026-12-06T00:00:00Z', '{not-json'))
            conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)',
                         ('galera_node.non_dict', workspace_store.GALERA_NODE_KIND,
                          '2026-12-06T00:00:00Z', '42'))
            conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)',
                         ('galera_node.wrong_key', workspace_store.GALERA_NODE_KIND,
                          '2026-12-06T00:00:00Z', json.dumps({
                              'profile_id': 'p_wrong', 'ssh_connection_id': ssh['id']})))
            conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)',
                         (workspace_store._galera_key('p_invalid_node'), workspace_store.GALERA_NODE_KIND,
                          '2026-12-06T00:00:00Z', json.dumps({
                              'profile_id': 'p_invalid_node', 'ssh_connection_id': ssh['id'], 'unknown': True})))
            conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)', (bad_remote_key + '.revision', 'corrupt'))
            conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)', (bad_galera_key + '.revision', 'corrupt'))
        self.assertEqual(self.store.delete('ssh_connection', ssh['id']), {'deleted': True})
        self.assertIsNone(self.store.get('ssh_connection', ssh['id']))
        after_access = self.store.remote_access_get('p1')
        after_node = self.store.galera_node_get('p1')
        self.assertIsNone(after_access['ssh_connection_id'])
        self.assertEqual(after_access['unit'], 'mariadb.service')
        self.assertGreater(after_access['revision'], access['revision'])
        self.assertIsNone(after_node['ssh_connection_id'])
        self.assertFalse(after_node['sudo'])
        self.assertGreater(after_node['revision'], node['revision'])
        self.assertEqual(self.store.galera_node_get('p2'), neighbor)
        self.assertEqual(self.store.remote_access_get('p2'), neighbor_access)

    def test_ssh_host_or_port_edit_invalidates_links_user_edit_resets_sudo_and_is_atomic(self):
        self.profile('p1', host='p1.example', group='cluster')
        self.profile('p2', host='p2.example', group='cluster')
        edited = self.ssh('Edited', 'edited.example')
        neighbor = self.ssh('Neighbor', 'neighbor.example')
        node = self.store.galera_node_save('p1', {'ssh_connection_id': edited['id'], 'sudo': True})
        access = self.save_access(edited['id'], 'mariadb.service', previous=self.store.remote_access_get('p1'))
        neighbor_node = self.store.galera_node_save('p2', {'ssh_connection_id': neighbor['id'], 'sudo': True})
        neighbor_access = self.store.remote_access_get('p2')

        # A host change marks both Remote management and Galera node links stale,
        # resets sudo, bumps revisions, and leaves neighbors untouched.
        ssh_connections.save(self.store, {'connection': {
            'id': edited['id'], 'name': 'Edited', 'host': 'moved.example', 'user': 'operator', 'auth': 'agent'}})
        self.assertIsNone(self.store.remote_access_effective('p1'))
        self.assertIsNone(self.store.galera_node_effective('p1'))
        after_access = self.store.remote_access_get('p1')
        after_node = self.store.galera_node_get('p1')
        self.assertEqual(after_access['ssh_connection_id'], edited['id'])
        self.assertEqual(after_access['unit'], 'mariadb.service')
        self.assertGreater(after_access['revision'], access['revision'])
        self.assertEqual(after_node['ssh_connection_id'], edited['id'])
        self.assertIs(after_node['sudo'], False)
        self.assertGreater(after_node['revision'], node['revision'])
        self.assertEqual(after_access['bound'].get('stale_reason'), 'ssh_target_changed')
        self.assertEqual(after_node['bound'].get('stale_reason'), 'ssh_target_changed')
        links = {row['profile_id']: row for row in self.store.remote_access_links()}
        nodes = {row['profile_id']: row for row in self.store.galera_node_links()}
        self.assertEqual({pid: row['state'] for pid, row in links.items()}, {'p1': 'stale', 'p2': 'linked'})
        self.assertEqual(links['p1'].get('stale_reason'), 'ssh_target_changed')
        self.assertNotIn('stale_reason', links['p2'])
        self.assertEqual({pid: row['state'] for pid, row in nodes.items()}, {'p1': 'stale', 'p2': 'linked'})
        self.assertEqual(nodes['p1'].get('stale_reason'), 'ssh_target_changed')
        self.assertNotIn('stale_reason', nodes['p2'])
        self.assertEqual(self.store.remote_access_effective('p2'), neighbor_access)
        self.assertEqual(self.store.galera_node_effective('p2'), neighbor_node)
        # Galera node save before re-linking Remote management reports the SSH change.
        with self.assertRaisesRegex(ValueError, "The SSH connection's host or port changed\\. Link it again\\."):
            self.store.galera_node_save('p1', {'ssh_connection_id': edited['id']})
        # A stale compare-and-save bound guard is rejected by both saves, and unknown stale reasons fail validation.
        with self.assertRaises(ValueError):
            self.store.remote_access_save('p1', {'ssh_connection_id': edited['id'], 'bound': after_access['bound']},
                                          expect_revision=after_access['revision'])
        with self.assertRaises(ValueError):
            self.store.galera_node_save('p1', {'ssh_connection_id': edited['id'], 'bound': after_node['bound']})
        for bad_reason in ('bogus', '', None, 1, ['ssh_target_changed']):
            with self.subTest(bad_reason=bad_reason):
                with self.assertRaises(ValueError):
                    self.store.remote_access_save(
                        'p1', {'ssh_connection_id': edited['id'],
                               'bound': dict(access['bound'], stale_reason=bad_reason)},
                        expect_revision=after_access['revision'])
                with self.assertRaises(ValueError):
                    self.store.galera_node_save(
                        'p1', {'ssh_connection_id': edited['id'],
                               'bound': dict(node['bound'], stale_reason=bad_reason)})

        # Re-linking Remote management restores Remote management and clears its
        # stale_reason; Galera node access stays stale with sudo False until Cluster saves it again.
        relinked = self.save_access(edited['id'], 'mariadb.service', previous=after_access)
        self.assertEqual(self.store.remote_access_effective('p1'), relinked)
        self.assertNotIn('stale_reason', relinked['bound'])
        links_after_remote = {row['profile_id']: row for row in self.store.remote_access_links()}
        nodes_after_remote = {row['profile_id']: row for row in self.store.galera_node_links()}
        self.assertEqual(links_after_remote['p1']['state'], 'linked')
        self.assertNotIn('stale_reason', links_after_remote['p1'])
        self.assertEqual(nodes_after_remote['p1']['state'], 'stale')
        self.assertEqual(nodes_after_remote['p1'].get('stale_reason'), 'ssh_target_changed')
        self.assertIsNone(self.store.galera_node_effective('p1'))
        self.assertIs(self.store.galera_node_get('p1')['sudo'], False)

        # Re-linking Galera node access clears its stale_reason; editing only the user
        # (same machine, another login) keeps both links, resets sudo and bumps both revisions.
        rebound_node = self.store.galera_node_save('p1', dict(
            self.store.galera_node_get('p1'), ssh_connection_id=edited['id'], sudo=True,
            bound=self.store._galera_profile_bound(self.store.get('profile', 'p1'))), clear_stale=True)
        self.assertNotIn('stale_reason', rebound_node['bound'])
        nodes_after_galera = {row['profile_id']: row for row in self.store.galera_node_links()}
        self.assertEqual(nodes_after_galera['p1']['state'], 'linked')
        self.assertNotIn('stale_reason', nodes_after_galera['p1'])
        ssh_connections.save(self.store, {'connection': {
            'id': edited['id'], 'name': 'Edited', 'host': 'moved.example', 'user': 'other', 'auth': 'agent'}})
        self.assertIsNotNone(self.store.remote_access_effective('p1'))
        self.assertGreater(self.store.remote_access_get('p1')['revision'], relinked['revision'])
        self.assertIsNotNone(self.store.galera_node_effective('p1'))
        self.assertIs(self.store.galera_node_get('p1')['sudo'], False)
        self.assertGreater(self.store.galera_node_get('p1')['revision'], rebound_node['revision'])

        self.save_access(edited['id'], 'mariadb.service', previous=self.store.remote_access_get('p1'))
        rebound_node = self.store.galera_node_save('p1', dict(
            self.store.galera_node_get('p1'), ssh_connection_id=edited['id'], sudo=True,
            bound=self.store._galera_profile_bound(self.store.get('profile', 'p1'))))
        rebound_access = self.store.remote_access_get('p1')
        ssh_connections.save(self.store, {'connection': {
            'id': edited['id'], 'name': 'Edited', 'host': 'moved.example', 'user': 'other', 'port': 2222,
            'auth': 'agent'}})
        self.assertIsNone(self.store.remote_access_effective('p1'))
        self.assertIsNone(self.store.galera_node_effective('p1'))
        self.assertIs(self.store.galera_node_get('p1')['sudo'], False)
        self.assertGreater(self.store.remote_access_get('p1')['revision'], rebound_access['revision'])
        self.assertGreater(self.store.galera_node_get('p1')['revision'], rebound_node['revision'])
        links_after_port = {row['profile_id']: row for row in self.store.remote_access_links()}
        nodes_after_port = {row['profile_id']: row for row in self.store.galera_node_links()}
        self.assertEqual(links_after_port['p1'].get('stale_reason'), 'ssh_target_changed')
        self.assertEqual(nodes_after_port['p1'].get('stale_reason'), 'ssh_target_changed')

        # Failure inside the invalidation cascade rolls back the SSH edit too.
        self.save_access(edited['id'], 'mariadb.service', previous=self.store.remote_access_get('p1'))
        before_ssh = self.store.get('ssh_connection', edited['id'])
        before_access = self.store.remote_access_get('p1')
        with patch.object(self.store, '_write_galera_node', side_effect=RuntimeError('cascade failed')), \
                self.assertRaisesRegex(RuntimeError, 'cascade failed'):
            ssh_connections.save(self.store, {'connection': {
                'id': edited['id'], 'name': 'Edited', 'host': 'rolled-back.example',
                'user': 'other', 'port': 2222, 'auth': 'agent'}})
        self.assertEqual(self.store.get('ssh_connection', edited['id'])['host'], before_ssh['host'])
        self.assertEqual(self.store.remote_access_get('p1'), before_access)
        self.assertEqual(self.store.remote_access_effective('p1'), before_access)

    def test_galera_node_save_refuses_to_clear_stale_reason_without_clear_stale(self):
        self.profile('p1', host='p1.example', group='cluster')
        edited = self.ssh('Edited', 'edited.example')
        self.store.galera_node_save('p1', {'ssh_connection_id': edited['id'], 'sudo': True})
        ssh_connections.save(self.store, {'connection': {
            'id': edited['id'], 'name': 'Edited', 'host': 'moved.example', 'user': 'operator', 'auth': 'agent'}})
        # Even after Remote management is re-linked, galera_node_save refuses to
        # replace a marked record unless clear_stale=True is passed explicitly.
        self.save_access(edited['id'], 'mariadb.service', previous=self.store.remote_access_get('p1'))
        marked = self.store.galera_node_get('p1')
        self.assertEqual(marked['bound'].get('stale_reason'), 'ssh_target_changed')
        for payload in ({'sudo': False}, {'ssh_connection_id': None},
                        {'ssh_connection_id': edited['id'], 'sudo': True}):
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(ValueError, "host or port changed"):
                    self.store.galera_node_save('p1', payload)
                self.assertEqual(self.store.galera_node_get('p1'), marked)
                self.assertIsNone(self.store.galera_node_effective('p1'))
        cleared = self.store.galera_node_save(
            'p1', {'ssh_connection_id': edited['id'], 'sudo': True}, clear_stale=True)
        self.assertNotIn('stale_reason', cleared['bound'])
        self.assertEqual(self.store.galera_node_effective('p1'), cleared)

    def test_stored_remote_access_row_missing_profile_id_is_rejected(self):
        self.profile('p1', host='p1.example', group='cluster')
        ssh = self.ssh('H', 'h.example')
        self.save_access(ssh['id'], 'mariadb.service')
        key = workspace_store._remote_key('p1')
        with contextlib.closing(self.store._connect()) as conn, conn:
            payload = json.loads(conn.execute('SELECT payload FROM records WHERE id=?', (key,)).fetchone()[0])
            payload.pop('profile_id')
            conn.execute('UPDATE records SET payload=? WHERE id=?', (json.dumps(payload), key))
        self.assertIsNone(self.store.remote_access_get('p1'))
        self.assertIsNone(self.store.remote_access_effective('p1'))
        ssh_connections.save(self.store, {'connection': {
            'id': ssh['id'], 'name': 'H', 'host': 'moved.example', 'user': 'operator', 'auth': 'agent'}})
        self.assertIsNone(self.store.remote_access_effective('p1'))


if __name__ == '__main__':
    unittest.main()
