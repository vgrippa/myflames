# Copyright 2026 Vinicius Grippa / myflames contributors
# SPDX-License-Identifier: Apache-2.0
"""Abuse cases for the Connections area guards: ssh_ids of other record kinds,
the SSH group writer, the under-lock group read and malformed ids."""
from contextlib import closing
import json
import sqlite3
import uuid
from unittest import mock

from myflames import ssh_connections
from myflames.workspace_store import WorkspaceStore
from test_connections_area import ConnectionsAreaBase, GROUP_SAVE


class GuardTests(ConnectionsAreaBase):
    def everything(self):
        with closing(sqlite3.connect(str(self.store.path))) as conn:
            return conn.execute('SELECT id, kind, updated, payload FROM records ORDER BY id').fetchall()

    def generated_profile(self, name):
        # A generated profile ID is 32 hexadecimal characters, like an SSH connection ID.
        return self.store.save('profile', dict(name=name, host=name + '.example', user='reader', port=3306), None,
                               password='database-password-' + name, remember=True)['id']

    def test_ssh_ids_naming_a_record_of_another_kind_changes_nothing(self):
        first, other = self.generated_profile('a'), self.generated_profile('b')
        member = self.ssh('Alpha')
        foreign = {}
        with closing(sqlite3.connect(str(self.store.path))) as conn, conn:
            for kind in ('investigation', 'saved_query', 'editor_history', 'galera_node'):
                foreign[kind] = uuid.uuid4().hex
                conn.execute('INSERT INTO records VALUES (?, ?, ?, ?)',
                             (foreign[kind], kind, '2026-01-01T00:00:00+00:00', json.dumps({'name': kind})))
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': [first], 'ssh_ids': [member['id']]})
        before = self.everything()
        for label, key in [('another profile', other), ('the listed profile', first)] + sorted(foreign.items()):
            with self.subTest(names=label):
                status, body = self.request(GROUP_SAVE, {'name': 'Prod', 'profile_ids': [first],
                                                         'ssh_ids': [member['id'], key]})
                self.assertEqual(status, 400, body)
                self.assertIn('Unknown SSH connection ID', body['error'])
                self.assertEqual(self.everything(), before)
        # The other profile never joined the topology through the SSH list.
        self.assertEqual(self.store.get('profile', other)['group'], '')

    def test_the_ssh_group_writer_never_changes_a_record_of_another_kind(self):
        key = self.generated_profile('a')
        before = self.everything()
        conn = self.store._transaction()
        try:
            _kind, value = self.store._record(conn, key)
            WorkspaceStore._write_ssh_group(conn, key, value, 'Prod')
            conn.execute('COMMIT')
        finally:
            conn.close()
        self.assertEqual(self.everything(), before)

    def test_an_edit_takes_the_group_under_its_write_lock(self):
        # A topology change that commits after everything the edit read, and
        # just before the edit takes the write lock, must win.
        self.profile('db1')
        saved = self.ssh('Alpha')
        original = WorkspaceStore._transaction
        for start, change, expected in (
                ('Prod', lambda: self.store.delete_connection_group('Prod'), ''),
                ('', lambda: self.store.save_connection_group('Prod', ['db1'], ssh_ids=[saved['id']]), 'Prod')):
            with self.subTest(start=start, expected=expected):
                self.store.delete_connection_group('Prod')
                if start:
                    self.store.save_connection_group('Prod', ['db1'], ssh_ids=[saved['id']])
                state = {'armed': True}

                def change_then_lock(store):
                    if state['armed']:
                        state['armed'] = False
                        change()
                    return original(store)

                with mock.patch.object(WorkspaceStore, '_transaction', change_then_lock):
                    edited = ssh_connections.save(self.store, {'connection': dict(
                        id=saved['id'], name='Alpha', host='alpha.example', auth='agent')})['connection']
                self.assertFalse(state['armed'])
                self.assertEqual(edited['group'], expected)
                self.assertEqual(self.groups(), {saved['id']: expected})

    def test_the_ssh_writer_ignores_a_group_in_the_value(self):
        saved = self.ssh('Alpha')
        record = self.store._write('ssh_connection', dict(
            name='Alpha', host='alpha.example', port=None, user='', auth='agent', key_path='', remote_dir='',
            local_dir='', group='Injected'), saved['id'])
        self.assertNotIn('group', record)
        self.assertEqual(self.groups(), {saved['id']: ''})

    def test_malformed_ssh_ids_are_refused_by_format_and_never_echoed(self):
        self.profile('db1')
        before = self.everything()
        refusal = 'Could not complete the request: The SSH connection ID must be a 32-character hexadecimal string.'
        for bad in ('db1', 'F' * 32, 'f' * 31, 'f' * 33, 'f' * 32 + '\n', '<img src=x onerror=alert(1)>' + 'x' * 5000, 7, None):
            with self.subTest(bad=repr(bad)[:40]):
                status, body = self.request(GROUP_SAVE, {'name': 'Prod', 'profile_ids': ['db1'], 'ssh_ids': [bad]})
                self.assertEqual((status, body), (400, {'error': refusal}))
                self.assertEqual(self.everything(), before)

    def test_save_without_previous_name_never_changes_existing_topology(self):
        p1 = self.profile('p1')['id']
        p2 = self.profile('p2')['id']
        evil = self.profile('evil')['id']
        s1 = self.ssh('Alpha')['id']
        s2 = self.ssh('Beta')['id']
        self.call(GROUP_SAVE, {'name': 'Prod', 'profile_ids': [p1, p2], 'ssh_ids': [s1]})
        self.store.galera_node_save(p1, {'ssh_connection_id': s1, 'sudo': True})
        before = self.everything()
        # Creating with an existing name and a shared member (or different ssh_ids)
        # without previous_name must be refused without changing any record.
        for payload in (
                {'name': 'Prod', 'profile_ids': [p1, evil]},
                {'name': 'Prod', 'profile_ids': [p1]},
                {'name': 'Prod', 'profile_ids': [p1, p2], 'ssh_ids': [s2]},
                {'name': 'Prod', 'profile_ids': [p1, p2], 'ssh_ids': []},
        ):
            with self.subTest(payload=payload):
                status, body = self.request(GROUP_SAVE, payload)
                self.assertEqual(status, 400, body)
                self.assertIn('already exists', body['error'])
                self.assertEqual(self.everything(), before)
                self.assertEqual(self.store.get('profile', p2)['group'], 'Prod')
                self.assertEqual(self.store.get('profile', evil)['group'], '')
                self.assertTrue(self.store.galera_node_effective(p1)['sudo'])
        # Repeating the exact same members without previous_name leaves everything intact.
        for payload in (
                {'name': 'Prod', 'profile_ids': [p1, p2]},
                {'name': 'Prod', 'profile_ids': [p1, p2], 'ssh_ids': [s1]},
        ):
            with self.subTest(idempotent=payload):
                status, body = self.request(GROUP_SAVE, payload)
                self.assertEqual(status, 200, body)
                self.assertEqual(self.everything(), before)
