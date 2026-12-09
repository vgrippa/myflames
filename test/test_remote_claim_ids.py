"""Node-operation claims keep their identifiers when the SSH secret is short (3.7.1 release gate F2).

The audit trail stores every target through dbops.redact_value with the SSH
secret, a literal replace. A short secret made of hex digits ("9e") or one
character used to rewrite profile_id, ssh_id, unit or member_uuid inside the
stored claim, so the claim rules of remote_actions._pending_rows,
remote_cluster_actions._topology_pending_rows and
cluster_recovery._remote_pending missed a pending command on the same node.
The secret must still never reach stored or returned text.
"""
import json
import os
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from myflames import cluster_recovery, dbops, galera_host, remote_actions, remote_cluster_actions
from myflames.workspace_store import WorkspaceStore

import test_remote_service_actions as base

PID = '9e9dea34d9474d679d2610737d84e056'
PEER = 'f35ad188d2484a8894b3d6ff5d39b746'
SSH_ID = '3b6c6205fa1d56576a39660cff17e244'
UNIT = 'mariadb.service'
GCOMM = '7a5c0f6a-d4d5-11ef-9c2b-0242ac120002'
STATE_UUID = '6f5c0f6a-d4d5-11ef-9c2b-0242ac120002'
COMMAND = 'sudo -n -- systemctl restart mariadb.service'
#: Fields the claim rules read: profile_id, ssh_id, unit and member_uuid.
CLAIM_FIELDS = {'profile_id': PID, 'ssh_id': SSH_ID, 'unit': UNIT, 'member_uuid': GCOMM}


class ClaimIdentifierTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myflames-claim-ids-')
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(os.environ, HOME=self.temp.name, USERPROFILE=self.temp.name,
                              MYFLAMES_SECRET_BACKEND='vault')
        env.start()
        self.addCleanup(env.stop)
        self.store = WorkspaceStore(Path(self.temp.name) / 'private' / 'workspace.sqlite3')
        self.ws = types.SimpleNamespace(store=self.store)
        self.addCleanup(self._clear_runs)

    def _clear_runs(self):
        with cluster_recovery._RUN_LOCK:
            cluster_recovery._RUNS.clear()

    def _audit(self, secret, operation=remote_actions.OPERATION):
        conn = {'host': '10.0.0.1', 'port': 3306, 'user': 'dba', 'profile_id': PID}
        safety = {'profile_id': PID, 'profile_name': 'g1', 'type': 'production', 'read_only': False}
        audit = dbops.AuditTrail(self.store, operation, 'ui', connection=conn, safety=safety)
        audit.password = secret
        return audit

    def _target(self, **extra):
        target = {'action': 'service_restart', 'profile_id': PID, 'unit': UNIT, 'ssh_id': SSH_ID,
                  'host_key_fingerprint': 'SHA256:abc', 'remote_access_revision': 3, 'spawned_at': None,
                  'cluster_kind': 'galera', 'member_uuid': GCOMM, 'galera_cluster_uuid': STATE_UUID,
                  'gr_group_name': None}
        target.update(extra)
        return target

    def _node_claim(self, secret, verified=None, **extra):
        self.assertNotIn(secret, COMMAND)  # a secret in the command is refused before any claim
        audit = self._audit(secret)
        remote_actions._claim_attempt(audit, PID, SSH_ID, UNIT, self.ws, COMMAND, self._target(**extra),
                                      verified or {}, gcomm_uuid=GCOMM, galera_cluster_uuid=STATE_UUID)
        return audit

    def _stored(self, audit_id):
        conn = sqlite3.connect(str(self.store.path))
        try:
            conn.row_factory = sqlite3.Row
            return dict(conn.execute('SELECT * FROM audit WHERE id = ?', (audit_id,)).fetchone())
        finally:
            conn.close()

    def _ids(self, rows):
        return [row['id'] for row in rows]

    def test_hex_secret_inside_profile_id_keeps_the_profile_rule_and_recovery_check(self):
        audit = self._node_claim('9e')
        target = json.loads(self._stored(audit.id)['target'])
        for field, value in CLAIM_FIELDS.items():
            self.assertEqual(target[field], value, field)
        self.assertEqual(self._ids(remote_actions._pending_rows(PID, None, None, self.ws)), [audit.id])
        with self.assertRaises(ValueError) as ctx:
            cluster_recovery._remote_pending({'node': PID, 'last_proved_gcomm_uuid': None}, self.ws)
        self.assertIn('Remote management action', str(ctx.exception))

    def test_one_character_secret_keeps_the_ssh_unit_and_gcomm_rules(self):
        # "f" is absent from the command and present in the ssh id, the profile
        # id and the communication UUID.
        audit = self._node_claim('f')
        target = json.loads(self._stored(audit.id)['target'])
        for field, value in CLAIM_FIELDS.items():
            self.assertEqual(target[field], value, field)
        # Another profile on the same SSH connection and unit.
        self.assertEqual(self._ids(remote_actions._pending_rows('other-profile', SSH_ID, UNIT, self.ws)),
                         [audit.id])
        # Another profile that proved the same Galera node (incarnation bytes differ).
        restarted = GCOMM[:19] + 'ffff' + GCOMM[23:]
        self.assertEqual(self._ids(remote_actions._pending_rows('other-profile', None, None, self.ws,
                                                                gcomm_uuid=restarted)), [audit.id])
        with self.assertRaises(ValueError):
            cluster_recovery._remote_pending({'node': 'other-profile', 'last_proved_gcomm_uuid': restarted},
                                             self.ws)
        # A topology action that lists this SSH connection and unit, or this profile.
        topo = remote_cluster_actions._topology_pending_rows(
            self.ws, None, member_specs=[('other-profile', SSH_ID, UNIT, None)])
        self.assertEqual(self._ids(topo), [audit.id])
        topo = remote_cluster_actions._topology_pending_rows(self.ws, None, member_specs=[(PID, None, None, None)])
        self.assertEqual(self._ids(topo), [audit.id])

    def test_cluster_claim_with_hex_secret_keeps_member_rules(self):
        audit = self._audit('9e', remote_actions.CLUSTER_OPERATION)
        remote_cluster_actions._claim_cluster_attempt(
            audit, PID, SSH_ID, UNIT, self.ws, COMMAND, self._target(), {},
            gcomm_uuid=GCOMM, group_name='prod-galera',
            member_specs=[(PID, SSH_ID, UNIT, GCOMM), (PEER, '503d2aae7abe78d851aeba6d8e7de732', UNIT, None)],
            topology_claim=True, galera_cluster_uuid=STATE_UUID)
        target = json.loads(self._stored(audit.id)['target'])
        self.assertEqual(target['profile_id'], PID)
        self.assertEqual(target['member_uuid'], GCOMM)
        self.assertEqual(self._ids(remote_actions._pending_rows(PID, None, None, self.ws)), [audit.id])
        self.assertEqual(self._ids(remote_actions._pending_rows(PEER, None, None, self.ws)), [audit.id])
        with self.assertRaises(ValueError):
            cluster_recovery._remote_pending({'node': PID, 'last_proved_gcomm_uuid': None}, self.ws)

    def test_recovery_advisor_claim_with_hex_secret_blocks_a_remote_action_on_the_node(self):
        audit = self._audit('9e', cluster_recovery.OPERATION)
        node = {'node': PID, 'last_proved_gcomm_uuid': GCOMM}
        cluster_recovery._claim_attempt(audit, {}, node, self.ws, COMMAND,
                                        {'node': PID, 'gcomm_uuid': GCOMM, 'ssh_id': SSH_ID}, {})
        target = json.loads(self._stored(audit.id)['target'])
        self.assertEqual((target['node'], target['gcomm_uuid'], target['ssh_id']), (PID, GCOMM, SSH_ID))
        self.assertEqual(self._ids(remote_actions._pending_rows(PID, None, None, self.ws)), [audit.id])
        self.assertEqual(self._ids(remote_actions._pending_rows('other-profile', None, None, self.ws,
                                                                gcomm_uuid=GCOMM)), [audit.id])

    def test_secret_in_other_target_fields_and_evidence_is_still_hidden(self):
        secret = 'Ssh-Secret-Q7'
        audit = self._node_claim(secret, verified={'proof': {'note': 'host printed %s' % secret}},
                                 note='echo %s' % secret)
        row = self._stored(audit.id)
        self.assertNotIn(secret, json.dumps(row))
        self.assertIn('[redacted]', row['target'])
        self.assertIn('[redacted]', row['verified'])
        conn = sqlite3.connect(str(self.store.path))
        conn.execute('DELETE FROM audit')
        conn.commit()
        conn.close()
        # A short secret survives only inside the identifiers the claim rules read.
        audit = self._node_claim('9e', verified={'proof': {'note': 'output 9e'}}, note='9e')
        row = self._stored(audit.id)
        target = json.loads(row['target'])
        # host_claim and cluster_claim are opaque hashes, stored as given before this fix too.
        kept = set(CLAIM_FIELDS) | {'galera_cluster_uuid', 'host_claim', 'cluster_claim'}
        rest = {k: v for k, v in target.items() if k not in kept}
        self.assertNotIn('9e', json.dumps(rest))
        self.assertNotIn('9e', row['verified'])

    def test_malformed_communication_uuid_is_not_restored(self):
        # Only a UUID-shaped member_uuid is put back; other text keeps the redaction.
        audit = self._node_claim('Q7x', member_uuid='not-a-uuid-Q7x')
        target = json.loads(self._stored(audit.id)['target'])
        self.assertNotIn('Q7x', json.dumps(target))


class ClaimIdentifierRunTests(base.RemoteActionsHarness):
    """A full Phase 2 run: the pending claim is found while the command runs, and
    the SSH secret reaches neither the stored audit row nor the result."""

    def _restart_state(self, frag):
        self.show_text = base._show_block(pid=208, started='@1700000200', frag=frag)
        self.default_sql = dict(
            self.default_sql,
            identity=[['/run/mysqld/mysqld.pid', 'db1.example', '1700000210', '8.4.7']],
            uptime=[['Uptime', '10']],
            main_pid=[['208']],
        )
        self.sftp_files['/run/mysqld/mysqld.pid'] = b'208\n'

    def test_one_character_secret_in_profile_id_still_blocks_while_the_command_runs(self):
        seen = {}

        def handler(argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            on_spawn()
            seen['secret'] = secret
            seen['rows'] = [row['id'] for row in remote_actions._pending_rows('p1', None, None, self.workspace)]
            try:
                cluster_recovery._remote_pending({'node': 'p1', 'last_proved_gcomm_uuid': None}, self.workspace)
            except ValueError:
                seen['recovery_blocked'] = True
            self._restart_state('/usr/lib/systemd/system/mysql.service')
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = handler
        with mock.patch.object(cluster_recovery, '_secret', return_value='1'):
            planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
            res = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)
        self.assertEqual(seen['secret'], '1')
        self.assertEqual(res['status'], 'done', res)
        self.assertEqual(seen['rows'], [res['audit_id']])
        self.assertTrue(seen.get('recovery_blocked'))
        stored = next(r for r in self.store.audit_records() if r['id'] == res['audit_id'])
        self.assertEqual(stored['target']['profile_id'], 'p1')

    def test_secret_in_host_output_and_messages_never_reaches_the_audit_row_or_result(self):
        secret = 'ssh-secret-value-99'
        frag = '/etc/systemd/system/%s/mysql.service' % secret
        self.show_text = base._show_block(frag=frag)
        cases = (
            ('ok', 0, 'restarted, login %s accepted\n' % secret, None),
            ('error', 1, 'Job failed. password was %s\n' % secret, 'remote said %s' % secret),
        )
        for outcome, exit_code, output, reason in cases:
            with self.subTest(outcome=outcome):
                def handler(argv, record, ssh_secret, timeout_s, cancel=None, on_spawn=None,
                            exit_code=exit_code, output=output, reason=reason, outcome=outcome):
                    self.assertEqual(ssh_secret, secret)
                    on_spawn()
                    if exit_code == 0:
                        self._restart_state(frag)
                    return {'exit_code': exit_code, 'output': output, 'truncated': False,
                            'outcome': outcome, 'reason': reason}

                self.write_handler = handler
                planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
                self.assertNotIn(secret, json.dumps(planned))
                res = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)
                self.assertIn(res['status'], ('done', 'failed'), res)
                self.assertNotIn(secret, json.dumps(res))
                conn = sqlite3.connect(str(self.store.path))
                try:
                    row = conn.execute('SELECT * FROM audit WHERE id = ?', (res['audit_id'],)).fetchone()
                finally:
                    conn.close()
                self.assertNotIn(secret, json.dumps(row))
                self.assertIn('[redacted]', json.dumps(row))
                target = json.loads(self._target_column(res['audit_id']))
                self.assertEqual((target['profile_id'], target['unit'], target['ssh_id']),
                                 ('p1', 'mysql.service', self.ssh['id']))
                self._clear_runs()

    def _target_column(self, audit_id):
        conn = sqlite3.connect(str(self.store.path))
        try:
            return conn.execute('SELECT target FROM audit WHERE id = ?', (audit_id,)).fetchone()[0]
        finally:
            conn.close()


class _HostResult(dict):
    """galera_host.run's result shape: display text in output, parse text kept off the items."""


class HostOutputSecretTests(base.RemoteActionsHarness):
    """Variant: host output was parsed after the SSH secret was replaced in it."""

    def test_short_secret_inside_main_pid_still_proves_and_verifies_a_restart(self):
        secret = '0'
        real = self._fake_host_run

        def transported(argv, record, ssh_secret, timeout_s, **kwargs):
            res = real(argv, record, ssh_secret, timeout_s, **kwargs)
            text = res.get('output') or ''
            shown = _HostResult(res, output=text.replace(ssh_secret, '[redacted]'))
            shown._parse_text = text
            return shown

        with mock.patch.object(cluster_recovery, '_secret', return_value=secret), \
                mock.patch.object(galera_host, 'run', side_effect=transported):
            planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
            self.assertEqual(planned['proof']['main_pid'], 104)
            res = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)
        self.assertEqual(res['status'], 'done', res)
        self.assertEqual(res['steps'][0]['verification']['main_pid'], 208)


if __name__ == '__main__':
    unittest.main()


class HostChosenFactsHideTheSecretTests(unittest.TestCase):
    """FXSEC-AB L1: facts are parsed from the host text before the SSH secret
    is replaced, so a state word or a host-chosen alias Id that holds the
    secret must read as unknown, never reach an argv, a refusal or the audit."""

    def _show(self, unit_id, active='active', sub='running', pid='104'):
        return ('Id=%s\nLoadState=loaded\nActiveState=%s\nSubState=%s\nMainPID=%s\n'
                'ExecMainStartTimestamp=Mon 2026-12-07 10:00:00 UTC\nNRestarts=0\n'
                'FragmentPath=/usr/lib/systemd/system/%s\n' % (unit_id, active, sub, pid, unit_id))

    def test_alias_id_holding_the_secret_is_not_read(self):
        from myflames import remote_service
        parsed = remote_service.parse_show(self._show('mariadb.service'), ('mysql.service',), hide=('maria',))
        self.assertEqual([item['unit'] for item in parsed], [])
        plain = remote_service.parse_show(self._show('mariadb.service'), ('mysql.service',))
        self.assertEqual([item['unit'] for item in plain], ['mariadb.service'])

    def test_requested_unit_keeps_its_facts(self):
        from myflames import remote_service
        parsed = remote_service.parse_show(self._show('mariadb.service'), ('mariadb.service',), hide=('maria',))
        self.assertEqual(parsed[0]['unit'], 'mariadb.service')
        self.assertEqual(parsed[0]['active_state'], 'active')

    def test_state_word_holding_the_secret_reads_as_unknown(self):
        from myflames import remote_service
        parsed = remote_service.parse_show(self._show('mysql.service', active='hunter'), ('mysql.service',),
                                           hide=('hunter',))
        self.assertIsNone(parsed[0]['active_state'])
        self.assertEqual(parsed[0]['sub_state'], 'running')
        self.assertNotIn('hunter', json.dumps(parsed))

    def test_numbers_still_parse_when_they_hold_the_secret(self):
        from myflames import remote_service
        parsed = remote_service.parse_show(self._show('mysql.service', pid='4242'), ('mysql.service',), hide=('42',))
        self.assertEqual(parsed[0]['main_pid'], 4242)
