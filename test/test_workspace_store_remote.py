"""Persistence and invalidation of Remote management last_proved records.

Real SQLite transactions exercise revision bumps, live-proof write isolation,
invalidation on every bound field change, backward compatibility with Phase 1
records, and tampered-row refusal without opening SQL, SSH, SFTP or secrets.
"""
import contextlib
import copy
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from myflames import connector, secret_store, sftp, ssh_connections, workspace_store
from myflames.workspace_store import RemoteAccessConflict, WorkspaceStore


FP_ONE = 'SHA256:47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU'
FP_MULTI = 'SHA256:47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU, SHA256:nThbg6kXUpJWGl7E1IGOCspRomTxdCARLviKw6E5SY8'


class RemoteAccessLastProvedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myflames-remote-proof-')
        self.addCleanup(self.temp.cleanup)
        environment = patch.dict(os.environ, HOME=self.temp.name, USERPROFILE=self.temp.name,
                                 MYFLAMES_SECRET_BACKEND='vault')
        environment.start()
        self.addCleanup(environment.stop)
        self.path = Path(self.temp.name) / 'private' / 'workspace.sqlite3'
        self.store = WorkspaceStore(self.path)

    def profile(self, key='p1', group='cluster', **changes):
        value = dict(name=key, host=key + '.example', port=3306, user='reader', group=group)
        value.update(changes)
        return self.store.save('profile', value, key)

    def ssh(self, name='Host', host='ssh.example', **changes):
        conn = dict(name=name, host=host, user='operator', auth='agent')
        conn.update(changes)
        return ssh_connections.save(self.store, {'connection': conn})['connection']

    def link(self, ssh_id, unit='mysql.service', previous=None, profile_id='p1'):
        return self.store.remote_access_save(
            profile_id,
            {'ssh_connection_id': ssh_id, 'unit': unit},
            expect_revision=previous['revision'] if previous else None,
        )

    def prove(self, access, unit='mysql.service', fingerprint=FP_ONE, hostname='db1.example',
              proved_at=None, endpoint_fingerprint=None, profile_id='p1'):
        payload = {
            'ssh_connection_id': access['ssh_connection_id'],
            'unit': unit,
            'host_key_fingerprint': fingerprint,
            'hostname': hostname,
        }
        if proved_at is not None:
            payload['proved_at'] = proved_at
        if endpoint_fingerprint is not None:
            payload['endpoint_fingerprint'] = endpoint_fingerprint
        return self.store.remote_access_record_proof(profile_id, payload, expect_revision=access['revision'])

    def test_record_proof_round_trip_bumps_revision_and_persists_across_reopen(self):
        profile = self.profile()
        ssh = self.ssh()
        access = self.link(ssh['id'], unit=None)
        self.assertIsNone(access['last_proved'])
        expected_fp = workspace_store._endpoint_fingerprint(profile)
        with patch.object(sftp, 'SftpSession') as files, \
                patch.object(ssh_connections, 'open_session') as login, \
                patch.object(connector, 'MySQLConnection') as sql, \
                patch.object(secret_store, 'get_secret') as credentials:
            proved = self.prove(access, unit='mariadb.service', fingerprint=FP_ONE,
                                hostname='db1.example', proved_at='2026-12-08T15:00:00+00:00')
            for seam in (files, login, sql, credentials):
                seam.assert_not_called()
        self.assertEqual(proved['revision'], access['revision'] + 1)
        self.assertIsNone(proved['unit'])
        self.assertEqual(proved['last_proved'], {
            'endpoint_fingerprint': expected_fp,
            'ssh_connection_id': ssh['id'],
            'unit': 'mariadb.service',
            'host_key_fingerprint': FP_ONE,
            'hostname': 'db1.example',
            'proved_at': '2026-12-08T15:00:00+00:00',
        })
        # Mutating returned proof never mutates stored state.
        proved['last_proved']['hostname'] = 'tampered.example'
        reopened = WorkspaceStore(self.path)
        stored = reopened.remote_access_effective('p1')
        self.assertEqual(stored['last_proved']['hostname'], 'db1.example')
        self.assertEqual(stored['revision'], proved['revision'])
        # Subsequent live proof defaults proved_at to UTC, supports multi-key fingerprints, and bumps revision again.
        second = reopened.remote_access_record_proof('p1', {
            'ssh_connection_id': ssh['id'],
            'unit': 'mariadb.service',
            'host_key_fingerprint': FP_MULTI,
            'hostname': 'db1',
            'endpoint_fingerprint': expected_fp,
        }, expect_revision=stored['revision'])
        self.assertEqual(second['revision'], stored['revision'] + 1)
        self.assertEqual(second['last_proved']['host_key_fingerprint'], FP_MULTI)
        self.assertEqual(second['last_proved']['hostname'], 'db1')
        self.assertIn('+00:00', second['last_proved']['proved_at'])
        # Links projection remains intact and secret-free.
        self.assertEqual(reopened.remote_access_links(), [{
            'profile_id': 'p1', 'ssh_connection_id': ssh['id'], 'unit': None, 'state': 'linked',
        }])

    def test_remote_access_save_refuses_last_proved_payload(self):
        profile = self.profile()
        ssh = self.ssh()
        access = self.link(ssh['id'], unit='mysql.service')
        proof = {
            'endpoint_fingerprint': workspace_store._endpoint_fingerprint(profile),
            'ssh_connection_id': ssh['id'],
            'unit': 'mysql.service',
            'host_key_fingerprint': FP_ONE,
            'hostname': 'db1',
            'proved_at': '2026-12-08T15:00:00+00:00',
        }
        for bad_proof in (proof, None, {}):
            with self.subTest(bad_proof=bad_proof), self.assertRaises(ValueError):
                self.store.remote_access_save(
                    'p1',
                    {'ssh_connection_id': ssh['id'], 'unit': 'mysql.service', 'last_proved': bad_proof},
                    expect_revision=access['revision'],
                )
            self.assertEqual(self.store.remote_access_get('p1'), access)

    def test_record_proof_rejects_conflicts_mismatches_and_invalid_fields(self):
        self.profile()
        ssh, other = self.ssh(), self.ssh('Other', 'other.example')
        # Missing link refuses with RemoteAccessConflict.
        with self.assertRaises(RemoteAccessConflict):
            self.store.remote_access_record_proof('p1', {
                'ssh_connection_id': ssh['id'], 'unit': 'mysql.service',
                'host_key_fingerprint': FP_ONE, 'hostname': 'db1',
            }, expect_revision=1)
        access = self.link(ssh['id'], unit='mysql.service')
        # Bad expect_revision values refuse with ValueError.
        for bad_rev in (None, 0, -1, True, False, '1', 1.5):
            with self.subTest(bad_rev=bad_rev), self.assertRaises(ValueError):
                self.store.remote_access_record_proof('p1', {
                    'ssh_connection_id': ssh['id'], 'unit': 'mysql.service',
                    'host_key_fingerprint': FP_ONE, 'hostname': 'db1',
                }, expect_revision=bad_rev)
        # Wrong expect_revision refuses with RemoteAccessConflict.
        with self.assertRaises(RemoteAccessConflict):
            self.store.remote_access_record_proof('p1', {
                'ssh_connection_id': ssh['id'], 'unit': 'mysql.service',
                'host_key_fingerprint': FP_ONE, 'hostname': 'db1',
            }, expect_revision=access['revision'] + 1)
        # Mismatched ssh_connection_id or endpoint_fingerprint refuses.
        with self.assertRaises(ValueError):
            self.store.remote_access_record_proof('p1', {
                'ssh_connection_id': other['id'], 'unit': 'mysql.service',
                'host_key_fingerprint': FP_ONE, 'hostname': 'db1',
            }, expect_revision=access['revision'])
        with self.assertRaises(ValueError):
            self.prove(access, endpoint_fingerprint='f' * 24)
        # Invalid field values refuse without mutating stored record or revision.
        valid_base = {
            'ssh_connection_id': ssh['id'],
            'unit': 'mysql.service',
            'host_key_fingerprint': FP_ONE,
            'hostname': 'db1',
            'proved_at': '2026-12-08T15:00:00Z',
        }
        bad_payloads = [
            None, [], 'proof', {},
            {k: v for k, v in valid_base.items() if k != 'hostname'},
            {k: v for k, v in valid_base.items() if k != 'unit'},
            {k: v for k, v in valid_base.items() if k != 'host_key_fingerprint'},
            dict(valid_base, extra='nope'),
            dict(valid_base, unit=None),
            dict(valid_base, unit='-x.service'),
            dict(valid_base, unit='foo;id.service'),
            dict(valid_base, unit=r'mysql\x2d1.service'),
            dict(valid_base, unit='a' * 201 + '.service'),
            dict(valid_base, host_key_fingerprint=''),
            dict(valid_base, host_key_fingerprint='MD5:aa:bb'),
            dict(valid_base, host_key_fingerprint='SHA256:'),
            dict(valid_base, host_key_fingerprint='SHA256:='),
            dict(valid_base, host_key_fingerprint='SHA256:abc\n'),
            dict(valid_base, host_key_fingerprint='SHA256:' + 'A' * 2048),
            dict(valid_base, hostname=''),
            dict(valid_base, hostname=' db1'),
            dict(valid_base, hostname='db 1'),
            dict(valid_base, hostname='db1\n'),
            dict(valid_base, hostname='a' * 256),
            dict(valid_base, proved_at='2026-12-08T15:00:00'),
            dict(valid_base, proved_at='not-a-timestamp'),
            dict(valid_base, proved_at=''),
            dict(valid_base, endpoint_fingerprint='not-hex'),
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.store.remote_access_record_proof('p1', payload, expect_revision=access['revision'])
            self.assertEqual(self.store.remote_access_get('p1'), access)
        # Unlinked record (ssh_connection_id=None) refuses proof.
        unlinked = self.link(None, unit='mysql.service', previous=access)
        with self.assertRaises(ValueError):
            self.store.remote_access_record_proof('p1', {
                'ssh_connection_id': ssh['id'], 'unit': 'mysql.service',
                'host_key_fingerprint': FP_ONE, 'hostname': 'db1',
            }, expect_revision=unlinked['revision'])
        # Stale link (endpoint changed) refuses proof.
        relinked = self.link(ssh['id'], unit='mysql.service', previous=unlinked)
        self.profile(host='moved.example')
        with self.assertRaises(ValueError):
            self.prove(relinked)

    def test_bound_field_changes_clear_last_proved_and_bump_revision(self):
        self.profile('p1')
        self.profile('p2')
        ssh, other = self.ssh('Primary', 'ssh1.example'), self.ssh('Secondary', 'ssh2.example')
        access = self.link(ssh['id'], unit='mysql.service')
        proved = self.prove(access, unit='mysql.service')
        neighbor = self.prove(self.link(other['id'], unit='mariadb.service', profile_id='p2'),
                              unit='mariadb.service', hostname='db2', profile_id='p2')

        # 1. No-op save (same ssh_connection_id, unit, endpoint) keeps last_proved and bumps revision.
        noop = self.link(ssh['id'], unit='mysql.service', previous=proved)
        self.assertEqual(noop['revision'], proved['revision'] + 1)
        self.assertEqual(noop['last_proved'], proved['last_proved'])

        # 2. Unit change clears last_proved (including to None and back).
        unit_changed = self.link(ssh['id'], unit='mariadb.service', previous=noop)
        self.assertIsNone(unit_changed['last_proved'])
        self.assertGreater(unit_changed['revision'], noop['revision'])
        proved = self.prove(unit_changed, unit='mariadb.service')
        unit_cleared = self.link(ssh['id'], unit=None, previous=proved)
        self.assertIsNone(unit_cleared['last_proved'])

        # 3. SSH connection change via remote_access_save clears last_proved.
        proved = self.prove(unit_cleared, unit='mariadb.service')
        ssh_changed = self.link(other['id'], unit=None, previous=proved)
        self.assertIsNone(ssh_changed['last_proved'])
        proved = self.prove(ssh_changed, unit='mariadb.service')
        ssh_unlinked = self.link(None, unit=None, previous=proved)
        self.assertIsNone(ssh_unlinked['last_proved'])

        # 4. SSH connection change via galera_node_save clears last_proved.
        relinked = self.link(ssh['id'], unit='mariadb.service', previous=ssh_unlinked)
        proved = self.prove(relinked, unit='mariadb.service')
        node = self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id'], 'sudo': True})
        self.assertEqual(self.store.remote_access_get('p1')['last_proved'], proved['last_proved'])
        self.store.galera_node_save('p1', dict(node, ssh_connection_id=other['id']))
        after_galera = self.store.remote_access_get('p1')
        self.assertIsNone(after_galera['last_proved'])
        self.assertGreater(after_galera['revision'], proved['revision'])

        # 5. Non-endpoint profile edits (name, group, read_only, type, database) preserve last_proved.
        proved = self.prove(after_galera, unit='mariadb.service')
        self.profile('p1', name='Renamed', group='other-group', read_only=True,
                     type='development', database='app')
        self.assertEqual(self.store.remote_access_effective('p1'), proved)

        # 6. Endpoint edit clears last_proved, bumps revision, and stays cleared even if reverted.
        self.profile('p1', host='changed.example', group='other-group')
        after_endpoint = self.store.remote_access_get('p1')
        self.assertIsNone(after_endpoint['last_proved'])
        self.assertGreater(after_endpoint['revision'], proved['revision'])
        self.assertIsNone(self.store.remote_access_effective('p1'))
        self.profile('p1', host='p1.example', group='other-group')
        reverted = self.store.remote_access_effective('p1')
        self.assertIsNotNone(reverted)
        self.assertIsNone(reverted['last_proved'])

        # 7. Editing SSH connection display/folder fields preserves last_proved; transport edits clear it.
        proved = self.prove(reverted, unit='mariadb.service')
        raw_other = ssh_connections.get(self.store, other['id'])
        draft = {key: raw_other[key] for key in ssh_connections._FIELDS}
        ssh_connections.save(self.store, {'connection': dict(draft, id=other['id'], name='Renamed SSH',
                                                             remote_dir='/var/tmp')})
        self.assertEqual(self.store.remote_access_effective('p1'), proved)
        self.assertEqual(self.store.remote_access_effective('p2'), neighbor)
        # Re-link p1 to ssh so editing ssh does not affect p2 (which uses other).
        p1_on_ssh = self.prove(self.link(ssh['id'], unit='mariadb.service', previous=proved),
                               unit='mariadb.service')
        raw_ssh = ssh_connections.get(self.store, ssh['id'])
        ssh_draft = {key: raw_ssh[key] for key in ssh_connections._FIELDS}
        ssh_connections.save(self.store, {'connection': dict(ssh_draft, id=ssh['id'], host='moved-ssh.example')})
        # A host change also marks the link stale (the SSH edit rule): it is no
        # longer effective until saved again, and its proof is gone.
        self.assertIsNone(self.store.remote_access_effective('p1'))
        after_ssh_edit = self.store.remote_access_get('p1')
        self.assertIsNone(after_ssh_edit['last_proved'])
        self.assertEqual(after_ssh_edit['bound'].get('stale_reason'), 'ssh_target_changed')
        self.assertGreater(after_ssh_edit['revision'], p1_on_ssh['revision'])
        self.assertEqual(self.store.remote_access_effective('p2'), neighbor)
        relinked = self.link(ssh['id'], unit='mariadb.service', previous=after_ssh_edit)
        self.assertIsNotNone(self.store.remote_access_effective('p1'))

        # 8. Deleting SSH connection clears ssh_connection_id and last_proved and bumps revision.
        p1_proved_again = self.prove(relinked, unit='mariadb.service')
        self.store.delete('ssh_connection', ssh['id'])
        after_ssh_delete = self.store.remote_access_get('p1')
        self.assertIsNone(after_ssh_delete['ssh_connection_id'])
        self.assertIsNone(after_ssh_delete['last_proved'])
        self.assertGreater(after_ssh_delete['revision'], p1_proved_again['revision'])
        self.assertEqual(self.store.remote_access_effective('p2'), neighbor)

    def test_record_proof_preserves_galera_node_sudo_and_revision(self):
        self.profile()
        ssh = self.ssh()
        node = self.store.galera_node_save('p1', {'ssh_connection_id': ssh['id'], 'sudo': True})
        access = self.store.remote_access_get('p1')
        proved = self.prove(access, unit='mariadb.service')
        self.assertGreater(proved['revision'], access['revision'])
        self.assertEqual(self.store.galera_node_get('p1'), node)

    def test_legacy_rows_read_with_null_proof_and_tampered_rows_are_ignored(self):
        profile = self.profile()
        ssh, other = self.ssh(), self.ssh('Other', 'other.example')
        fp = workspace_store._endpoint_fingerprint(profile)
        key = workspace_store._remote_key('p1')
        # Phase 1 row without last_proved key reads cleanly with last_proved=None.
        legacy = {
            'profile_id': 'p1', 'ssh_connection_id': ssh['id'], 'unit': 'mysql.service',
            'bound': {'endpoint_fingerprint': fp}, 'revision': 1,
        }
        with contextlib.closing(self.store._connect()) as conn, conn:
            conn.execute('INSERT OR REPLACE INTO records VALUES (?, ?, ?, ?)',
                         (key, workspace_store.REMOTE_ACCESS_KIND, '2026-12-06T00:00:00Z', json.dumps(legacy)))
            conn.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)', (key + '.revision', '1'))
        loaded = self.store.remote_access_effective('p1')
        self.assertEqual(loaded, dict(legacy, last_proved=None))

        # Tampered rows with mismatched proof binding or malformed proof are treated as absent.
        valid_proof = {
            'endpoint_fingerprint': fp, 'ssh_connection_id': ssh['id'], 'unit': 'mysql.service',
            'host_key_fingerprint': FP_ONE, 'hostname': 'db1', 'proved_at': '2026-12-08T15:00:00+00:00',
        }
        tampered_rows = [
            dict(legacy, last_proved=dict(valid_proof, endpoint_fingerprint='f' * 24)),
            dict(legacy, last_proved=dict(valid_proof, ssh_connection_id=other['id'])),
            dict(legacy, ssh_connection_id=None, last_proved=valid_proof),
            dict(legacy, last_proved=dict(valid_proof, unit='-bad.service')),
            dict(legacy, last_proved=dict(valid_proof, host_key_fingerprint='not-sha256')),
        ]
        for row in tampered_rows:
            with contextlib.closing(sqlite3.connect(str(self.path))) as conn, conn:
                conn.execute('UPDATE records SET payload=? WHERE id=?', (json.dumps(row), key))
            with self.subTest(row=row['last_proved']):
                self.assertIsNone(self.store.remote_access_get('p1'))
                self.assertIsNone(self.store.remote_access_effective('p1'))

    def test_profile_endpoint_edit_clears_proof_when_the_revision_clock_is_unreadable(self):
        self.profile()
        ssh = self.ssh()
        proved = self.prove(self.link(ssh['id']))
        self.assertIsNotNone(proved['last_proved'])
        conn = sqlite3.connect(str(self.path))
        try:
            with conn:
                conn.execute('UPDATE settings SET value=? WHERE key=?',
                             ('not-a-number', workspace_store._remote_key('p1') + '.revision'))
        finally:
            conn.close()
        self.profile(port=3307)
        after = self.store.remote_access_get('p1')
        self.assertIsNone(after['last_proved'])
        self.assertEqual(after['revision'], proved['revision'] + 1)


if __name__ == '__main__':
    unittest.main()
