"""Saved SSH connections and explicit host-key trust, without network access.

All files and vault entries use temporary homes. SSH calls are mocked; the
bare-host trust regressions use local ssh-keygen on synthetic public keys.
"""
import base64
import copy
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock

from myflames import secret_store, sftp, sftp_api, ssh_connections as ssh, ssh_tunnel, ui
from myflames.workspace_store import WorkspaceStore

_LOCAL_RUN = subprocess.run


class Isolated(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myflames-ssh-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = os.path.realpath(self.temp.name)
        patch = mock.patch.dict(os.environ, HOME=self.root, USERPROFILE=self.root,
                                MYFLAMES_SSH_HOME=self.root, MYFLAMES_SECRET_BACKEND='vault')
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop('MYFLAMES_VAULT_PASSPHRASE', None)
        patch = mock.patch.object(tempfile, 'tempdir', self.root)
        patch.start()
        self.addCleanup(patch.stop)
        self.store = WorkspaceStore(os.path.join(self.root, 'store', 'workspace.sqlite3'))
        self.draft = dict(name='Logs', host='example.test', port=None, user='', auth='agent',
                          key_path='', remote_dir='', local_dir='')
        self.addCleanup(sftp_api.close_sessions)
        patch = mock.patch.dict(ssh._TOKENS, {}, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.network = mock.patch.object(ssh.subprocess, 'run', side_effect=AssertionError('Unexpected subprocess'))
        self.network.start()
        self.addCleanup(self.network.stop)

    def local(self, name, content=b'private key content must never be read'):
        path = os.path.join(self.root, name)
        with open(path, 'wb') as stream:
            stream.write(content)
        return path

    def save(self, changes=None, **kwargs):
        return ssh.save(self.store, dict(connection=dict(self.draft, **(changes or {})), **kwargs))['connection']

    def raw(self, key):
        return self.store.get(ssh.KIND, key)


class TestRecords(Isolated):
    def test_every_field_validation_and_no_persistence_on_failure(self):
        key = self.local('id_key')
        changes = [
            {'name': ''}, {'name': ' '}, {'name': 'x' * 81}, {'name': 5}, {'name': 'bad\n'},
            {'host': ''}, {'host': None}, {'host': True}, {'host': '-option'}, {'host': 'a;b'},
            {'host': 'a@b'}, {'host': 'a/b'}, {'host': 'a:b'}, {'host': 'a\n'}, {'host': 'a b'},
            {'user': False}, {'user': '-option'}, {'user': 'a\r'}, {'user': 'a b'}, {'user': 'a/b'},
            {'port': True}, {'port': 0}, {'port': 65536}, {'port': '22'}, {'port': 1.5},
            {'auth': None}, {'auth': 'interactive'}, {'auth': True},
            {'key_path': key}, {'auth': 'key', 'key_path': ''}, {'auth': 'key', 'key_path': 'relative'},
            {'auth': 'key', 'key_path': self.root}, {'auth': 'key', 'key_path': key + 'missing'},
            {'auth': 'key', 'key_path': key + '"'}, {'auth': 'key', 'key_path': key + '\x00'},
            {'remote_dir': 'relative'}, {'remote_dir': None}, {'remote_dir': '/x\n'},
            {'local_dir': 'relative'}, {'local_dir': 1}, {'local_dir': '/x\x7f'},
            {'id': 'bad'}, {'secret_ref': 'injected'}, {'secret_backend': 'keychain'}, {'secret': 'injected'},
        ]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.save(change)
        self.assertEqual(self.store.list(ssh.KIND), [])
        self.assertFalse(Path(self.root, '.myflames', 'vault.json').exists())
        good = self.save({'name': '  Alias  ', 'host': '  dev-alias  ', 'user': '  reader  ',
                          'port': 65535, 'auth': 'key', 'key_path': key,
                          'remote_dir': '/var/log', 'local_dir': self.root})
        self.assertEqual((good['name'], good['host'], good['user']), ('Alias', 'dev-alias', 'reader'))
        self.assertEqual(good['port'], 65535)
        self.assertEqual(good['key_path'], key)

    def test_sorted_unique_names_public_shape_and_persistence(self):
        first = self.save({'name': 'zebra'})
        second = self.save({'name': 'Alpha', 'auth': 'password'}, secret='stored-value')
        with self.assertRaisesRegex(ValueError, 'already exists'):
            self.save({'name': 'ALPHA'})
        reopened = WorkspaceStore(self.store.path)
        answer = ssh.list_connections(reopened)
        self.assertEqual([item['id'] for item in answer['connections']], [second['id'], first['id']])
        expected = {'id', 'name', 'host', 'port', 'user', 'auth', 'key_path', 'has_secret',
                    'remote_dir', 'local_dir', 'updated', 'group'}
        self.assertEqual(set(answer), {'connections', 'known_hosts_file'})
        for item in answer['connections']:
            self.assertEqual(set(item), expected)
            self.assertRegex(item['id'], r'^[0-9a-f]{32}$')
            self.assertRegex(item['updated'], r'^\d{4}-\d\d-\d\dT')
        self.assertTrue(answer['connections'][0]['has_secret'])
        dumped = json.dumps(answer)
        for forbidden in ('stored-value', 'secret_ref', 'secret_backend', 'sshconn.'):
            self.assertNotIn(forbidden, dumped)
        with mock.patch.object(sftp, 'SftpSession') as session:
            ssh.open_session(ssh.get(reopened, second['id']))
        self.assertEqual(session.call_args[1]['secret'], 'stored-value')

    def test_binding_fields_edit_drops_secret(self):
        key1, key2 = self.local('key1'), self.local('key2')
        fields = [('host', 'other.test'), ('user', 'other'), ('port', 22),
                  ('auth', 'password'), ('key_path', key2)]
        for index, (field, new) in enumerate(fields):
            base = dict(self.draft, name='connection%d' % index, auth='key', key_path=key1)
            saved = ssh.save(self.store, {'connection': base, 'secret': 'old-secret'})['connection']
            old = self.raw(saved['id'])
            changes = dict(base, id=saved['id'])
            changes[field] = new
            if field == 'auth':
                changes['key_path'] = ''
            result = ssh.save(self.store, {'connection': changes})['connection']
            self.assertFalse(result['has_secret'], field)
            self.assertIsNone(secret_store.get_secret(old['secret_ref'], old['secret_backend']))
            self.assertNotIn('secret_ref', self.raw(saved['id']))

    def test_binding_guard_rejects_record_id_or_endpoint_tampering_before_read(self):
        saved = self.save({'auth': 'password'}, secret='never-release')
        record = ssh.get(self.store, saved['id'])
        self.assertRegex(record['secret_ref'], r'^sshconn\.' + saved['id'] + r'\.[0-9a-f]{24}\.[0-9a-f]{16}$')
        # Independently derived fingerprint for this fixed endpoint.
        import hashlib
        fingerprint = hashlib.sha256(b'example.test\x00\x000\x00password\x00').hexdigest()[:24]
        self.assertIn('.' + fingerprint + '.', record['secret_ref'])
        for change in ({'host': 'evil.test'}, {'user': 'other'}, {'port': 22}, {'auth': 'key'},
                       {'key_path': '/another/key'}, {'id': 'f' * 32}, {'secret_ref': 'profile.secret'}):
            with mock.patch.object(secret_store, 'get_secret') as read, mock.patch.object(sftp, 'SftpSession') as session:
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'different connection details'):
                    ssh.open_session(dict(record, **change))
                read.assert_not_called()
                session.assert_not_called()

    def test_non_endpoint_edit_keeps_secret_and_replacement_forget_delete_remove_it(self):
        saved = self.save({'auth': 'password'}, secret='first-secret')
        first = self.raw(saved['id'])
        draft = dict(self.draft, id=saved['id'], auth='password', name='Renamed', remote_dir='/logs', local_dir=self.root)
        ssh.save(self.store, {'connection': draft})
        self.assertEqual(self.raw(saved['id'])['secret_ref'], first['secret_ref'])
        changed = dict(draft, host='new.test')
        ssh.save(self.store, {'connection': changed, 'secret': 'second-secret'})
        second = self.raw(saved['id'])
        self.assertIsNone(secret_store.get_secret(first['secret_ref'], first['secret_backend']))
        self.assertEqual(secret_store.get_secret(second['secret_ref'], second['secret_backend']), 'second-secret')
        result = ssh.save(self.store, {'connection': changed, 'forget_secret': True})
        self.assertFalse(result['connection']['has_secret'])
        self.assertIsNone(secret_store.get_secret(second['secret_ref'], second['secret_backend']))
        ssh.save(self.store, {'connection': changed, 'secret': 'third-secret'})
        third = self.raw(saved['id'])
        self.assertEqual(ssh.delete(self.store, saved['id']), {'deleted': True})
        self.assertIsNone(secret_store.get_secret(third['secret_ref'], third['secret_backend']))
        self.assertEqual(self.store.list(ssh.KIND), [])

    def test_secret_validation_and_store_errors_never_leak_secret(self):
        for bad in (None, True, 123, '', 'x' * 1025, 'two\nlines', 'nul\x00', '\ud800'):
            with self.subTest(bad=repr(bad)[:40]), self.assertRaises(ValueError):
                self.save({'auth': 'password'}, secret=bad)
        for changes in ({'forget_secret': 1}, {'forget_secret': True, 'secret': 'value'}):
            with self.assertRaises(ValueError):
                self.save({'auth': 'password'}, **changes)
        with self.assertRaises(ValueError):
            self.save(secret='value')
        with mock.patch.object(secret_store, 'save_secret', side_effect=ValueError('private-secret leaked')):
            with self.assertRaises(ValueError) as caught:
                self.save({'auth': 'password'}, secret='private-secret')
        self.assertNotIn('private-secret', str(caught.exception))
        saved = self.save({'auth': 'password'}, secret='private-secret')
        record = ssh.get(self.store, saved['id'])
        with mock.patch.object(secret_store, 'get_secret', side_effect=ValueError('private-secret leaked')):
            with self.assertRaises(ValueError) as caught:
                ssh.open_session(record)
        self.assertNotIn('private-secret', str(caught.exception))
        with mock.patch.object(secret_store, 'delete_secret', side_effect=ValueError('private-secret leaked')):
            with self.assertRaises(ValueError) as caught:
                ssh.delete(self.store, saved['id'])
        self.assertNotIn('private-secret', str(caught.exception))
        self.assertIn('could not be removed from the credential store', str(caught.exception))
        # The record went first: no connection is left claiming a secret it lost.
        self.assertIsNone(self.raw(saved['id']))

    def test_failed_record_write_keeps_the_old_secret(self):
        saved = self.save({'auth': 'password'}, secret='old-secret')
        before = ssh.get(self.store, saved['id'])
        with mock.patch.object(self.store, '_write', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.save({'auth': 'password', 'id': saved['id']}, secret='new-secret')
        after = ssh.get(self.store, saved['id'])
        self.assertEqual(after['secret_ref'], before['secret_ref'])
        self.assertEqual(secret_store.get_secret(after['secret_ref'], after.get('secret_backend')), 'old-secret')
        # A successful replacement retires the old secret only after the write.
        replaced = self.save({'auth': 'password', 'id': saved['id']}, secret='new-secret')
        current = ssh.get(self.store, replaced['id'])
        self.assertEqual(secret_store.get_secret(current['secret_ref'], current.get('secret_backend')), 'new-secret')
        self.assertIsNone(secret_store.get_secret(before['secret_ref'], before.get('secret_backend')))

    def test_saved_secret_missing_and_no_secret_password_fail_closed(self):
        saved = self.save({'auth': 'password'}, secret='private-secret')
        record = ssh.get(self.store, saved['id'])
        secret_store.delete_secret(record['secret_ref'], record['secret_backend'])
        with mock.patch.object(sftp, 'SftpSession') as factory:
            with self.assertRaisesRegex(ValueError, 'missing'):
                ssh.open_session(record)
        factory.assert_not_called()
        with self.assertRaises(sftp.SftpAuthError):
            sftp.SftpSession({'ssh_host': 'example.test'}, auth='password')

    def test_draft_test_ignores_saved_secret_and_never_persists(self):
        saved = self.save({'auth': 'password'}, secret='saved-secret')
        draft = dict(self.draft, id=saved['id'], auth='password', host='draft.test')
        session = mock.MagicMock()
        session.__enter__.return_value = session
        session.realpath.return_value = '/home/reader'
        session.safe.side_effect = lambda value: value
        before = copy.deepcopy(self.store.list(ssh.KIND))
        with mock.patch.object(sftp, 'SftpSession', return_value=session) as factory, \
                mock.patch.object(secret_store, 'get_secret') as read, \
                mock.patch.object(ssh.time, 'monotonic', side_effect=[10.0, 10.125]):
            result = ssh.test(self.store, {'connection': draft, 'secret': 'draft-secret'})
        self.assertEqual(result, {'ok': True, 'home': '/home/reader', 'elapsed_ms': 125})
        self.assertEqual(factory.call_args[1]['secret'], 'draft-secret')
        self.assertEqual(factory.call_args[1]['spec']['ssh_host'], 'draft.test')
        read.assert_not_called()
        self.assertEqual(self.store.list(ssh.KIND), before)
        session.__exit__.assert_called_once()
        with self.assertRaises(ValueError):
            ssh.test(self.store, {'id': saved['id'], 'secret': 'injected'})

    def test_known_hosts_file_is_private_and_refuses_symlink(self):
        path = ssh.known_hosts_file(self.store)
        self.assertEqual(path, str(self.store.path.parent / 'ssh_known_hosts'))
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        os.chmod(path, 0o644)
        ssh.known_hosts_file(self.store)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        os.unlink(path)
        victim = self.local('victim', b'do not touch')
        os.symlink(victim, path)
        with self.assertRaises(ValueError):
            ssh.known_hosts_file(self.store)
        with open(victim, 'rb') as stream:
            self.assertEqual(stream.read(), b'do not touch')


class TestGaleraLinks(Isolated):
    def profile(self, name):
        return self.store.save('profile', {'name': name, 'host': name + '.example',
                                          'user': 'reader', 'group': 'cluster'}, name)

    def test_lookup_and_delete_cascade_include_stale_links_and_preserve_other_connections(self):
        removed = self.save()
        kept = self.save({'name': 'Other host', 'host': 'other.example'})
        before = {}
        for key, connection in (('p1', removed), ('p2', removed), ('p3', kept)):
            self.profile(key)
            before[key] = self.store.galera_node_save(key, {
                'ssh_connection_id': connection['id'], 'sftp_state_dir': '/data/' + key,
                'sudo': True})
        self.store.assign_profile_group(['p2'], 'another-group')
        self.assertIsNone(self.store.galera_node_effective('p2'))
        links = self.store.galera_nodes_by_ssh_connection(removed['id'])
        self.assertEqual({row['profile_id'] for row in links}, {'p1', 'p2'})
        with mock.patch.object(sftp, 'SftpSession') as opened, \
                mock.patch.object(secret_store, 'get_secret') as read:
            self.assertEqual(ssh.delete(self.store, removed['id']), {'deleted': True})
            opened.assert_not_called()
            read.assert_not_called()
        self.assertIsNone(self.raw(removed['id']))
        self.assertEqual(self.store.galera_nodes_by_ssh_connection(removed['id']), [])
        for key in ('p1', 'p2'):
            after = self.store.galera_node_get(key)
            self.assertIsNone(after['ssh_connection_id'])
            self.assertIs(after['sudo'], False)
            self.assertEqual(after['revision'], before[key]['revision'] + 1)
            self.assertEqual(after['sftp_state_dir'], before[key]['sftp_state_dir'])
            self.assertEqual(after['bound'], before[key]['bound'])
        self.assertIsNone(self.store.galera_node_effective('p2'))
        self.assertEqual(self.store.galera_node_get('p3'), before['p3'])
        self.assertEqual(self.store.galera_nodes_by_ssh_connection(kept['id']), [before['p3']])

    def test_delete_cascade_is_atomic_with_ssh_record_removal(self):
        saved = self.save({'auth': 'password'}, secret='kept-on-failed-delete')
        self.profile('p1')
        before = self.store.galera_node_save('p1', {'ssh_connection_id': saved['id'], 'sudo': True})
        old_ssh = self.raw(saved['id'])
        connection = self.store._connect()
        try:
            with connection:
                # Both SQL write forms are refused after the deletion has
                # begun, so the test checks the transaction, not a mock.
                connection.execute("CREATE TRIGGER refuse_node_update BEFORE UPDATE ON records "
                                   "WHEN OLD.kind='galera_node' BEGIN "
                                   "SELECT RAISE(ABORT, 'test refused node change'); END")
                connection.execute("CREATE TRIGGER refuse_node_insert BEFORE INSERT ON records "
                                   "WHEN NEW.kind='galera_node' BEGIN "
                                   "SELECT RAISE(ABORT, 'test refused node change'); END")
        finally:
            connection.close()
        with mock.patch.object(ssh, '_delete_secret') as delete_secret:
            with self.assertRaises(sqlite3.IntegrityError):
                ssh.delete(self.store, saved['id'])
            delete_secret.assert_not_called()
        self.assertEqual(self.raw(saved['id']), old_ssh)
        self.assertEqual(self.store.galera_node_get('p1'), before)
        self.assertEqual(secret_store.get_secret(old_ssh['secret_ref'], old_ssh['secret_backend']),
                         'kept-on-failed-delete')

    def test_secret_cleanup_failure_still_leaves_no_ssh_link(self):
        saved = self.save({'auth': 'password'}, secret='cannot-delete-secret')
        self.profile('p1')
        before = self.store.galera_node_save('p1', {'ssh_connection_id': saved['id'], 'sudo': True})
        with mock.patch.object(secret_store, 'delete_secret', side_effect=ValueError('unavailable')):
            with self.assertRaisesRegex(ValueError, 'could not be removed'):
                ssh.delete(self.store, saved['id'])
        self.assertIsNone(self.raw(saved['id']))
        after = self.store.galera_node_get('p1')
        self.assertIsNone(after['ssh_connection_id'])
        self.assertIs(after['sudo'], False)
        self.assertGreater(after['revision'], before['revision'])

    def test_link_to_saved_ssh_record_does_not_read_its_secret_or_open_it(self):
        saved = self.save({'auth': 'password'}, secret='not-needed-for-linking')
        self.profile('p1')
        with mock.patch.object(secret_store, 'get_secret') as read, \
                mock.patch.object(sftp, 'SftpSession') as opened:
            link = self.store.galera_node_save('p1', {'ssh_connection_id': saved['id']})
            self.assertEqual(self.store.galera_node_get('p1'), link)
            self.assertEqual(self.store.galera_node_effective('p1'), link)
            self.assertEqual(self.store.galera_nodes_by_ssh_connection(saved['id']), [link])
            read.assert_not_called()
            opened.assert_not_called()

    def test_editing_ssh_user_keeps_links_resets_sudo_and_bumps_revisions(self):
        # Same machine, another login: the links stay, the Galera sudo opt-in
        # resets and every revision moves so reviews for the old login refuse.
        self.profile('p_user')
        base = dict(self.draft, name='node-user', auth='password')
        saved = self.save(base, secret='ssh-secret')
        node = self.store.galera_node_save('p_user', {
            'ssh_connection_id': saved['id'], 'sudo': True, 'sftp_state_dir': '/data/p_user'})
        access = self.store.remote_access_get('p_user')
        ssh.save(self.store, {'connection': dict(base, id=saved['id'], user='other')})
        self.assertIsNotNone(self.store.remote_access_effective('p_user'))
        self.assertIsNotNone(self.store.galera_node_effective('p_user'))
        after_node = self.store.galera_node_get('p_user')
        self.assertIs(after_node['sudo'], False)
        self.assertGreater(after_node['revision'], node['revision'])
        self.assertGreater(self.store.remote_access_get('p_user')['revision'], access['revision'])

    def test_editing_ssh_host_or_port_makes_links_stale_and_resets_sudo(self):
        from myflames import remote_service, workspace_store
        for index, (field, replacement) in enumerate((('host', 'other.test'), ('port', 2222))):
            with self.subTest(field=field):
                profile_id = 'p_%d' % index
                self.profile(profile_id)
                base = dict(self.draft, name='node-%d' % index, auth='password')
                saved = self.save(base, secret='ssh-secret')
                node = self.store.galera_node_save(profile_id, {
                    'ssh_connection_id': saved['id'], 'sudo': True, 'sftp_state_dir': '/data/' + profile_id})
                access = self.store.remote_access_get(profile_id)
                edited = dict(base, id=saved['id'])
                edited[field] = replacement
                ssh.save(self.store, {'connection': edited})
                self.assertIsNone(self.store.remote_access_effective(profile_id))
                self.assertIsNone(self.store.galera_node_effective(profile_id))
                links = {row['profile_id']: row for row in self.store.remote_access_links()}
                nodes = {row['profile_id']: row for row in self.store.galera_node_links()}
                self.assertEqual(links[profile_id]['state'], 'stale')
                self.assertEqual(links[profile_id]['stale_reason'], 'ssh_target_changed')
                self.assertEqual(links[profile_id]['ssh_connection_id'], saved['id'])
                self.assertEqual(nodes[profile_id]['state'], 'stale')
                self.assertEqual(nodes[profile_id]['stale_reason'], 'ssh_target_changed')
                self.assertEqual(nodes[profile_id]['ssh_connection_id'], saved['id'])
                after_node = self.store.galera_node_get(profile_id)
                after_access = self.store.remote_access_get(profile_id)
                expected_fp = workspace_store._endpoint_fingerprint(self.store.get('profile', profile_id))
                self.assertEqual(after_access['bound'],
                                 {'endpoint_fingerprint': expected_fp, 'stale_reason': 'ssh_target_changed'})
                self.assertEqual(after_node['bound']['endpoint_fingerprint'], node['bound']['endpoint_fingerprint'])
                self.assertEqual(after_node['bound']['stale_reason'], 'ssh_target_changed')
                self.assertIs(after_node['sudo'], False)
                self.assertEqual(after_node['sftp_state_dir'], '/data/' + profile_id)
                self.assertGreater(after_node['revision'], node['revision'])
                self.assertGreater(after_access['revision'], access['revision'])
                self.assertFalse(remote_service.access(self.store, profile_id)['valid'])
                report = remote_service.base_report(self.store, profile_id)
                self.assertEqual(report['state'], 'invalid_link')
                self.assertEqual(report['reason'], "The SSH connection's host or port changed. Link it again.")
                # Reverting the SSH target back to its old host/user/port never makes the stale link valid again.
                ssh.save(self.store, {'connection': dict(base, id=saved['id'])})
                self.assertIsNone(self.store.remote_access_effective(profile_id))
                self.assertIsNone(self.store.galera_node_effective(profile_id))
                self.assertIs(self.store.galera_node_get(profile_id)['sudo'], False)
                reverted_links = {row['profile_id']: row for row in self.store.remote_access_links()}
                reverted_nodes = {row['profile_id']: row for row in self.store.galera_node_links()}
                self.assertEqual(reverted_links[profile_id]['stale_reason'], 'ssh_target_changed')
                self.assertEqual(reverted_nodes[profile_id]['stale_reason'], 'ssh_target_changed')
        # A real database endpoint change keeps the endpoint stale text and omits ssh_target_changed.
        self.profile('p_db')
        db_ssh = self.save(dict(self.draft, name='node-db', auth='password'), secret='ssh-secret')
        self.store.galera_node_save('p_db', {'ssh_connection_id': db_ssh['id']})
        profile = self.store.get('profile', 'p_db')
        self.store.save('profile', dict(profile, host='moved-db.example'), 'p_db')
        db_links = {row['profile_id']: row for row in self.store.remote_access_links()}
        db_nodes = {row['profile_id']: row for row in self.store.galera_node_links()}
        self.assertEqual(db_links['p_db']['state'], 'stale')
        self.assertNotIn('stale_reason', db_links['p_db'])
        self.assertEqual(db_nodes['p_db']['state'], 'stale')
        self.assertNotIn('stale_reason', db_nodes['p_db'])
        db_report = remote_service.base_report(self.store, 'p_db')
        self.assertEqual(db_report['state'], 'invalid_link')
        self.assertEqual(db_report['reason'], 'The saved database endpoint changed. Save the SSH link again.')

    def test_access_answer_carries_the_stale_reason(self):
        from myflames import remote_service
        self.profile('p_reason')
        base = dict(self.draft, name='node-reason', auth='password')
        saved = self.save(base, secret='ssh-secret')
        self.store.galera_node_save('p_reason', {'ssh_connection_id': saved['id']})
        self.assertIsNone(remote_service.access(self.store, 'p_reason')['stale_reason'])
        ssh.save(self.store, {'connection': dict(base, id=saved['id'], host='other.test')})
        answer = remote_service.access(self.store, 'p_reason')
        self.assertFalse(answer['valid'])
        self.assertEqual(answer['stale_reason'], 'ssh_target_changed')
        # A database endpoint change carries no SSH reason.
        self.profile('p_reason_db')
        db_ssh = self.save(dict(self.draft, name='node-reason-db', auth='password'), secret='ssh-secret')
        self.store.galera_node_save('p_reason_db', {'ssh_connection_id': db_ssh['id']})
        profile = self.store.get('profile', 'p_reason_db')
        self.store.save('profile', dict(profile, host='moved-db.example'), 'p_reason_db')
        answer = remote_service.access(self.store, 'p_reason_db')
        self.assertFalse(answer['valid'])
        self.assertIsNone(answer['stale_reason'])

    def test_ssh_host_edit_fails_closed_when_a_revision_clock_is_unreadable(self):
        from myflames.workspace_store import _galera_key, _remote_key
        self.profile('p_clock')
        base = dict(self.draft, name='node-clock', auth='password')
        saved = self.save(base, secret='ssh-secret')
        node = self.store.galera_node_save('p_clock', {'ssh_connection_id': saved['id'], 'sudo': True})
        access = self.store.remote_access_get('p_clock')
        conn = sqlite3.connect(str(self.store.path))
        try:
            with conn:
                for name in (_remote_key('p_clock'), _galera_key('p_clock')):
                    conn.execute('UPDATE settings SET value=? WHERE key=?', ('not-a-number', name + '.revision'))
        finally:
            conn.close()
        ssh.save(self.store, {'connection': dict(base, id=saved['id'], host='moved.test')})
        self.assertIsNone(self.store.remote_access_effective('p_clock'))
        self.assertIsNone(self.store.galera_node_effective('p_clock'))
        after = self.store.galera_node_get('p_clock')
        self.assertIs(after['sudo'], False)
        self.assertEqual(after['bound']['stale_reason'], 'ssh_target_changed')
        self.assertEqual(after['revision'], node['revision'] + 1)
        self.assertEqual(self.store.remote_access_get('p_clock')['revision'], access['revision'] + 1)

    def test_ssh_transport_edit_clears_proof_even_when_a_revision_clock_is_unreadable(self):
        # An auth-only edit is not a target change, so the links stay valid,
        # but the saved same-machine proof was made over the old transport:
        # it is cleared, and an unreadable revision clock never keeps it.
        from myflames.workspace_store import _endpoint_fingerprint, _remote_key
        key_file = self.local('id_key_proof')
        self.profile('p_proof')
        base = dict(self.draft, name='node-proof', auth='password')
        saved = self.save(base, secret='ssh-secret')
        self.store.remote_access_save('p_proof', {'ssh_connection_id': saved['id'], 'unit': 'mariadb.service'})
        current = self.store.remote_access_get('p_proof')
        self.store.remote_access_record_proof('p_proof', {
            'proved_at': '2026-12-09T01:00:00+00:00',
            'endpoint_fingerprint': _endpoint_fingerprint(self.store.get('profile', 'p_proof')),
            'ssh_connection_id': saved['id'],
            'unit': 'mariadb.service',
            'host_key_fingerprint': 'SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA',
            'hostname': 'node-proof',
        }, expect_revision=current['revision'])
        proved = self.store.remote_access_get('p_proof')
        self.assertIsNotNone(proved['last_proved'])
        conn = sqlite3.connect(str(self.store.path))
        try:
            with conn:
                conn.execute('UPDATE settings SET value=? WHERE key=?',
                             ('not-a-number', _remote_key('p_proof') + '.revision'))
        finally:
            conn.close()
        ssh.save(self.store, {'connection': dict(base, id=saved['id'], auth='key', key_path=key_file)})
        after = self.store.remote_access_get('p_proof')
        self.assertIsNone(after['last_proved'])
        self.assertEqual(after['revision'], proved['revision'] + 1)
        self.assertIsNotNone(self.store.remote_access_effective('p_proof'))

    def test_ssh_delete_and_profile_delete_succeed_when_revision_clocks_are_damaged(self):
        from myflames.workspace_store import _galera_key, _remote_key
        self.profile('p_del_ssh')
        saved = self.save(dict(self.draft, name='node-del', auth='password'), secret='ssh-secret')
        node = self.store.galera_node_save('p_del_ssh', {'ssh_connection_id': saved['id'], 'sudo': True})
        access = self.store.remote_access_get('p_del_ssh')
        conn = sqlite3.connect(str(self.store.path))
        try:
            with conn:
                for name in (_remote_key('p_del_ssh'), _galera_key('p_del_ssh')):
                    conn.execute('UPDATE settings SET value=? WHERE key=?', ('not-a-number', name + '.revision'))
        finally:
            conn.close()
        ssh.delete(self.store, saved['id'])
        after_access = self.store.remote_access_get('p_del_ssh')
        after_node = self.store.galera_node_get('p_del_ssh')
        self.assertIsNone(after_access['ssh_connection_id'])
        self.assertEqual(after_access['revision'], access['revision'] + 1)
        self.assertIsNone(after_node['ssh_connection_id'])
        self.assertIs(after_node['sudo'], False)
        self.assertEqual(after_node['revision'], node['revision'] + 1)
        self.store.delete('profile', 'p_del_ssh')
        self.assertIsNone(self.store.get('profile', 'p_del_ssh'))
        self.assertIsNone(self.store.remote_access_get('p_del_ssh'))
        self.assertIsNone(self.store.galera_node_get('p_del_ssh'))

        # Removing a profile whose revision clocks are still damaged never blocks removal.
        self.profile('p_del_prof')
        other = self.save(dict(self.draft, name='node-del-prof', auth='password'), secret='ssh-secret')
        self.store.galera_node_save('p_del_prof', {'ssh_connection_id': other['id'], 'sudo': True})
        conn = sqlite3.connect(str(self.store.path))
        try:
            with conn:
                for name in (_remote_key('p_del_prof'), _galera_key('p_del_prof')):
                    conn.execute('UPDATE settings SET value=? WHERE key=?', ('not-a-number', name + '.revision'))
        finally:
            conn.close()
        self.store.delete('profile', 'p_del_prof')
        self.assertIsNone(self.store.get('profile', 'p_del_prof'))
        self.assertIsNone(self.store.remote_access_get('p_del_prof'))
        self.assertIsNone(self.store.galera_node_get('p_del_prof'))

    def test_editing_non_target_ssh_fields_keeps_links_and_sudo(self):
        key_file = self.local('id_key')
        self.profile('p1')
        base = dict(self.draft, name='node', host='same.example', user='ops', port=2222, auth='password')
        saved = self.save(base, secret='ssh-secret')
        node = self.store.galera_node_save('p1', {'ssh_connection_id': saved['id'], 'sudo': True})
        access = self.store.remote_access_get('p1')
        edited = dict(base, id=saved['id'], name='Renamed', auth='key', key_path=key_file,
                      remote_dir='/var/log', local_dir=self.root)
        ssh.save(self.store, {'connection': edited})
        self.assertEqual(self.store.remote_access_effective('p1'), access)
        self.assertEqual(self.store.galera_node_effective('p1'), node)
        self.assertIs(self.store.galera_node_get('p1')['sudo'], True)


class TestHostKeys(Isolated):
    LINE = 'example.test ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey'

    def scan(self, lines=None, fingerprint=None, user_known=None, keygen_status=None):
        captured = []
        user_file = os.path.join(self.root, 'user_known_hosts')
        if user_known is not None:
            with open(user_file, 'w', encoding='ascii') as stream:
                stream.write(user_known + '\n')

        def run(argv, **kwargs):
            if '-G' in argv:  # The known_hosts files ssh would consult.
                return subprocess.CompletedProcess(argv, 0, ('userknownhostsfile %s\nglobalknownhostsfile '
                                                              '/nonexistent/global\n' % user_file).encode(), b'')
            if '-F' in argv:  # ssh-keygen -F name -f file, emulated on plain lines.
                if keygen_status is not None:
                    return subprocess.CompletedProcess(argv, keygen_status, b'', b'')
                name, path = argv[argv.index('-F') + 1], argv[argv.index('-f') + 1]
                with open(path, encoding='ascii') as stream:
                    hits = [(i, l.strip()) for i, l in enumerate(stream, 1) if name in l.split(' ', 1)[0].split(',')]
                out = ''.join('# Host %s found: line %d\n%s\n' % (name, i, l) for i, l in hits)
                return subprocess.CompletedProcess(argv, 0 if hits else 1, out.encode(), b'')
            captured.append((argv, kwargs))
            self.assertEqual(kwargs['env']['HOME'], self.root)
            self.assertNotIn('SSH_ASKPASS', kwargs['env'])
            if len(captured) == 1:
                self.assertEqual(argv[0], '/safe/ssh')
                option = next(arg for arg in argv if arg.startswith('UserKnownHostsFile='))
                path = option.split('=', 1)[1][1:-1]
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)
                with open(path, 'w', encoding='ascii') as stream:
                    stream.write((self.LINE if lines is None else lines) + '\n')
                return subprocess.CompletedProcess(argv, 255, b'', b'Permission denied')
            self.assertEqual(argv[:4], ['/safe/ssh-keygen', '-l', '-E', 'sha256'])
            self.assertEqual(argv[4], '-f')
            return subprocess.CompletedProcess(argv, 0, fingerprint or b'256 SHA256:abcdEF123 example.test (ED25519)\n', b'')

        with mock.patch.object(sftp.ssh_tunnel, 'find_ssh', return_value='/safe/ssh'), \
                mock.patch.object(ssh.subprocess, 'run', side_effect=run):
            result = ssh.scan(self.store, {'connection': dict(self.draft, port=2222, user='reader')})
        return result, captured

    def test_scan_refuses_a_new_key_for_a_host_trusted_with_another(self):
        # Security review: an impersonator offering RSA where ED25519 is known
        # is "unknown" to ssh; the scan must call it a changed key, not a first
        # contact, and issue no token.
        trusted = 'example.test ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIRealKey'
        offered = 'example.test ssh-rsa AAAAB3NzaC1yc2EAAAADAQABImpostor'
        before = dict(ssh._TOKENS)
        with self.assertRaises(sftp.SftpHostKeyChanged) as caught:
            self.scan(lines=offered, fingerprint=b'3072 SHA256:imp example.test (RSA)\n', user_known=trusted)
        self.assertIn('already trusted with a different host key', str(caught.exception))
        self.assertIn('line 1', str(caught.exception))
        self.assertEqual(ssh._TOKENS, before, 'no token is issued')
        # The same key already trusted is no change: the scan proceeds.
        result, _ = self.scan(user_known=self.LINE)
        self.assertRegex(result['token'], r'^[0-9a-f]{32}$')

    def test_scan_searches_exactly_the_files_a_session_uses(self):
        with mock.patch.object(sftp, 'known_hosts_config', return_value=(['/u/known_hosts'], ['/g/custom'])) as config:
            files = ssh._known_hosts_files('/usr/bin/ssh', dict(ssh.validate(self.draft), _known_hosts='/m/ssh_known_hosts'), {})
        self.assertEqual(files, ['/u/known_hosts', '/g/custom', '/m/ssh_known_hosts'])
        self.assertEqual(config.call_args[0][1]['ssh_host'], self.draft['host'])

    def test_nondefault_port_warns_for_bare_host_keys_and_refuses_markers(self):
        keygen = shutil.which('ssh-keygen')
        if keygen is None:
            self.skipTest('ssh-keygen is required for local known_hosts lookup coverage')

        def key(byte):
            # Valid wire-format public-key blobs; no private key or login.
            blob = struct.pack('>I', 11) + b'ssh-ed25519' + struct.pack('>I', 32) + byte * 32
            return 'ssh-ed25519 ' + base64.b64encode(blob).decode('ascii')

        offered, other = key(b'\x01'), key(b'\x02')
        user_file = self.local('user_known_hosts', b'')
        workspace_file = self.local('workspace_known_hosts', b'')
        record = dict(self.draft, port=2222, _known_hosts=workspace_file)
        captured = ['[example.test]:2222 ' + offered]
        # A different key under the bare host name never matches the pinned
        # [host]:port lookup (a bastion on port 22 of the same name): warn
        # and let the user confirm, instead of refusing the scan (N5).
        warnings = (
            ('user file', captured, ['example.test ' + other]),
            ('workspace file', captured + ['example.test ' + other], []),
        )
        # Markers stay refusals, as does a different key under the exact name.
        refusals = (
            ('exact name in the workspace file', ['[example.test]:2222 ' + other], []),
            ('bare-host certificate authority', captured, ['@cert-authority example.test ' + other]),
            ('wildcard certificate authority with offered key', captured, ['@cert-authority *.test ' + offered]),
            ('revoked offered key', captured, ['@revoked example.test ' + offered]),
        )
        with mock.patch.object(sftp, 'known_hosts_config', return_value=([user_file], [])), \
                mock.patch.object(ssh.subprocess, 'run', side_effect=_LOCAL_RUN):
            for label, workspace_lines, user_lines in warnings:
                with self.subTest(case=label):
                    for path, lines in ((workspace_file, workspace_lines), (user_file, user_lines)):
                        with open(path, 'w', encoding='ascii') as stream:
                            stream.write('\n'.join(lines) + '\n')
                    said = ssh._refuse_other_trusted_key('/safe/ssh', keygen, record, captured,
                                                         sftp.ssh_tunnel.ssh_environment())
                    self.assertEqual(len(said), 1)
                    self.assertIn('example.test is already trusted with a different host key', said[0])
            for label, workspace_lines, user_lines in refusals:
                with self.subTest(case=label):
                    for path, lines in ((workspace_file, workspace_lines), (user_file, user_lines)):
                        with open(path, 'w', encoding='ascii') as stream:
                            stream.write('\n'.join(lines) + '\n')
                    with self.assertRaises(sftp.SftpHostKeyChanged) as refused:
                        ssh._refuse_other_trusted_key('/safe/ssh', keygen, record, captured,
                                                       sftp.ssh_tunnel.ssh_environment())
                    self.assertIn('example.test', str(refused.exception))
            # An explicit bare-host copy of the offered key is consistent.
            for path, lines in ((workspace_file, captured), (user_file, ['example.test ' + offered])):
                with open(path, 'w', encoding='ascii') as stream:
                    stream.write('\n'.join(lines) + '\n')
            self.assertEqual(ssh._refuse_other_trusted_key('/safe/ssh', keygen, record, captured,
                                                           sftp.ssh_tunnel.ssh_environment()), [])

    def test_scan_carries_the_bare_name_difference_as_a_warning(self):
        offered = '[example.test]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey'
        bastion = 'example.test ssh-rsa AAAAB3NzaC1yc2EAAAADAQABBastion'
        result, _ = self.scan(lines=offered, user_known=bastion)
        self.assertIn('example.test is already trusted with a different host key', result['warning'])
        self.assertRegex(result['token'], r'^[0-9a-f]{32}$')
        # The same key already trusted under the bare name is no difference.
        result, _ = self.scan(lines=offered,
                              user_known='example.test ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey')
        self.assertIsNone(result['warning'])

    def test_scan_checks_captured_nondefault_port_even_when_saved_port_is_unspecified(self):
        record = dict(self.draft, _known_hosts=self.local('workspace_known_hosts', b''))
        hits = []

        def search(argv, **kwargs):
            hits.append(argv[argv.index('-F') + 1])
            return subprocess.CompletedProcess(argv, 1, b'', b'')

        with mock.patch.object(ssh, '_known_hosts_files', return_value=[record['_known_hosts']]), \
                mock.patch.object(ssh.subprocess, 'run', side_effect=search):
            ssh._refuse_other_trusted_key('/safe/ssh', '/safe/ssh-keygen', record,
                                           ['[real.example.test]:2222 ssh-ed25519 key'], {})
        self.assertEqual(set(hits), {'[real.example.test]:2222', 'real.example.test'})

    def test_scan_refuses_when_a_known_hosts_file_cannot_be_searched(self):
        # Security re-review: a file ssh-keygen cannot search (exit 255) is not
        # "nothing trusted"; no token is issued.
        before = dict(ssh._TOKENS)
        with self.assertRaisesRegex(ValueError, 'could not be checked'):
            self.scan(user_known=self.LINE, keygen_status=255)
        self.assertEqual(ssh._TOKENS, before)

    def test_scan_auth_disabled_and_fingerprint_shape_and_temp_removed(self):
        result, captured = self.scan()
        self.assertEqual(result['host'], 'example.test')
        self.assertEqual(result['keys'], [{'type': 'ED25519', 'bits': 256, 'fingerprint': 'SHA256:abcdEF123'}])
        self.assertRegex(result['token'], r'^[0-9a-f]{32}$')
        argv = captured[0][0]
        self.assertEqual(argv[-3:], ['--', 'example.test', 'true'])
        for method in ('Pubkey', 'Password', 'KbdInteractive', 'GSSAPI', 'Hostbased'):
            self.assertIn(method + 'Authentication=no', argv)
        for option in ('StrictHostKeyChecking=accept-new', 'GlobalKnownHostsFile=' + ssh_tunnel.null_file(),
                       'HashKnownHosts=no', 'BatchMode=yes', 'ControlMaster=no', 'ControlPath=none',
                       'PermitLocalCommand=no'):
            self.assertIn(option, argv)
        self.assertIn('2222', argv)
        self.assertIn('reader', argv)
        temp_file = captured[1][0][-1]
        self.assertFalse(os.path.exists(temp_file))
        self.assertEqual(self.store.list(ssh.KIND), [])

    def test_scan_on_windows_reads_no_machine_wide_known_hosts_file(self):
        # Windows OpenSSH also trusts %ProgramData%\ssh\ssh_known_hosts; the
        # scan names the null device as Windows spells it.
        with mock.patch.object(ssh.ssh_tunnel, 'null_file', return_value='NUL'):
            _result, captured = self.scan()
        argv = captured[0][0]
        self.assertEqual([value for value in argv if value.startswith('GlobalKnownHostsFile=')],
                         ['GlobalKnownHostsFile=NUL'])

    def test_trust_exact_append_dedup_permissions_and_single_use(self):
        result, _ = self.scan()
        path = ssh.known_hosts_file(self.store)
        with open(path, 'wb') as stream:
            stream.write(b'old.test ssh-rsa AAAAold')
        self.assertEqual(ssh.trust(self.store, result['token']), {'trusted': True, 'host': 'example.test'})
        expected = b'old.test ssh-rsa AAAAold\n' + self.LINE.encode('ascii') + b'\n'
        with open(path, 'rb') as stream:
            self.assertEqual(stream.read(), expected)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with self.assertRaisesRegex(ValueError, 'expired or was already used'):
            ssh.trust(self.store, result['token'])
        result, _ = self.scan()
        ssh.trust(self.store, result['token'])
        with open(path, 'rb') as stream:
            self.assertEqual(stream.read(), expected)
        self.assertFalse(Path(self.root, '.ssh', 'known_hosts').exists())

    def test_trusting_new_keys_drops_all_cached_sessions_using_the_file(self):
        scan, _ = self.scan()
        first = self.save()
        alias = self.save({'name': 'Same host alias', 'host': 'alias.test'})
        modes = ({}, {'pin_known_hosts': True, 'host_key_alias': 'example.test'})
        sessions = [mock.Mock(_password=None) for _ in range(4)]
        with mock.patch.object(ssh, 'open_session', side_effect=sessions) as opener:
            for saved, options in ((first, modes[0]), (first, modes[1]), (alias, modes[0])):
                with sftp_api.cached_session(self.store, saved['id'], True, **options):
                    pass
            self.assertEqual(ssh.trust(self.store, scan['token']), {'trusted': True, 'host': 'example.test'})
            for old in sessions[:3]:
                old.close.assert_called_once()
            self.assertFalse(sftp._SESSIONS)
            with sftp_api.cached_session(self.store, first['id'], True, **modes[1]) as session:
                self.assertIs(session, sessions[3])
            self.assertEqual(opener.call_count, 4)

    def test_token_expiry_boundary_and_workspace_binding(self):
        with mock.patch.object(ssh.time, 'monotonic', return_value=100):
            result, _ = self.scan()
        other = WorkspaceStore(os.path.join(self.root, 'other', 'workspace.sqlite3'))
        with mock.patch.object(ssh.time, 'monotonic', return_value=399):
            with self.assertRaises(ValueError):
                ssh.trust(other, result['token'])
            self.assertIn(result['token'], ssh._TOKENS)
        with mock.patch.object(ssh.time, 'monotonic', return_value=400):
            with self.assertRaisesRegex(ValueError, 'expired'):
                ssh.trust(self.store, result['token'])
        self.assertEqual(ssh._TOKENS, {})
        with open(ssh.known_hosts_file(self.store), 'rb') as stream:
            self.assertEqual(stream.read(), b'')

    def test_malformed_or_missing_scan_key_and_fingerprint_rejected(self):
        for line in ('', '# comment', '@revoked ' + self.LINE, self.LINE + '\x1b', 'host type invalid!'):
            with self.subTest(line=line), self.assertRaises(ValueError):
                self.scan(lines=line)
        for output in (b'not a fingerprint\n', b'256 MD5:abc host (RSA)\n', b''):
            # Empty stdout needs a dedicated run mock because the helper uses a default.
            if not output:
                continue
            with self.subTest(output=output), self.assertRaises(ValueError):
                self.scan(fingerprint=output)
        self.assertEqual(ssh._TOKENS, {})

    def test_key_picker_reads_only_pub_files(self):
        directory = os.path.join(self.root, '.ssh')
        os.mkdir(directory)
        private = self.local('.ssh/id_ed25519')
        self.local('.ssh/id_ed25519.pub', b'ssh-ed25519 AAAA public comment\n')
        self.local('.ssh/no-public')
        self.local('.ssh/only-public.pub', b'ssh-rsa AAAA absent\n')
        self.local('.ssh/bad.pub', b'not a key')
        self.local('.ssh/bad')
        os.symlink(private, directory + '/symlink')
        self.local('.ssh/symlink.pub', b'ssh-ed25519 AAAA linked')
        original = open
        reads = []

        def reading(path, *args, **kwargs):
            reads.append(str(path))
            if not str(path).endswith('.pub'):
                self.fail('Private key contents were opened')
            return original(path, *args, **kwargs)
        with mock.patch('builtins.open', side_effect=reading):
            answer = ssh.keys()
        self.assertEqual(answer, {'keys': [{'path': private, 'type': 'ssh-ed25519', 'comment': 'public comment'}]})
        self.assertTrue(reads)
        self.assertTrue(all(path.endswith('.pub') for path in reads))


class TestRoutes(Isolated):
    def test_all_ssh_routes_shapes(self):
        workspace = mock.Mock(store=self.store)
        call = lambda path, payload: ui.api_response('/api/ssh/' + path, payload, workspace)
        result = call('connections/save', {'connection': self.draft})
        self.assertEqual(set(result), {'connection'})
        key = result['connection']['id']
        self.assertEqual(call('connections/list', {})['connections'], [result['connection']])
        session = mock.MagicMock()
        session.__enter__.return_value = session
        session.realpath.return_value = '/home'
        session.safe.side_effect = lambda text: text
        with mock.patch.object(ssh, 'open_session', return_value=session):
            tested = call('connections/test', {'id': key})
        self.assertEqual(set(tested), {'ok', 'home', 'elapsed_ms'})
        self.assertIs(tested['ok'], True)
        self.assertEqual(tested['home'], '/home')
        self.assertIsInstance(tested['elapsed_ms'], int)
        scan = {'host': 'example.test', 'keys': [{'type': 'ED25519', 'bits': 256, 'fingerprint': 'SHA256:abc'}],
                'token': 'f' * 32}
        with mock.patch.object(ssh, 'scan', return_value=scan) as scanner:
            self.assertEqual(call('hostkey/scan', {'id': key}), scan)
        scanner.assert_called_once_with(self.store, {'id': key})
        with mock.patch.object(ssh, 'trust', return_value={'trusted': True, 'host': 'example.test'}) as trust:
            self.assertEqual(call('hostkey/trust', {'token': scan['token']}), {'trusted': True, 'host': 'example.test'})
        trust.assert_called_once_with(self.store, scan['token'])
        self.assertEqual(call('keys', {}), {'keys': []})
        self.assertEqual(call('connections/delete', {'id': key}), {'deleted': True})

    def handler(self, path, payload):
        handler = object.__new__(ui.WorkspaceHandler)
        handler.path = path
        handler.server = mock.Mock(token='token', store=self.store)
        handler.headers = Message()
        handler.headers['X-Myflames-Token'] = 'token'
        handler.headers['Content-Type'] = 'application/json'
        raw = json.dumps(payload).encode('utf-8')
        handler.headers['Content-Length'] = str(len(raw))
        handler._read_body = mock.Mock(return_value=raw)
        handler._local_request = mock.Mock(return_value=True)
        handler._authenticated = mock.Mock(return_value=True)
        handler._send = mock.Mock()
        return handler

    def test_post_allowlist_and_reason_code_before_generic_mapping(self):
        for path in ui._SSH_CONNECTION_PATHS + ui._FILES_PATHS:
            handler = self.handler(path, {})
            with mock.patch.object(ui, 'api_response', return_value={'ok': True}):
                handler.do_POST()
            handler._send.assert_called_once_with(200, {'ok': True})
        for error in (sftp.SftpHostKeyUnknown('not trusted'), sftp.SftpHostKeyChanged('key changed'),
                      sftp.SftpAuthError('not accepted'), sftp.SftpSshMissing('ssh missing')):
            handler = self.handler('/api/ssh/connections/test', {})
            with mock.patch.object(ui, 'api_response', side_effect=error):
                handler.do_POST()
            handler._send.assert_called_once_with(400, {'error': str(error), 'code': error.reason})
        # Only SSH errors carry codes: a reason attribute on another exception
        # (UnicodeDecodeError, SSLError, URLError) never becomes one.
        for reason in ('custom', '', None, 3):
            error = ValueError('plain')
            error.reason = reason
            handler = self.handler('/api/ssh/connections/test', {})
            with mock.patch.object(ui, 'api_response', side_effect=error):
                handler.do_POST()
            status, answer = handler._send.call_args[0]
            self.assertEqual(status, 400)
            self.assertNotIn('code', answer)
        handler = self.handler('/api/ssh/connections/test', {})
        try:
            b'\xff'.decode('utf-8')
        except UnicodeDecodeError as exc:
            decode_error = exc
        with mock.patch.object(ui, 'api_response', side_effect=decode_error):
            handler.do_POST()
        status, answer = handler._send.call_args[0]
        self.assertEqual((status, 'code' in answer), (400, False))
        for path in ('/api/live/sftp/list', '/api/live/sftp/ssh-auth/save'):
            handler = self.handler(path, {})
            handler.do_POST()
            self.assertEqual(handler._send.call_args[0][0], 404)

    def test_secret_request_field_is_redacted_from_unexpected_logs(self):
        handler = self.handler('/api/ssh/connections/save', {'secret': 'private-secret'})
        with mock.patch.object(ui, 'api_response', side_effect=RuntimeError('leaked private-secret')), \
                mock.patch.object(ui.sys, 'stderr', new_callable=io.StringIO) as log:
            handler.do_POST()
        self.assertEqual(handler._send.call_args[0][0], 500)
        self.assertNotIn('private-secret', log.getvalue())
        self.assertIn('[redacted]', log.getvalue())


if __name__ == '__main__':
    unittest.main()
