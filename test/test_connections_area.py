"""Connections area backend: SSH topology members and the Remote management link list.

Real store, handler authentication and dispatch; no server, SSH or SFTP session
is ever opened (every transport seam raises). Temporary HOME, vault backend.
"""
from contextlib import closing
from email.message import Message
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import types
import unittest
from unittest import mock

from myflames import connector, galera_host, remote_service, secret_store, sftp, ssh_connections, ui
from myflames.connection_groups import GROUP_MAX_SSH_MEMBERS
from myflames.workspace_store import WorkspaceStore

GROUP_SAVE = '/api/profiles/groups/save'
GROUP_DELETE = '/api/profiles/groups/delete'
LINKS = '/api/remote/access/list'


class ConnectionsAreaBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myflames-connections-area-')
        self.addCleanup(self.temp.cleanup)
        root = os.path.realpath(self.temp.name)
        environment = mock.patch.dict(os.environ, HOME=root, USERPROFILE=root, MYFLAMES_SSH_HOME=root,
                                      MYFLAMES_SECRET_BACKEND='vault')
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop('MYFLAMES_VAULT_PASSPHRASE', None)
        self.store = WorkspaceStore(Path(root) / 'private' / 'workspace.sqlite3')
        self.workspace = types.SimpleNamespace(store=self.store, origin='http://127.0.0.1:12345',
                                              token='connections-area-token', cookie_name='session',
                                              session_secret='connections-area-session')
        refuse = AssertionError('The Connections area must not open a session.')
        for patcher in (mock.patch.object(connector, 'MySQLConnection', side_effect=refuse),
                        mock.patch.object(galera_host, 'run', side_effect=refuse),
                        mock.patch.object(sftp, 'SftpSession', side_effect=refuse),
                        mock.patch.object(ssh_connections.subprocess, 'run', side_effect=refuse)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def profile(self, key, group='', **changes):
        value = dict(name=key, host=key + '.example', user='reader', port=3306)
        if group:
            value['group'] = group
        value.update(changes)
        return self.store.save('profile', value, key, password='database-password-' + key, remember=True)

    def ssh(self, name, **changes):
        value = dict(name=name, host=name.lower().replace(' ', '-') + '.example', user='operator', auth='agent')
        value.update(changes)
        secret = value.pop('secret', None)
        payload = {'connection': value}
        if secret is not None:
            payload['secret'] = secret
        return ssh_connections.save(self.store, payload)['connection']

    def call(self, path, payload):
        return ui.api_response(path, payload, self.workspace)

    def request(self, path, payload, overrides=None):
        """Real handler authentication, allowlist and error shape without a socket."""
        raw = json.dumps(payload).encode('utf-8')
        handler = object.__new__(ui.WorkspaceHandler)
        handler.server, handler.command, handler.path = self.workspace, 'POST', path
        headers = {'Host': '127.0.0.1:12345', 'Origin': self.workspace.origin,
                   'Cookie': 'session=' + self.workspace.session_secret,
                   'X-Myflames-Token': self.workspace.token, 'Content-Type': 'application/json',
                   'Content-Length': str(len(raw))}
        headers.update(overrides or {})
        handler.headers = Message()
        for key, value in headers.items():
            handler.headers[key] = value
        handler._read_body = lambda size: raw
        replies = []
        handler._send = lambda status, body: replies.append((status, body))
        handler.do_POST()
        self.assertEqual(len(replies), 1)
        return replies[0]

    def groups(self):
        """{ssh id: topology} from the public list."""
        return {item['id']: item['group'] for item in ssh_connections.list_connections(self.store)['connections']}

    def snapshot(self):
        with closing(sqlite3.connect(str(self.store.path))) as conn:
            return conn.execute("SELECT id, kind, updated, payload FROM records "
                                "WHERE kind IN ('profile', 'ssh_connection') ORDER BY id").fetchall()

    def assert_secret_free(self, answer):
        dumped = json.dumps(answer)
        for forbidden in ('secret_ref', 'sshconn.', 'database-password', 'ssh-secret-value',
                          'known_hosts', 'endpoint_fingerprint', 'sudo'):
            self.assertNotIn(forbidden, dumped)


class SshTopologyFieldTests(ConnectionsAreaBase):
    def test_list_returns_group_on_every_connection(self):
        self.profile('db1')
        first = self.ssh('Alpha')
        second = self.ssh('Beta')
        listed = self.request('/api/ssh/connections/list', {})
        self.assertEqual(listed[0], 200)
        self.assertEqual([(item['id'], item['group']) for item in listed[1]['connections']],
                         [(first['id'], ''), (second['id'], '')])
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [second['id']]})
        listed = self.request('/api/ssh/connections/list', {})[1]['connections']
        self.assertEqual([(item['id'], item['group']) for item in listed],
                         [(first['id'], ''), (second['id'], 'Prod')])
        # Without a topology the record stores no group at all.
        with closing(sqlite3.connect(str(self.store.path))) as conn:
            payload = json.loads(conn.execute('SELECT payload FROM records WHERE id=?', (first['id'],)).fetchone()[0])
        self.assertNotIn('group', payload)

    def test_ssh_save_refuses_group_and_an_edit_keeps_the_stored_group(self):
        self.profile('db1')
        saved = self.ssh('Alpha')
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [saved['id']]})
        before = self.snapshot()
        for payload in ({'connection': dict(name='Alpha', host='alpha.example', auth='agent', group='Other')},
                        {'connection': dict(name='Alpha', host='alpha.example', auth='agent', id=saved['id'],
                                            group='')},
                        {'connection': dict(name='Alpha', host='alpha.example', auth='agent', id=saved['id']),
                         'group': 'Other'}):
            with self.subTest(payload=payload):
                status, body = self.request('/api/ssh/connections/save', payload)
                self.assertEqual(status, 400, body)
                self.assertEqual(set(body), {'error'})
        self.assertEqual(self.snapshot(), before)
        edited = ssh_connections.save(self.store, {'connection': dict(
            id=saved['id'], name='Alpha renamed', host='other.example', user='admin', auth='agent')})['connection']
        self.assertEqual(edited['group'], 'Prod')
        self.assertEqual(edited['name'], 'Alpha renamed')
        self.assertEqual(self.groups(), {saved['id']: 'Prod'})

    def test_an_edit_reads_the_group_inside_its_write_transaction(self):
        # A topology change that commits between the edit's validation read
        # and its write must survive the edit.
        self.profile('db1')
        saved = self.ssh('Alpha')
        original = ssh_connections.get

        def get_then_join(store, key):
            record = original(store, key)
            store.save_connection_group('Prod', ['db1'], ssh_ids=[saved['id']])
            return record

        with mock.patch.object(ssh_connections, 'get', side_effect=get_then_join):
            ssh_connections.save(self.store, {'connection': dict(
                id=saved['id'], name='Alpha', host='alpha.example', auth='agent')})
        self.assertEqual(self.groups(), {saved['id']: 'Prod'})

    def test_transport_record_is_unchanged_by_topology_membership(self):
        self.profile('db1')
        saved = self.ssh('Alpha')
        before = ssh_connections.get(self.store, saved['id'])
        self.assertNotIn('group', before)
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [saved['id']]})
        self.assertEqual(ssh_connections.get(self.store, saved['id']), before)
        self.call(GROUP_DELETE, {'name': 'Prod'})
        self.assertEqual(ssh_connections.get(self.store, saved['id']), before)

    def test_deleting_an_ssh_connection_removes_it_from_its_topology(self):
        self.profile('db1')
        gone = self.ssh('Alpha')
        kept = self.ssh('Beta')
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [gone['id'], kept['id']]})
        self.assertEqual(self.request('/api/ssh/connections/delete', {'id': gone['id']}), (200, {'deleted': True}))
        self.assertEqual(self.groups(), {kept['id']: 'Prod'})
        self.assertIsNone(self.store.get('ssh_connection', gone['id']))
        # Recreating a connection with the same details never restores membership.
        again = self.ssh('Alpha')
        self.assertEqual(self.groups()[again['id']], '')
        self.assertEqual(self.store.get('profile', 'db1')['group'], 'Prod')


class TopologySaveTests(ConnectionsAreaBase):
    def setUp(self):
        super(TopologySaveTests, self).setUp()
        self.profile('db1')
        self.profile('db2')
        self.a = self.ssh('Alpha')
        self.b = self.ssh('Beta')
        self.c = self.ssh('Gamma', auth='password', secret='ssh-secret-value')

    def test_ssh_ids_set_exact_membership_and_response_lists_ssh_connections(self):
        result = self.call(GROUP_SAVE, {'name': ' Prod ', 'profile_ids': ['db1'],
                                        'ssh_ids': [self.a['id'], self.c['id']]})
        self.assertEqual(result['name'], 'Prod')
        self.assertEqual(result['ssh_connections'], ssh_connections.list_connections(self.store)['connections'])
        self.assertEqual({item['id']: item['group'] for item in result['ssh_connections']},
                         {self.a['id']: 'Prod', self.b['id']: '', self.c['id']: 'Prod'})
        self.assertEqual([group['name'] for group in result['groups']], ['Prod'])
        self.assertEqual(result['groups'][0]['profile_ids'], ['db1'])
        self.assert_secret_free(result)
        # A list replaces the members: c leaves, b joins.
        result = self.call(GROUP_SAVE, {'name': 'Prod', 'previous_name': 'Prod', 'profile_ids': ['db1'],
                                        'ssh_ids': [self.b['id']]})
        self.assertEqual(self.groups(), {self.a['id']: '', self.b['id']: 'Prod', self.c['id']: ''})
        # An empty list removes every SSH member.
        self.call(GROUP_SAVE, {'name': 'Prod', 'previous_name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': []})
        self.assertEqual(set(self.groups().values()), {''})
        # The SSH secret survived every membership change.
        record = ssh_connections.get(self.store, self.c['id'])
        self.assertEqual(secret_store.get_secret(record['secret_ref'], record.get('secret_backend')),
                         'ssh-secret-value')

    def test_without_ssh_ids_membership_stays_and_a_rename_moves_it(self):
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.a['id']]})
        result = self.call(GROUP_SAVE, {'name': 'Prod', 'previous_name': 'Prod', 'profile_ids': ['db1', 'db2']})
        self.assertEqual(self.groups()[self.a['id']], 'Prod')
        self.assertIn('ssh_connections', result)
        result = self.call(GROUP_SAVE, {'name': 'Production', 'previous_name': 'Prod', 'profile_ids': ['db1']})
        self.assertEqual(self.groups(), {self.a['id']: 'Production', self.b['id']: '', self.c['id']: ''})
        self.assertEqual({item['id']: item['group'] for item in result['ssh_connections']}, self.groups())
        self.assertEqual(self.store.get('profile', 'db2')['group'], '')

    def test_a_rename_with_ssh_ids_clears_unlisted_members_of_the_old_name(self):
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.a['id'], self.b['id']]})
        self.call(GROUP_SAVE, {'name': 'Production', 'previous_name': 'Prod', 'profile_ids': ['db1'],
                               'ssh_ids': [self.b['id'], self.c['id']]})
        self.assertEqual(self.groups(), {self.a['id']: '', self.b['id']: 'Production', self.c['id']: 'Production'})

    def test_an_ssh_connection_belongs_to_one_topology(self):
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.a['id'], self.b['id']]})
        self.call(GROUP_SAVE, {'name': 'Staging', 'profile_ids': ['db2'], 'ssh_ids': [self.a['id']]})
        self.assertEqual(self.groups(), {self.a['id']: 'Staging', self.b['id']: 'Prod', self.c['id']: ''})
        # Other topologies' SSH members are never touched by an edit.
        self.call(GROUP_SAVE, {'name': 'Staging', 'previous_name': 'Staging', 'profile_ids': ['db2'], 'ssh_ids': []})
        self.assertEqual(self.groups(), {self.a['id']: '', self.b['id']: 'Prod', self.c['id']: ''})

    def test_sixteen_ssh_members_are_accepted_and_seventeen_refused(self):
        many = [self.ssh('Host %02d' % index)['id'] for index in range(GROUP_MAX_SSH_MEMBERS + 1)]
        self.assertEqual(GROUP_MAX_SSH_MEMBERS, 16)
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, 'at most 16 SSH connections'):
            self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': many})
        self.assertEqual(self.snapshot(), before)
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': many[:16]})
        self.assertEqual(sorted(key for key, group in self.groups().items() if group == 'Prod'), sorted(many[:16]))

    def test_abuse_bad_ssh_ids_and_fields_change_nothing(self):
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.a['id']]})
        before = self.snapshot()
        unknown = 'f' * 32
        bad = [
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.b['id'], unknown]},
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.b['id'], self.b['id']]},
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.b['id'], 7]},
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [None]},
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [[self.b['id']]]},
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [{'id': self.b['id']}]},
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.b['id'].upper()]},
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': ['db2']},
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': self.b['id']},
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': None},
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': {self.b['id']: True}},
            # A topology needs a database connection: SSH members alone are refused.
            {'name': 'Prod', 'profile_ids': [], 'ssh_ids': [self.b['id']]},
            {'name': 'SshOnly', 'ssh_ids': [self.b['id']]},
            # An SSH connection is not a database member.
            {'name': 'Prod', 'profile_ids': [self.b['id']], 'ssh_ids': []},
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.b['id']], 'ssh_connections': []},
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.b['id']], 'group': 'Other'},
            {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_members': [self.b['id']]},
        ]
        for payload in bad:
            with self.subTest(payload=payload):
                status, body = self.request(GROUP_SAVE, payload)
                self.assertEqual(status, 400, body)
                self.assertEqual(set(body), {'error'})
                self.assertEqual(self.snapshot(), before)
        for payload in ({'name': 'Prod', 'ssh_ids': []}, {'name': 'Prod', 'ssh_connections': []}):
            with self.subTest(delete=payload):
                self.assertEqual(self.request(GROUP_DELETE, payload)[0], 400)
                self.assertEqual(self.snapshot(), before)

    def test_failure_in_the_middle_leaves_profiles_and_ssh_records_unchanged(self):
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.a['id']]})
        before = self.snapshot()
        original = WorkspaceStore._write_ssh_group
        calls = []

        def fail_on_second(conn, key, value, group):
            calls.append(key)
            if len(calls) == 2:
                raise OSError('disk full')
            return original(conn, key, value, group)

        with mock.patch.object(WorkspaceStore, '_write_ssh_group', side_effect=fail_on_second):
            with self.assertRaises(OSError):
                self.call(GROUP_SAVE, {'name': 'Production', 'previous_name': 'Prod', 'profile_ids': ['db1', 'db2'],
                                       'ssh_ids': [self.b['id'], self.c['id']]})
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(self.snapshot(), before)
        # Joining b and then failing to clear a keeps a, b and the profiles.
        calls[:] = []
        with mock.patch.object(WorkspaceStore, '_write_ssh_group', side_effect=fail_on_second):
            with self.assertRaises(OSError):
                self.call(GROUP_SAVE, {'name': 'Prod', 'previous_name': 'Prod', 'profile_ids': ['db1', 'db2'],
                                       'ssh_ids': [self.b['id']]})
        self.assertEqual(calls, [self.b['id'], self.a['id']])
        self.assertEqual(self.snapshot(), before)
        # A failure in the delete leaves both kinds too.
        with mock.patch.object(WorkspaceStore, '_write_ssh_group', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.call(GROUP_DELETE, {'name': 'Prod'})
        self.assertEqual(self.snapshot(), before)

    def test_delete_clears_ssh_members_and_lists_ssh_connections(self):
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.a['id'], self.c['id']]})
        self.call(GROUP_SAVE, {'name': 'Staging', 'profile_ids': ['db2'], 'ssh_ids': [self.b['id']]})
        status, result = self.request(GROUP_DELETE, {'name': 'Prod'})
        self.assertEqual(status, 200, result)
        self.assertTrue(result['deleted'])
        self.assertEqual({item['id']: item['group'] for item in result['ssh_connections']},
                         {self.a['id']: '', self.b['id']: 'Staging', self.c['id']: ''})
        self.assertEqual(result['ssh_connections'], ssh_connections.list_connections(self.store)['connections'])
        self.assertEqual([group['name'] for group in result['groups']], ['Staging'])
        self.assertEqual(self.store.get('profile', 'db1')['group'], '')
        self.assertTrue(self.store.get('profile', 'db1')['has_saved_password'])
        self.assertIsNotNone(ssh_connections.get(self.store, self.c['id']).get('secret_ref'))
        self.assert_secret_free(result)

    def test_save_over_http_uses_the_allowlist_and_authentication(self):
        payload = {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.a['id']]}
        for override in ({'Origin': 'https://evil.test'}, {'Cookie': ''}, {'X-Myflames-Token': 'wrong'}):
            with self.subTest(override=override):
                self.assertEqual(self.request(GROUP_SAVE, payload, override)[0], 403)
        self.assertEqual(self.groups()[self.a['id']], '')
        status, result = self.request(GROUP_SAVE, payload)
        self.assertEqual(status, 200, result)
        self.assertEqual(self.groups()[self.a['id']], 'Prod')
        self.assert_secret_free(result)


class LoneSshMemberTests(ConnectionsAreaBase):
    """A topology needs a database connection; when the last one leaves, SSH members leave too."""

    def setUp(self):
        super(LoneSshMemberTests, self).setUp()
        self.profile('db1')
        self.profile('db2')
        self.a = self.ssh('Alpha')
        self.b = self.ssh('Beta')
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [self.a['id']]})
        self.call(GROUP_SAVE, {'name': 'Staging', 'profile_ids': ['db2'], 'ssh_ids': [self.b['id']]})

    def test_deleting_the_last_database_member(self):
        self.call('/api/profiles/delete', {'id': 'db1'})
        self.assertEqual(self.groups(), {self.a['id']: '', self.b['id']: 'Staging'})

    def test_moving_the_last_database_member_by_profile_save(self):
        self.profile('db1', group='Staging')
        self.assertEqual(self.groups(), {self.a['id']: '', self.b['id']: 'Staging'})

    def test_moving_the_last_database_member_by_group_assignment(self):
        self.call('/api/profiles/group', {'profile_ids': ['db2'], 'group': 'Prod'})
        self.assertEqual(self.groups(), {self.a['id']: 'Prod', self.b['id']: ''})

    def test_moving_the_last_database_member_into_another_topology(self):
        self.call(GROUP_SAVE, {'name': 'Prod', 'previous_name': 'Prod', 'profile_ids': ['db1', 'db2']})
        self.assertEqual(self.groups(), {self.a['id']: 'Prod', self.b['id']: ''})

    def test_a_staying_database_member_keeps_ssh_members(self):
        self.call(GROUP_SAVE, {'name': 'Prod', 'previous_name': 'Prod', 'profile_ids': ['db1', 'db2']})
        self.profile('db3', group='Prod')
        self.call('/api/profiles/delete', {'id': 'db1'})
        self.assertEqual(self.groups()[self.a['id']], 'Prod')


class RemoteAccessListTests(ConnectionsAreaBase):
    def setUp(self):
        super(RemoteAccessListTests, self).setUp()
        self.secret_reads = mock.patch.object(secret_store, 'get_secret',
                                              side_effect=AssertionError('No secret is read to list links.'))
        self.secret_reads.start()
        self.addCleanup(self.secret_reads.stop)

    def link(self, profile_id, ssh_id, unit=None):
        return self.store.remote_access_save(profile_id, {'ssh_connection_id': ssh_id, 'unit': unit})

    def test_empty_workspace_lists_no_links(self):
        self.assertFalse(self.store.path.exists())
        self.assertEqual(self.call(LINKS, {}), {'links': [], 'galera_nodes': []})
        self.assertEqual(self.request(LINKS, {}), (200, {'links': [], 'galera_nodes': []}))

    def test_linked_stale_and_missing_states_sorted_by_profile_id(self):
        for key in ('p3', 'p1', 'p2', 'p4', 'p5'):
            self.profile(key)
        host = self.ssh('Host', auth='password', secret='ssh-secret-value')
        other = self.ssh('Other')
        self.link('p3', host['id'], 'mysql.service')
        self.link('p1', host['id'])
        self.link('p2', other['id'], 'mariadb.service')
        self.link('p4', host['id'])
        # p5 has no link; p4's endpoint changes after its link was saved.
        self.profile('p4', host='moved.example')
        # A missing SSH connection: the record vanished outside the store's
        # delete (which clears links), as an older version could leave it.
        with closing(sqlite3.connect(str(self.store.path))) as conn, conn:
            conn.execute("DELETE FROM records WHERE id=? AND kind='ssh_connection'", (other['id'],))
        status, result = self.request(LINKS, {})
        self.assertEqual(status, 200, result)
        self.assertEqual(result, {'links': [
            {'profile_id': 'p1', 'ssh_connection_id': host['id'], 'unit': None, 'state': 'linked'},
            {'profile_id': 'p2', 'ssh_connection_id': other['id'], 'unit': 'mariadb.service', 'state': 'missing'},
            {'profile_id': 'p3', 'ssh_connection_id': host['id'], 'unit': 'mysql.service', 'state': 'linked'},
            {'profile_id': 'p4', 'ssh_connection_id': host['id'], 'unit': None, 'state': 'stale'},
        ], 'galera_nodes': []})
        for entry in result['links']:
            self.assertEqual(set(entry), {'profile_id', 'ssh_connection_id', 'unit', 'state'})
        self.assert_secret_free(result)
        self.assertNotIn('revision', json.dumps(result))
        # The states agree with phase 1's preflight for the same links.
        self.assertEqual(remote_service.base_report(self.store, 'p1')['state'], 'ready')
        self.assertEqual(remote_service.base_report(self.store, 'p4')['state'], 'invalid_link')
        # Moving the endpoint back makes the link valid again, as phase 1 does.
        self.profile('p4', host='p4.example')
        self.assertEqual([link['state'] for link in self.call(LINKS, {})['links'] if link['profile_id'] == 'p4'],
                         ['linked'])

    def test_stale_wins_over_missing_like_the_phase_one_preflight(self):
        self.profile('p1')
        host = self.ssh('Host')
        self.link('p1', host['id'])
        self.profile('p1', host='moved.example')
        with closing(sqlite3.connect(str(self.store.path))) as conn, conn:
            conn.execute("DELETE FROM records WHERE id=? AND kind='ssh_connection'", (host['id'],))
        self.assertEqual([link['state'] for link in self.call(LINKS, {})['links']], ['stale'])

    def test_cleared_links_deleted_profiles_and_damaged_records_are_not_listed(self):
        self.profile('p1')
        self.profile('p2')
        self.profile('p3')
        host = self.ssh('Host')
        kept = self.ssh('Kept')
        self.link('p1', host['id'])
        self.link('p2', kept['id'])
        self.link('p3', kept['id'])
        # Deleting the SSH connection through the store clears p1's link.
        ssh_connections.delete(self.store, host['id'])
        # Deleting a profile removes its link with it.
        self.call('/api/profiles/delete', {'id': 'p3'})
        # A damaged record and an orphan record are skipped, never an error.
        with closing(sqlite3.connect(str(self.store.path))) as conn, conn:
            row = conn.execute("SELECT id FROM records WHERE kind='remote_access' AND payload LIKE ?",
                               ('%"p2"%',)).fetchone()
            self.assertIsNotNone(row)
            conn.execute("INSERT INTO records VALUES ('remote_access.bogus', 'remote_access', '2026-01-01', ?)",
                         (json.dumps({'profile_id': 'p2', 'ssh_connection_id': kept['id']}),))
            conn.execute("INSERT INTO records VALUES ('remote_access.broken', 'remote_access', '2026-01-01', 'nope')")
        self.profile('gone')
        self.link('gone', kept['id'])
        with closing(sqlite3.connect(str(self.store.path))) as conn, conn:
            conn.execute("DELETE FROM records WHERE id='gone' AND kind='profile'")
        self.assertEqual(self.call(LINKS, {}), {'links': [
            {'profile_id': 'p2', 'ssh_connection_id': kept['id'], 'unit': None, 'state': 'linked'}], 'galera_nodes': []})
        self.assertIsNotNone(self.store.remote_access_get('p1'))

    def test_galera_node_ssh_settings_are_listed_with_their_own_state(self):
        for key in ('g1', 'g2', 'g3', 'g4'):
            self.profile(key, group='galera')
        host = self.ssh('Host')
        other = self.ssh('Other')
        # A Node access save links Remote management too (one SSH ID for both).
        self.store.galera_node_save('g1', {'ssh_connection_id': host['id']})
        # g2's node access was saved for another topology: Cluster no longer uses it.
        self.store.galera_node_save('g2', {'ssh_connection_id': host['id']})
        self.call('/api/profiles/group', {'profile_ids': ['g2'], 'group': 'moved'})
        # g3 has node access without SSH; g4 has a Remote management link only.
        self.store.galera_node_save('g3', {})
        self.link('g4', other['id'])
        result = self.call(LINKS, {})
        self.assertEqual(result['galera_nodes'], [
            {'profile_id': 'g1', 'ssh_connection_id': host['id'], 'state': 'linked'},
            {'profile_id': 'g2', 'ssh_connection_id': host['id'], 'state': 'stale'},
            {'profile_id': 'g3', 'ssh_connection_id': None, 'state': 'linked'},
        ])
        self.assertEqual([(l['profile_id'], l['state']) for l in result['links']],
                         [('g1', 'linked'), ('g2', 'linked'), ('g4', 'linked')])
        self.assert_secret_free(result)
        self.assertNotIn('sudo', json.dumps(result))
        self.assertNotIn('revision', json.dumps(result))
        # Listing changes nothing: the store's sync rules stay as they were.
        self.assertEqual(self.store.galera_node_get('g2')['ssh_connection_id'], host['id'])
        self.assertIsNone(self.store.galera_node_effective('g2'))
        # Editing the DB endpoint makes both Remote management and Galera node access stale.
        self.profile('g_edit', group='galera')
        self.store.galera_node_save('g_edit', {'ssh_connection_id': other['id']})
        self.profile('g_edit', group='galera', host='g-edit-new.example')
        listed_after_edit = self.call(LINKS, {})
        link_states = {l['profile_id']: l['state'] for l in listed_after_edit['links']}
        node_states = {n['profile_id']: n['state'] for n in listed_after_edit['galera_nodes']}
        self.assertEqual(link_states['g_edit'], 'stale')
        self.assertEqual(node_states['g_edit'], 'stale')
        self.assertIsNone(self.store.remote_access_effective('g_edit'))
        self.assertIsNone(self.store.galera_node_effective('g_edit'))
        # Removing a node from its topology makes Galera node access stale while Remote stays linked.
        self.profile('g_out', group='galera')
        self.store.galera_node_save('g_out', {'ssh_connection_id': other['id']})
        self.call('/api/profiles/group', {'profile_ids': ['g_out'], 'group': ''})
        listed_after_remove = self.call(LINKS, {})
        self.assertEqual({l['profile_id']: l['state'] for l in listed_after_remove['links']}['g_out'], 'linked')
        self.assertEqual({n['profile_id']: n['state'] for n in listed_after_remove['galera_nodes']}['g_out'], 'stale')
        # A missing SSH connection, as an older version could leave it.
        with closing(sqlite3.connect(str(self.store.path))) as conn, conn:
            conn.execute("DELETE FROM records WHERE id=? AND kind='ssh_connection'", (host['id'],))
        states = {n['profile_id']: n['state'] for n in self.call(LINKS, {})['galera_nodes']}
        self.assertEqual(states, {'g1': 'missing', 'g2': 'stale', 'g3': 'linked', 'g_edit': 'stale', 'g_out': 'stale'})
        # A damaged or orphan node record is skipped, never an error.
        with closing(sqlite3.connect(str(self.store.path))) as conn, conn:
            conn.execute("INSERT INTO records VALUES ('galera_node.broken', 'galera_node', '2026-01-01', 'nope')")
            conn.execute("DELETE FROM records WHERE id='g3' AND kind='profile'")
        self.assertEqual([n['profile_id'] for n in self.call(LINKS, {})['galera_nodes']], ['g1', 'g2', 'g_edit', 'g_out'])
        # A damaged profile row named by a remote_access or galera_node link is skipped, never an error.
        self.profile('g_damaged_profile', group='galera')
        self.store.galera_node_save('g_damaged_profile', {'ssh_connection_id': other['id']})
        with closing(sqlite3.connect(str(self.store.path))) as conn, conn:
            conn.execute("UPDATE records SET payload='{not json' WHERE id='g_damaged_profile' AND kind='profile'")
        after_damaged = self.call(LINKS, {})
        self.assertEqual([n['profile_id'] for n in after_damaged['galera_nodes']], ['g1', 'g2', 'g_edit', 'g_out'])
        self.assertNotIn('g_damaged_profile', [l['profile_id'] for l in after_damaged['links']])

    def test_abuse_fields_authentication_and_content_type(self):
        self.profile('p1')
        host = self.ssh('Host')
        self.link('p1', host['id'])
        for payload in ({'profile_id': 'p1'}, {'unknown': True}, {'links': []}, {'detail': 'full'}):
            with self.subTest(payload=payload):
                status, body = self.request(LINKS, payload)
                self.assertEqual(status, 400, body)
                self.assertEqual(set(body), {'error'})
                self.assertIn('The Remote management list takes no fields.', body['error'])
        for override in ({'Host': 'evil.test'}, {'Origin': 'https://evil.test'}, {'Origin': ''},
                         {'Cookie': ''}, {'X-Myflames-Token': 'wrong'}):
            with self.subTest(override=override):
                status, body = self.request(LINKS, {}, override)
                self.assertEqual(status, 403)
                self.assertNotIn('links', body)
        self.assertEqual(self.request(LINKS, {}, {'Content-Type': 'text/plain'})[0], 415)
        status, body = self.request(LINKS, [])
        self.assertEqual(status, 400)
        self.assertIn(LINKS, remote_service.PATHS)
        self.assertNotIn(LINKS, ui._WRITE_PATHS)
        with self.assertRaisesRegex(ValueError, 'running workspace'):
            ui.api_response(LINKS, {}, workspace=None)
        # Listing writes no audit record.
        self.assertEqual(self.store.audit_records(), [])


class DamagedProfileRowTests(ConnectionsAreaBase):
    def test_an_unreadable_profile_row_releases_no_ssh_member(self):
        self.profile('db1')
        member = self.ssh('Alpha')
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [member['id']]})
        with closing(sqlite3.connect(str(self.store.path))) as conn, conn:
            conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)',
                         ('damaged', 'profile', '2026-01-01T00:00:00+00:00', '{not json'))
        self.call('/api/profiles/delete', {'id': 'db1'})
        self.assertEqual(self.groups(), {member['id']: 'Prod'})


class GroupNameLengthTests(unittest.TestCase):
    def test_a_huge_name_is_refused_before_any_per_character_work(self):
        import time
        from myflames.connection_groups import validate_group
        with self.assertRaises(ValueError) as short:
            validate_group('x' * 81)
        huge = 'x' * (12 * 1024 * 1024)
        started = time.perf_counter()
        with self.assertRaises(ValueError) as long:
            validate_group(huge)
        self.assertLess(time.perf_counter() - started, 0.05)
        self.assertEqual(str(long.exception), str(short.exception))
        self.assertEqual(str(short.exception), 'A topology name must have at most 80 characters.')
        with self.assertRaisesRegex(ValueError, 'control characters'):
            validate_group('a\x00b')
        self.assertEqual(validate_group('  Prod  '), 'Prod')


if __name__ == '__main__':
    unittest.main()
