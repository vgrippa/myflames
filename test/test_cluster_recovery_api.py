"""Recovery HTTP boundaries with real consent, policy, token and audit code.

Only the SQL and SSH transports are replayed. The isolated workspace owns its
profiles, host-key file and secrets; no database, SSH service or subprocess is
started by this module. Captured Galera packets are supplemented explicitly
with synthetic install paths and provider configuration for recovery tests.
"""
import base64
import contextlib
import copy
from email.message import Message
import json
from pathlib import Path
import re
import struct
import threading
import types
from unittest import mock

from myflames import cluster, cluster_recovery, connector, dbops, galera_host, galera_peers, galera_recovery
from myflames import read_cancel, sftp, ssh_connections, ui
from test_chart_data import validate
from test_connection_groups import GroupCase
from test_cluster_peers_api import ClusterPeerClients
import test_galera_peers as peers
import test_galera_recovery as recovery_fixtures


ROOT = Path(__file__).resolve().parent.parent
BASE = '/api/live/cluster/recovery/'
SECRET = 'ssh-private-recovery-credential'


class FileTransport:
    """One in-memory SFTP login with bounded, reason-bearing file reads."""

    def __init__(self, owner, record):
        self.owner, self.record = owner, record
        self.closed = False
        self.reads = []
        owner.file_sessions.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self.closed = True

    def realpath(self, path):
        return path

    def read_small(self, path, limit=65536):
        self.reads.append((path, limit))
        value = self.owner.files.get(self.record['host'], {}).get(path)
        if isinstance(value, BaseException):
            raise value
        if value is None:
            raise sftp.SftpError('No such file', reason='missing')
        raw = value.encode('utf-8') if isinstance(value, str) else value
        if len(raw) > limit:
            raise sftp.SftpError('Too large', reason='too_large')
        return raw


class ClusterRecoveryAPITests(GroupCase):
    def setUp(self):
        super(ClusterRecoveryAPITests, self).setUp()
        self.workspace = types.SimpleNamespace(store=self.store, token='test-token')
        self.names = ['galera-%d' % index for index in (1, 2, 3)]
        self.profiles = [self.save(name, 'G', type='development') for name in self.names]
        self.active = self.profiles[0]
        self.connection = dict(self.request(self.active), group_name='G')
        self.answers = {name + '.example': peers.recording('galera-healthy-' + name)
                        for name in self.names}
        for answer in self.answers.values():
            answer['variables'].update(
                datadir='/srv/database', wsrep_data_home_dir='/srv/provider',
                wsrep_provider_options='base_dir=/srv/provider; pc.ignore_quorum=FALSE; '
                                       'pc.ignore_sb=FALSE; pc.recovery=TRUE;')
        self.clients = ClusterPeerClients(self.answers)
        self.files, self.file_sessions, self.ssh_records = {}, [], {}
        self.secret = None
        # Replay local ssh configuration/key lookup subprocesses too. Trust
        # parsing and fingerprint binding remain real, with no user SSH config.
        for patcher in (
                mock.patch.object(sftp, 'find_ssh', return_value='/synthetic/ssh'),
                mock.patch.object(sftp, 'known_hosts_config', return_value=([], [])),
                mock.patch.object(connector, '_run_bounded', side_effect=self.local_ssh)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def local_ssh(self, argv, *args, **kwargs):
        if '-G' in argv:
            host = argv[-1]
            port = argv[argv.index('-p') + 1] if '-p' in argv else '22'
            user = argv[argv.index('-l') + 1] if '-l' in argv else 'operator'
            config = ('hostname %s\nport %s\nuser %s\nstricthostkeychecking true\n'
                      'updatehostkeys false\npermitlocalcommand no\ncontrolmaster false\n'
                      'requesttty no\nuserknownhostsfile none\nglobalknownhostsfile %s\n') % (
                          host, port, user, ssh_connections.known_hosts_file(self.store))
            return types.SimpleNamespace(returncode=0, stdout=config.encode('utf-8'), stderr=b'')
        if '-F' in argv:
            host, path = argv[argv.index('-F') + 1], argv[argv.index('-f') + 1]
            raw = Path(path).read_text(encoding='ascii')
            matches = [line for line in raw.splitlines() if line.split(' ', 1)[0] == host]
            return types.SimpleNamespace(returncode=0 if matches else 1,
                                         stdout=('\n'.join(matches) + '\n').encode('ascii'), stderr=b'')
        raise AssertionError('Unexpected local process: %r' % argv)

    def request_api(self, verb, payload):
        return self.assert_schema(ui.api_response(BASE + verb, payload, self.workspace))

    def collect(self, session=None):
        payload = {'connection': self.connection}
        if session is not None:
            payload['session'] = session
        return self.request_api('collect', payload)

    def evidence(self, report, node, kind, **extra):
        return self.request_api('evidence', dict(session=report['session'], node=node, kind=kind, **extra))

    def command_rows(self, report, node):
        return self.request_api('commands', {'session': report['session'], 'node': node})['commands']

    def review(self, report, node, row='recover'):
        return self.request_api('review', {'session': report['session'], 'node': node, 'row_id': row})

    def run_review(self, report, node, review, **changes):
        payload = dict(session=report['session'], node=node, row_id=review['row_id'],
                       token=review['token'], typed=node)
        payload.update(changes)
        return self.request_api('run', payload)

    def post(self, verb, payload, cancellable=None):
        handler = object.__new__(ui.WorkspaceHandler)
        handler.path, handler.server = BASE + verb, self.workspace
        handler.headers = Message()
        body = json.dumps(payload).encode('utf-8')
        handler.headers['Content-Type'] = 'application/json'
        handler.headers['Content-Length'] = str(len(body))
        handler.headers['X-Myflames-Token'] = self.workspace.token
        handler._local_request = lambda: True
        handler._authenticated = lambda: True
        handler._read_body = lambda size: body
        handler._send = mock.Mock()
        if cancellable is not None:
            handler.connection = object()
            handler._cancellable_read = cancellable
        handler.do_POST()
        return handler._send.call_args[0][:2] if handler._send.called else (None, None)

    @contextlib.contextmanager
    def transport(self):
        with mock.patch.object(connector, 'MySQLConnection', side_effect=self.clients.connect), \
                mock.patch.object(sftp, 'SftpSession', side_effect=lambda **kw:
                                  FileTransport(self, {'host': kw['spec']['ssh_host']})):
            yield
        self.assertEqual(self.clients.active, 0)
        self.assertTrue(all(conn.closed for conn in self.clients.instances))
        self.assertTrue(all(conn.closed for conn in self.file_sessions))

    def assert_schema(self, report):
        schema = json.loads((ROOT / 'docs/schemas/galera-recovery-1.0.json').read_text(encoding='utf-8'))
        validate(report, schema)
        self.assertNotIn('recovery_nodes', json.dumps(report))
        self.assertNotIn('test-password', json.dumps(report))
        self.assertNotIn(SECRET, json.dumps(report))
        return report

    def link(self, name, password=False, trusted=True):
        draft = dict(name='SSH ' + name, host=name + '.ssh.example', port=22,
                     user='operator', auth='password' if password else 'agent',
                     key_path='', remote_dir='', local_dir='')
        payload = {'connection': draft}
        if password:
            payload['secret'] = SECRET
            self.secret = SECRET
        public = ssh_connections.save(self.store, payload)['connection']
        self.ssh_records[name] = public
        if trusted:
            algorithm = b'ssh-ed25519'
            blob = struct.pack('>I', len(algorithm)) + algorithm + struct.pack('>I', 32) + bytes(range(32))
            line = '%s ssh-ed25519 %s\n' % (draft['host'], base64.b64encode(blob).decode('ascii'))
            with open(ssh_connections.known_hosts_file(self.store), 'a', encoding='utf-8') as output:
                output.write(line)
        gcomm = self.answers[name + '.example']['status']['wsrep_gcomm_uuid']
        install = recovery_fixtures.installation()
        self.store.galera_node_save(name, {
            'ssh_connection_id': public['id'], 'sftp_state_dir': '/data', 'sudo': False,
            'install': install,
            'install_provenance': {'kind': 'user', 'datadir': 'sql', 'state_dir': 'sql',
                                   'at': '2026-11-29T00:00:00Z', 'gcomm_uuid': gcomm}})
        self.files[draft['host']] = {
            '/data/grastate.dat': recovery_fixtures.grastate(seqno=-1),
            '/data/gvwstate.dat': recovery_fixtures.saved_view(local=gcomm, members=[gcomm], uuid=gcomm),
        }
        return public

    def prepare_stopped(self, password=False, missing_view=False):
        for name in self.names:
            self.link(name, password=password)
        # First prove the node's engine and gcomm identity while SQL answers.
        with self.transport():
            report = self.collect()
        for name in self.names:
            self.clients.failures[name + '.example'] = connector.ConnectorError('Connection refused')
            if missing_view:
                self.files[self.ssh_records[name]['host']].pop('/data/gvwstate.dat')
        with self.transport():
            report = self.collect(report['session'])
        for name in self.names:
            report = self.evidence(report, name, 'stopped')
            report = self.evidence(report, name, 'still_off')
        return report

    def enable_runs(self):
        self.store.set_ui_preferences({'galera_host_commands': 'ssh_after_review'})

    def test_collect_requires_group_before_credentials_or_transports(self):
        outside = self.save('outside', 'Other')
        for connection in (None, {}, self.request(self.active),
                           dict(self.request(outside), group_name='G'),
                           dict(self.connection, host='unsaved.example')):
            with self.subTest(connection=connection), \
                    mock.patch.object(self.store, 'connection_with_saved_password') as password, \
                    mock.patch.object(connector, 'MySQLConnection') as sql, \
                    mock.patch.object(sftp, 'SftpSession') as ssh:
                status, result = self.post('collect', {'connection': connection})
                self.assertEqual(status, 400, result)
                password.assert_not_called()
                sql.assert_not_called()
                ssh.assert_not_called()

    def test_unknown_fields_are_rejected_before_any_side_effect(self):
        payloads = {
            'collect': {'connection': self.connection},
            'node': {'connection': self.connection, 'profile_id': self.names[0],
                     'ssh_connection_id': None, 'sftp_state_dir': None, 'sudo': False},
            'evidence': {'session': 'unknown', 'node': self.names[0], 'kind': 'stopped'},
            'commands': {'session': 'unknown', 'node': self.names[0]},
            'review': {'session': 'unknown', 'node': self.names[0], 'row_id': 'recover'},
            'run': {'session': 'unknown', 'node': self.names[0], 'row_id': 'recover',
                    'token': 'unknown', 'typed': self.names[0]},
        }
        with mock.patch.object(connector, 'MySQLConnection') as sql, \
                mock.patch.object(sftp, 'SftpSession') as ssh, \
                mock.patch.object(galera_host, 'run') as run:
            for verb, payload in payloads.items():
                for field, value in (('argv', ['mariadbd', '--wsrep-recover']),
                                     ('seqno', '9007199254740993'), ('path', '/evil')):
                    with self.subTest(verb=verb, field=field):
                        status, result = self.post(verb, dict(payload, **{field: value}))
                        self.assertEqual(status, 400, result)
            sql.assert_not_called()
            ssh.assert_not_called()
            run.assert_not_called()

    def test_collect_keeps_unread_inventory_and_never_assumes_stopped(self):
        self.clients.failures[self.names[1] + '.example'] = connector.ConnectorError('Connection refused')
        with self.transport():
            result = self.assert_schema(self.collect())
        nodes = {row['profile_id']: row for row in result['nodes'] if row['profile_id']}
        self.assertEqual(set(nodes), set(self.names))
        self.assertEqual(nodes[self.names[1]]['sql'], 'failed')
        self.assertIsNone(nodes[self.names[1]]['running'])
        self.assertIsNone(nodes[self.names[1]]['evidence']['seqno'])
        self.assertFalse(result['inventory_complete'])
        self.assertEqual(result['plan']['decision'], 'refuse')
        self.assertEqual(len(self.clients.instances), 3)
        self.assertEqual(len({conn.host for conn in self.clients.instances}), 3)

    def test_collect_does_not_persist_topology_identity(self):
        before = self.store.list('profile')
        with self.transport(), mock.patch.object(self.store, 'record_topology_identity') as identity:
            self.assert_schema(self.collect())
        identity.assert_not_called()
        self.assertEqual(self.store.list('profile'), before)

    def test_collect_uses_active_sampler_and_returns_decimal_text(self):
        self.answers[self.active['host']]['status']['wsrep_last_committed'] = '9007199254740993'
        self.answers[self.active['host']]['status']['wsrep_cluster_conf_id'] = '9007199254740995'
        with self.transport():
            report = self.assert_schema(self.collect())
        active = next(row for row in report['nodes'] if row['profile_id'] == self.active['id'])
        self.assertEqual(active['evidence']['seqno'], '9007199254740993')
        self.assertEqual(active['evidence']['conf_id'], '9007199254740995')
        self.assertEqual(active['sql'], 'read')
        self.assertEqual(active['install']['datadir'], '/srv/database')
        self.assertNotIn('wsrep_provider_options', json.dumps(report))

    def test_session_rejects_other_requesting_connection_group_and_generation(self):
        with self.transport():
            report = self.collect()
        other_connection = dict(self.request(self.profiles[1]), group_name='G')
        with mock.patch.object(connector, 'MySQLConnection') as sql:
            with self.assertRaises(ValueError):
                self.request_api('collect', {'connection': other_connection, 'session': report['session']})
            sql.assert_not_called()
        self.store.delete_connection_group('G')
        self.store.save_connection_group('G', self.names)
        with self.assertRaises(ValueError):
            self.command_rows(report, self.names[0])
        self.store.assign_profile_group([self.active['id']], 'Other')
        with self.assertRaises(ValueError):
            self.evidence(report, self.names[0], 'stopped')

    def test_session_cannot_cross_workspace_instance(self):
        with self.transport():
            report = self.collect()
        other = types.SimpleNamespace(store=self.store, token='different-workspace')
        with self.assertRaises(ValueError):
            ui.api_response(BASE + 'commands', {'session': report['session'], 'node': self.names[0]}, other)

    def test_node_link_is_group_bound_and_does_not_open_connections(self):
        saved = self.link(self.names[0])
        outside = self.save('outside', 'Other')
        with mock.patch.object(connector, 'MySQLConnection') as sql, \
                mock.patch.object(sftp, 'SftpSession') as ssh, \
                mock.patch.object(self.store, 'connection_with_saved_password') as password:
            status, result = self.post('node', {
                'connection': self.connection, 'profile_id': self.names[0],
                'ssh_connection_id': saved['id'], 'sftp_state_dir': '/different', 'sudo': True})
            self.assertEqual(status, 200, result)
            self.assert_schema(result)
            status, result = self.post('node', {
                'connection': self.connection, 'profile_id': outside['id'],
                'ssh_connection_id': saved['id'], 'sftp_state_dir': None, 'sudo': False})
            self.assertEqual(status, 400, result)
            password.assert_not_called()
            sql.assert_not_called()
            ssh.assert_not_called()
        record = self.store.galera_node_effective(self.names[0])
        self.assertEqual(record['sftp_state_dir'], '/different')
        self.assertTrue(record['sudo'])
        self.assertEqual(record['install']['datadir'], '/srv/database')

    def test_permission_denied_sentence_and_missing_view_are_distinct(self):
        for name in self.names:
            self.link(name)
            self.clients.failures[name + '.example'] = connector.ConnectorError('Connection refused')
        target = self.ssh_records[self.names[0]]['host']
        self.files[target]['/data/grastate.dat'] = sftp.SftpError('Permission denied', reason='permission')
        second = self.ssh_records[self.names[1]]['host']
        self.files[second].pop('/data/gvwstate.dat')
        with self.transport():
            result = self.assert_schema(self.collect())
        expected = ('The SSH user cannot read /data/grastate.dat (permission denied). '
                    'Add it to the group that owns the data directory, often mysql, then read again.')
        self.assertIn(expected, json.dumps(result))
        self.assertNotIn('No such file', json.dumps(result))
        self.assertEqual(len(self.file_sessions), 3)

    def test_collect_is_cancellable_and_not_server_refresh(self):
        self.assertIn(BASE + 'collect', ui._CANCELLABLE_READ_PATHS)
        self.assertNotIn(BASE + 'collect', ui._SERVER_VIEW_PATHS)
        callback = mock.Mock(return_value={'cancelled': True})
        self.assertEqual(self.post('collect', {'connection': self.connection}, callback),
                         (200, {'cancelled': True}))
        callback.assert_called_once()

    def test_hostile_sql_path_never_becomes_a_runnable_command(self):
        for answer in self.answers.values():
            answer['variables']['datadir'] = '/srv/db;touch /tmp/unsafe'
        with self.transport():
            report = self.collect()
        for name in self.names:
            rows = self.command_rows(report, name)
            self.assertFalse(any(row['runnable'] for row in rows))
            self.assertNotIn('touch /tmp/unsafe', json.dumps(rows))

    def test_install_unknown_fields_and_evidence_values_are_rejected(self):
        with self.transport():
            report = self.collect()
        invalid = [dict(recovery_fixtures.installation(), argv=['mariadbd']),
                   dict(recovery_fixtures.installation(), seqno='42'),
                   dict(recovery_fixtures.installation(), datadir='/data;shutdown')]
        for facts in invalid:
            with self.subTest(facts=facts), self.assertRaises(ValueError):
                self.evidence(report, self.names[0], 'install', facts=facts)
        for kind in ('stopped', 'inventory_complete', 'ack', 'still_off'):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.evidence(report, self.names[0], kind, facts={'seqno': '42'})

    def test_no_cli_or_mcp_path_reaches_recovery_or_host_runner(self):
        paths = [ROOT / 'myflames/cli.py', ROOT / 'myflames/workspace_cli.py'] + sorted(
            (ROOT / 'myflames').glob('mcp*.py'))
        self.assertGreater(len(paths), 1)
        for path in paths:
            with self.subTest(path=path.name):
                self.assertNotRegex(path.read_text(encoding='utf-8'),
                                    r'cluster_recovery|galera_host|cluster/recovery')

    def test_review_run_mode_typed_name_and_untrusted_key_are_server_gates(self):
        report = self.prepare_stopped()
        with self.transport(), mock.patch.object(galera_host, 'run') as run:
            with self.assertRaises(ValueError):
                self.review(report, self.names[0])
            self.enable_runs()
            review = self.review(report, self.names[0])
            self.assertEqual(review['typed'], self.names[0])
            self.assertIn('operator@', review['ssh_target'])
            self.assertIn('SHA256:', review['host_key_fingerprint'])
            self.assertIn('operator', review['runs_as'])
            with self.assertRaises(ValueError):
                self.run_review(report, self.names[0], review, typed='another-node')
            self.store.set_ui_preferences({'galera_host_commands': 'show'})
            with self.assertRaises(ValueError):
                self.run_review(report, self.names[0], review)
            run.assert_not_called()
        self.enable_runs()
        with open(ssh_connections.known_hosts_file(self.store), 'w', encoding='utf-8') as output:
            output.write('')
        with self.assertRaises(ValueError):
            self.review(report, self.names[0])

    def test_read_only_host_command_refusal_is_audited(self):
        self.store.set_profile_safety(self.names[0], read_only=True)
        report = self.prepare_stopped()
        self.enable_runs()
        with mock.patch.object(galera_host, 'run') as run, self.assertRaises(ValueError):
            self.review(report, self.names[0])
        run.assert_not_called()
        rows = [row for row in self.store.audit_records() if row['operation'] == 'galera_host_command']
        self.assertTrue(rows)
        self.assertTrue(any(row['status'] == 'refused' for row in rows), rows)
        self.assertFalse(any(row['status'] == 'pending' for row in rows))

    def test_run_requires_consumed_token_and_audit_attempt_before_transport(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            registry = ui._review_tokens(self.workspace)
            output = recovery_fixtures.recovery_log(recovery_fixtures.HISTORY + ':9007199254740993')
            def run(argv, record, secret, timeout_s, **kwargs):
                self.assertNotIn(review['token'], registry.entries)
                pending = self.store.audit_records(status='pending')
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]['operation'], 'galera_host_command')
                self.assertEqual(timeout_s, 900)
                self.assertEqual(argv, review['argv'])
                self.assertIsNotNone(kwargs.get('cancel'))
                return {'exit_code': 0, 'output': output, 'truncated': False, 'outcome': 'ok', 'reason': None}
            with mock.patch.object(galera_host, 'run', side_effect=run) as runner:
                result = self.run_review(report, self.names[0], review)
                self.assertEqual(result['result']['outcome'], 'ok')
                recovered = next(row for row in result['report']['nodes'] if row['profile_id'] == self.names[0])
                self.assertEqual(recovered['evidence']['source'], 'recovered')
                with self.assertRaises(ValueError):
                    self.run_review(report, self.names[0], review)
                runner.assert_called_once()
        audits = self.store.audit_records()
        succeeded = [row for row in audits if row['status'] == 'ok']
        self.assertEqual(len(succeeded), 1)
        self.assertEqual(succeeded[0]['after']['exit_code'], 0)
        self.assertRegex(succeeded[0]['after']['output_sha256'], r'^[0-9a-f]{64}$')
        self.assertLessEqual(len(succeeded[0]['after']['output_preview'].encode('utf-8')), 4096)
        self.assertFalse(self.store.audit_records(status='pending'))

    def test_token_cannot_change_node_row_ssh_install_or_node_revision(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            with mock.patch.object(galera_host, 'run') as run:
                for changes in ({'node': self.names[1]}, {'row_id': 'bootstrap'}, {'token': 'forged'}):
                    with self.subTest(changes=changes), self.assertRaises(ValueError):
                        payload = dict(session=report['session'], node=self.names[0], row_id='recover',
                                       token=review['token'], typed=self.names[0])
                        payload.update(changes)
                        self.request_api('run', payload)
                run.assert_not_called()
            for mutation in ('ssh', 'install', 'node_revision'):
                with self.subTest(mutation=mutation):
                    report = self.collect(report['session'])
                    for name in self.names:
                        report = self.evidence(report, name, 'stopped')
                        report = self.evidence(report, name, 'still_off')
                    review = self.review(report, self.names[0])
                    if mutation == 'ssh':
                        current = self.ssh_records[self.names[0]]
                        draft = {key: current[key] for key in ssh_connections._FIELDS}
                        ssh_connections.save(self.store, {'connection': dict(draft, id=current['id'], name='Changed SSH')})
                    elif mutation == 'install':
                        install = recovery_fixtures.installation(os_user='differentuser')
                        report = self.evidence(report, self.names[0], 'install', facts=install)
                    else:
                        value = self.store.galera_node_effective(self.names[0])
                        self.store.galera_node_save(self.names[0], value)
                    with mock.patch.object(galera_host, 'run') as run, self.assertRaises(ValueError):
                        self.run_review(report, self.names[0], review)
                    run.assert_not_called()

    def test_missing_gvwstate_warns_but_changed_host_proof_refuses(self):
        report = self.prepare_stopped(missing_view=True)
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            self.assertIn('host identity not proved: grastate uuid only', json.dumps(review['warnings']).lower())
            host = self.ssh_records[self.names[0]]['host']
            other = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
            self.files[host]['/data/gvwstate.dat'] = recovery_fixtures.saved_view(local=other, members=[other], uuid=other)
            with mock.patch.object(galera_host, 'run') as run, self.assertRaises(ValueError):
                self.run_review(report, self.names[0], review)
            run.assert_not_called()

    def test_recovery_rereads_grastate_and_refuses_changed_position(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            self.files[self.ssh_records[self.names[0]]['host']]['/data/grastate.dat'] = recovery_fixtures.grastate(seqno=42)
            with mock.patch.object(galera_host, 'run') as run, self.assertRaises(ValueError):
                self.run_review(report, self.names[0], review)
            run.assert_not_called()

    def test_pending_audit_prevents_another_run_on_node(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            profile = self.store.get('profile', self.names[0])
            route = dict(self.request(profile), profile_name=profile['name'], group_name='G',
                         group_generation=profile['group_generation'])
            audit = dbops.AuditTrail(self.store, 'galera_host_command', 'ui', connection=route)
            audit.attempt([review['command']], target={'node': self.names[0]})
            with mock.patch.object(galera_host, 'run') as run, self.assertRaises(ValueError):
                self.run_review(report, self.names[0], review)
            run.assert_not_called()

    def test_secret_is_absent_from_command_audit_and_response(self):
        report = self.prepare_stopped(password=True)
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            output = recovery_fixtures.recovery_log(recovery_fixtures.HISTORY + ':77') + SECRET + ' test-password\n'
            def run(argv, record, secret, timeout_s, **kwargs):
                self.assertEqual(secret, SECRET)
                self.assertNotIn(SECRET, json.dumps(argv))
                self.assertNotIn(SECRET, json.dumps(record))
                return {'exit_code': 0, 'output': output, 'truncated': False, 'outcome': 'ok', 'reason': None}
            with mock.patch.object(galera_host, 'run', side_effect=run):
                result = self.run_review(report, self.names[0], review)
        self.assertNotIn(SECRET, json.dumps(review))
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertNotIn(SECRET, json.dumps(self.store.audit_records()))
        self.assertNotIn('test-password', json.dumps(self.store.audit_records()))
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        self.assertNotIn(SECRET, repr(session))
        self.assertNotIn('test-password', repr(session))

    def test_sftp_constructor_error_redacts_known_ssh_secret_before_retention(self):
        self.link(self.names[0], password=True)
        self.clients.failures[self.active['host']] = connector.ConnectorError('Connection refused')
        with self.transport(), mock.patch.object(sftp, 'SftpSession',
                side_effect=ValueError('SSH authentication failed: ' + SECRET)) as login:
            report = self.collect()
        login.assert_called_once()
        active = next(row for row in report['nodes'] if row['profile_id'] == self.active['id'])
        self.assertEqual(active['ssh'], 'failed')
        self.assertIn('[redacted]', active['ssh_reason'])
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        self.assertNotIn(SECRET, repr(session))

    def test_host_runner_exception_redacts_both_known_secrets_from_audit(self):
        report = self.prepare_stopped(password=True)
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            with mock.patch.object(galera_host, 'run', side_effect=ValueError(
                    'SSH failed: ' + SECRET + ' test-password')):
                with self.assertRaises(ValueError) as caught:
                    self.run_review(report, self.names[0], review)
        for value in (str(caught.exception), json.dumps(self.store.audit_records())):
            self.assertNotIn(SECRET, value)
            self.assertNotIn('test-password', value)
            self.assertIn('[redacted]', value)

    def test_inventory_confirmation_and_acknowledgement_gate_bootstrap_commands(self):
        report = self.prepare_stopped(missing_view=True)
        for index, name in enumerate(self.names):
            saved = recovery_fixtures.grastate(seqno=100 - index, safe=1 if index == 0 else 0)
            report = self.evidence(report, name, 'grastate_paste', text=saved)
        self.assertFalse(report['inventory_complete'])
        self.assertEqual(report['plan']['decision'], 'refuse')
        report = self.evidence(report, self.names[0], 'inventory_complete')
        self.assertEqual(report['plan']['decision'], 'bootstrap', report['plan'])
        self.assertFalse(report['acknowledged'])
        self.assertFalse(any(row['id'] == 'bootstrap' and row['argv']
                             for row in self.command_rows(report, self.names[0])))
        report = self.evidence(report, self.names[0], 'ack')
        self.assertTrue(report['acknowledged'])
        self.assertTrue(any(row['id'] == 'bootstrap' and row['argv']
                            for row in self.command_rows(report, self.names[0])))
        report = self.evidence(report, self.names[1], 'grastate_paste',
                               text=recovery_fixtures.grastate(seqno=99))
        self.assertFalse(report['acknowledged'])
        self.assertFalse(any(row['id'] == 'bootstrap' and row['argv']
                             for row in self.command_rows(report, self.names[0])))

    def test_paste_nonce_is_single_use_and_rejects_unknown_and_doubled_markers(self):
        report = self.prepare_stopped()
        row = next(row for row in self.command_rows(report, self.names[0]) if row['id'] == 'recover')
        attempt = row['attempt_id']
        self.assertRegex(attempt, r'^[A-Za-z0-9_-]{22}$')
        self.assertIn(attempt, row['paste_envelope'])
        log = recovery_fixtures.recovery_log(recovery_fixtures.HISTORY + ':9007199254740993')
        marker = 'myflames-attempt %s exit=0\n' % attempt
        for bad in (log, log + 'myflames-attempt unknown exit=0\n', log + marker + marker):
            with self.subTest(text=bad[-80:]), self.assertRaises(ValueError):
                self.evidence(report, self.names[0], 'recovery_paste', text=bad)
        report = self.evidence(report, self.names[0], 'recovery_paste', text=log + marker)
        row = next(item for item in report['nodes'] if item['profile_id'] == self.names[0])
        self.assertEqual(row['evidence']['seqno'], '9007199254740993')
        self.assertIn(row['evidence']['source'], ('pasted', 'recovered'))
        with self.assertRaises(ValueError):
            self.evidence(report, self.names[0], 'recovery_paste', text=log + marker)

    def test_paste_nonce_is_bound_to_install_and_node(self):
        report = self.prepare_stopped()
        row = next(row for row in self.command_rows(report, self.names[0]) if row['id'] == 'recover')
        text = recovery_fixtures.recovery_log(recovery_fixtures.HISTORY + ':77')
        text += 'myflames-attempt %s exit=0\n' % row['attempt_id']
        with self.assertRaises(ValueError):
            self.evidence(report, self.names[1], 'recovery_paste', text=text)
        report = self.evidence(report, self.names[0], 'install',
                               facts=recovery_fixtures.installation(os_user='otheruser'))
        with self.assertRaises(ValueError):
            self.evidence(report, self.names[0], 'recovery_paste', text=text)

    def test_failed_or_truncated_runner_output_never_becomes_recovered_evidence(self):
        report = self.prepare_stopped()
        self.enable_runs()
        for exit_code, outcome, truncated in ((1, 'error', False), (255, 'unknown', False), (0, 'unknown', True)):
            with self.subTest(exit_code=exit_code, truncated=truncated), self.transport():
                report = self.evidence(report, self.names[0], 'stopped')
                review = self.review(report, self.names[0])
                output = recovery_fixtures.recovery_log(recovery_fixtures.HISTORY + ':123')
                result = {'exit_code': exit_code, 'output': output, 'truncated': truncated,
                          'outcome': outcome, 'reason': 'transport incomplete' if truncated else None}
                with mock.patch.object(galera_host, 'run', return_value=result):
                    got = self.run_review(report, self.names[0], review)
                node = next(row for row in got['report']['nodes'] if row['profile_id'] == self.names[0])
                self.assertNotEqual(node['evidence']['source'], 'recovered')
                self.assertEqual(got['result']['outcome'], outcome)

    def test_schema_rejects_numeric_positions_unknown_decision_and_internal_snapshot(self):
        with self.transport():
            report = self.assert_schema(self.collect())
        invalid = copy.deepcopy(report)
        invalid['nodes'][0]['evidence']['seqno'] = 9007199254740993
        with self.assertRaises(AssertionError):
            self.assert_schema(invalid)
        invalid = copy.deepcopy(report)
        invalid['plan']['decision'] = 'start_anywhere'
        with self.assertRaises(AssertionError):
            self.assert_schema(invalid)
        invalid = copy.deepcopy(report)
        invalid['nodes'][0]['recovery_nodes'] = []
        with self.assertRaises(AssertionError):
            self.assert_schema(invalid)

    def test_unsaved_component_member_stays_unread_and_never_becomes_a_login(self):
        active = self.answers[self.active['host']]
        active['status']['wsrep_incoming_addresses'] += ',unsaved.example:3306'
        with self.transport():
            result = self.assert_schema(self.collect())
        missing = [row for row in result['nodes'] if row['profile_id'] is None]
        self.assertTrue(any('unsaved.example' in json.dumps(row) for row in missing), result)
        for row in missing:
            self.assertEqual(row['sql'], 'none')
            self.assertIsNone(row['running'])
        self.assertNotIn('unsaved.example', [conn.host for conn in self.clients.instances])
        self.assertEqual({conn.host for conn in self.clients.instances}, set(self.answers))

    def test_sixteen_saved_nodes_limit_sql_and_sftp_logins(self):
        template = copy.deepcopy(self.answers[self.active['host']])
        for index in range(4, 17):
            name = 'galera-%d' % index
            self.names.append(name)
            self.profiles.append(self.save(name, 'G', type='development'))
            self.answers[name + '.example'] = copy.deepcopy(template)
        for name in self.names:
            self.link(name)
            self.clients.failures[name + '.example'] = connector.ConnectorError('Connection refused')
        with self.transport():
            result = self.assert_schema(self.collect())
        self.assertEqual(len(result['nodes']), 16)
        self.assertEqual(len(self.clients.instances), 16)
        self.assertEqual(len([conn for conn in self.clients.instances if conn.host != self.active['host']]), 15)
        self.assertEqual(len(self.file_sessions), 15)
        self.assertTrue(any('limit of 15' in json.dumps(row) for row in result['nodes']))

    def test_consent_revoked_during_collect_cannot_publish_session(self):
        def revoke(conn, sql):
            self.store.assign_profile_group([self.active['id']], '')
        self.clients.after_query = revoke
        with self.transport(), self.assertRaises(ValueError):
            self.collect()
        registry = cluster_recovery._registry(self.workspace)
        self.assertEqual(len(registry.sessions), 0)

    def _refuse_sftp_after_preparation(self, generation=False):
        target = self.names[1]
        self.link(target, password=True)
        for name in self.names:
            self.clients.failures[name + '.example'] = connector.ConnectorError('Connection refused')
        prepare = ssh_connections.session_spec

        def prepare_then_revoke(record):
            result = prepare(record)
            if generation:
                self.store.delete_connection_group('G')
                self.store.save_connection_group('G', self.names)
            else:
                self.store.assign_profile_group([target], 'Other')
            return result

        with self.transport(), mock.patch.object(ssh_connections, 'session_spec',
                side_effect=prepare_then_revoke) as prepared, mock.patch.object(sftp, 'SftpSession') as login:
            with self.assertRaisesRegex(ValueError,
                    '^This saved connection is outside the current connection group[.]$'):
                self.collect()
        prepared.assert_called_once()
        login.assert_not_called()
        self.assertFalse(cluster_recovery._registry(self.workspace).sessions)

    def test_group_revoked_after_sftp_preparation_sends_no_login(self):
        self._refuse_sftp_after_preparation()

    def test_generation_revoked_after_sftp_preparation_sends_no_login(self):
        self._refuse_sftp_after_preparation(generation=True)

    def _refuse_ssh_after_preparation(self, generation=False):
        report = self.prepare_stopped(password=True)
        self.enable_runs()
        prepare = cluster_recovery._transport_trust
        revoked = []

        def prepare_then_revoke(record, explicit):
            result = prepare(record, explicit)
            # The last reconstruction follows the pending audit and prepares
            # SSH options. Consent must still be checked after it returns.
            if self.store.audit_records(status='pending') and not revoked:
                if generation:
                    self.store.delete_connection_group('G')
                    self.store.save_connection_group('G', self.names)
                else:
                    self.store.assign_profile_group([self.names[0]], 'Other')
                revoked.append(True)
            return result

        with self.transport():
            review = self.review(report, self.names[0])
            with mock.patch.object(cluster_recovery, '_transport_trust', side_effect=prepare_then_revoke), \
                    mock.patch.object(galera_host, 'run') as login:
                with self.assertRaisesRegex(ValueError,
                        '^This saved connection is outside the current connection group[.]$'):
                    self.run_review(report, self.names[0], review)
                login.assert_not_called()
        self.assertEqual(revoked, [True])
        self.assertFalse(self.store.audit_records(status='pending'))

    def test_consent_revoked_during_final_ssh_options_sends_no_host_command(self):
        self._refuse_ssh_after_preparation()

    def test_generation_revoked_during_final_ssh_options_sends_no_host_command(self):
        self._refuse_ssh_after_preparation(generation=True)

    def test_expired_session_refuses_without_network_or_saved_secret_lookup(self):
        with self.transport():
            report = self.collect()
        registry = cluster_recovery._registry(self.workspace)
        registry.sessions[report['session']]['window'].expired = True
        with mock.patch.object(connector, 'MySQLConnection') as sql, \
                mock.patch.object(sftp, 'SftpSession') as ssh, \
                mock.patch.object(self.store, 'connection_with_saved_password') as secret:
            with self.assertRaises(ValueError):
                self.command_rows(report, self.names[0])
            sql.assert_not_called()
            ssh.assert_not_called()
            secret.assert_not_called()

    def test_missing_provider_directory_is_not_inferred_from_datadir(self):
        for answer in self.answers.values():
            answer['variables'].pop('wsrep_data_home_dir', None)
            answer['variables']['wsrep_provider_options'] = 'pc.ignore_quorum=FALSE; pc.ignore_sb=FALSE; pc.recovery=TRUE;'
        with self.transport():
            report = self.collect()
        for row in report['nodes']:
            if row['profile_id']:
                self.assertIsNone(row['install']['state_dir'])
                self.assertEqual(row['install']['datadir'], '/srv/database')

    def test_first_collection_with_every_server_down_cannot_guess_engine(self):
        for name in self.names:
            self.link(name)
            self.clients.failures[name + '.example'] = connector.ConnectorError('Connection refused')
        with self.transport():
            report = self.collect()
        for name in self.names:
            report = self.evidence(report, name, 'stopped')
            rows = self.command_rows(report, name)
            self.assertFalse(any(row['runnable'] for row in rows))
            self.assertTrue(any('engine' in json.dumps(row).lower() for row in rows))

    def test_all_down_new_workspace_reuses_dated_sql_install_facts(self):
        for name in self.names:
            self.link(name)
        with self.transport():
            self.collect()
        saved = {name: self.store.galera_node_effective(name) for name in self.names}
        for name, record in saved.items():
            self.assertEqual(record['install']['engine'], 'mariadb')
            self.assertEqual(record['install']['product'], 'galera')
            self.assertEqual(record['install']['version'], self.answers[name + '.example']['variables']['version'])
            self.assertEqual(record['install']['datadir'], '/srv/database')
            self.assertEqual(record['install']['state_dir'], '/srv/provider')
            self.assertIs(record['install']['config']['pc.recovery'], True)
            for field in ('engine', 'product', 'version', 'datadir', 'state_dir', 'config.pc.recovery'):
                self.assertEqual(record['install_provenance'][field], 'sql')
            self.assertEqual(record['install_provenance']['gcomm_uuid'],
                             self.answers[name + '.example']['status']['wsrep_gcomm_uuid'])
            self.assertTrue(record['install_provenance']['at'])
            self.clients.failures[name + '.example'] = connector.ConnectorError('Connection refused')
        # A fresh workspace has no recovery sessions or in-memory proof cache.
        self.store = type(self.store)(self.store.path)
        self.workspace = types.SimpleNamespace(store=self.store, token='restarted-workspace')
        with self.transport():
            report = self.collect()
        for row in report['nodes']:
            name = row['profile_id']
            if name is None:
                continue
            self.assertEqual(row['sql'], 'failed')
            self.assertIsNone(row['running'])
            self.assertEqual(row['evidence']['gcomm_uuid'], saved[name]['install_provenance']['gcomm_uuid'])
            self.assertIn('from the last read at ' + saved[name]['install_provenance']['at'],
                          ' '.join(row['limits']))
            # Old SQL values do not prove that unsafe overrides are still off.
            self.assertIsNone(row['install']['config']['pc.ignore_sb'])
            self.assertIsNone(row['install']['config']['pc.ignore_quorum'])
            report = self.evidence(report, name, 'stopped')
            report = self.evidence(report, name, 'still_off')
            rows = self.command_rows(report, name)
            self.assertTrue(any(command['id'] == 'recover' and command['runnable'] for command in rows), rows)

    def test_all_down_historical_sql_identity_rejects_wrong_saved_view_before_run(self):
        self.prepare_stopped()
        wrong = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        host = self.ssh_records[self.names[0]]['host']
        self.files[host]['/data/gvwstate.dat'] = recovery_fixtures.saved_view(
            local=wrong, members=[wrong], uuid=wrong)
        self.store = type(self.store)(self.store.path)
        self.workspace = types.SimpleNamespace(store=self.store, token='restarted-workspace')
        with self.transport(), mock.patch.object(galera_host, 'run') as run:
            report = self.collect()
            for name in self.names:
                report = self.evidence(report, name, 'stopped')
                report = self.evidence(report, name, 'still_off')
            report = self.evidence(report, self.names[0], 'inventory_complete')
            self.assertEqual(report['plan']['decision'], 'refuse')
            self.assertIn('gcomm_uuid conflicts with gvwstate.dat my_uuid',
                          ' '.join(report['plan']['reasons']))
            self.assertFalse(any(row['id'] in ('bootstrap', 'start') and row['runnable']
                                 for row in self.command_rows(report, self.names[0])))
            run.assert_not_called()

    def test_user_install_edit_preserves_actual_sql_observation_time(self):
        sql_time = '2026-11-28T01:00:00+00:00'
        edit_time = '2026-11-29T02:00:00+00:00'
        self.link(self.names[0])
        with self.transport(), mock.patch.object(cluster_recovery, '_now', return_value=sql_time):
            report = self.collect()
        with mock.patch.object(cluster_recovery, '_now', return_value=edit_time):
            report = self.evidence(report, self.names[0], 'install',
                                   facts=recovery_fixtures.installation(os_user='otheruser'))
        record = self.store.galera_node_effective(self.names[0])
        self.assertEqual(record['install_provenance']['at'], edit_time)
        self.assertEqual(record['install_provenance']['sql_at'], sql_time)
        self.assertEqual(record['install_provenance']['engine'], 'sql')
        self.assertEqual(record['install_provenance']['os_user'], 'user')
        for name in self.names:
            self.clients.failures[name + '.example'] = connector.ConnectorError('Connection refused')
        self.store = type(self.store)(self.store.path)
        self.workspace = types.SimpleNamespace(store=self.store, token='restarted-workspace')
        with self.transport():
            report = self.collect()
        node = next(row for row in report['nodes'] if row['profile_id'] == self.names[0])
        self.assertIn('from the last read at ' + sql_time, ' '.join(node['limits']))
        self.assertNotIn('from the last read at ' + edit_time, ' '.join(node['limits']))

    def test_all_down_user_install_identifies_engine_without_claiming_sql_proof(self):
        for name in self.names:
            self.clients.failures[name + '.example'] = connector.ConnectorError('Connection refused')
        with self.transport():
            report = self.collect()
        for name, engine, product, program in ((self.names[0], 'mariadb', 'galera', 'mariadbd'),
                                               (self.names[1], 'mysql', 'pxc', 'mysqld')):
            with self.subTest(engine=engine):
                install = dict(recovery_fixtures.installation(engine=engine), engine=engine, product=product)
                report = self.evidence(report, name, 'install', facts=install)
                saved = self.store.galera_node_effective(name)
                self.assertEqual(saved['install']['engine'], engine)
                self.assertEqual(saved['install']['product'], product)
                self.assertEqual(saved['install_provenance']['engine'], 'user')
                self.assertEqual(saved['install_provenance']['product'], 'user')
                self.assertIsNone(saved['install_provenance'].get('gcomm_uuid'))
                report = self.evidence(report, name, 'stopped')
                report = self.evidence(report, name, 'grastate_paste', text=recovery_fixtures.grastate(seqno=-1))
                row = next(row for row in self.command_rows(report, name) if row['id'] == 'recover')
                self.assertTrue(row['runnable'], row)
                self.assertEqual(row['argv'][0], program)
                node = next(row for row in report['nodes'] if row['profile_id'] == name)
                self.assertIsNone(node['evidence']['gcomm_uuid'])
        self.assertTrue(any(row['id'] == 'need-engine' for row in self.command_rows(report, self.names[2])))
        report = self.evidence(report, self.names[2], 'install',
                               facts=dict(recovery_fixtures.installation(engine='mysql'),
                                          engine='mysql', product='galera'))
        rows = self.command_rows(report, self.names[2])
        self.assertFalse(any(row['runnable'] for row in rows))
        self.assertIn('Not checked against Galera Cluster for MySQL 8 sources yet.', json.dumps(rows))

    def test_install_evidence_rejects_unknown_or_conflicting_engine_product(self):
        with self.transport():
            report = self.collect()
        before = self.store.galera_node_effective(self.names[0])
        for engine, product in (('postgres', 'galera'), ('mariadb', 'pxc'), ('mysql', 'galera'),
                                (True, 'galera'), ('mysql', 'pxc')):
            with self.subTest(engine=engine, product=product), self.assertRaises(ValueError):
                self.evidence(report, self.names[0], 'install',
                              facts=dict(recovery_fixtures.installation(), engine=engine, product=product))
            self.assertEqual(self.store.galera_node_effective(self.names[0]), before)

    def test_old_sql_install_facts_are_ignored_after_group_generation_changes(self):
        with self.transport():
            self.collect()
        self.store.delete_connection_group('G')
        self.store.save_connection_group('G', self.names)
        for name in self.names:
            self.clients.failures[name + '.example'] = connector.ConnectorError('Connection refused')
        self.workspace = types.SimpleNamespace(store=self.store, token='new-workspace')
        with self.transport():
            report = self.collect()
        for name in self.names:
            self.assertIsNone(self.store.galera_node_effective(name))
            rows = self.command_rows(report, name)
            self.assertTrue(any(row['id'] == 'need-engine' for row in rows))

    def prepare_start_plan(self, restart_all=False):
        report = self.prepare_stopped(missing_view=True)
        members = [self.answers[name + '.example']['status']['wsrep_gcomm_uuid'] for name in self.names]
        for index, name in enumerate(self.names):
            host = self.ssh_records[name]['host']
            self.files[host]['/data/grastate.dat'] = recovery_fixtures.grastate(
                seqno=100 - index, safe=1 if index == 0 else 0)
            if restart_all:
                self.files[host]['/data/gvwstate.dat'] = recovery_fixtures.saved_view(
                    local=members[index], members=members, uuid=members[0])
        with self.transport():
            report = self.collect(report['session'])
        for name in self.names:
            report = self.evidence(report, name, 'stopped')
            report = self.evidence(report, name, 'still_off')
        report = self.evidence(report, self.names[0], 'inventory_complete')
        if not restart_all:
            report = self.evidence(report, self.names[0], 'ack')
        self.enable_runs()
        return report

    def test_bootstrap_and_start_recollect_before_running_exact_reviewed_argv(self):
        for restart_all in (False, True):
            with self.subTest(restart_all=restart_all):
                # Reuse one fixture because SSH connection names are unique.
                if restart_all:
                    for name in self.names:
                        record = self.ssh_records[name]
                        ssh_connections.delete(self.store, record['id'])
                    self.clients.failures.clear()
                report = self.prepare_start_plan(restart_all)
                row_id = 'start' if restart_all else 'bootstrap'
                self.assertEqual(report['plan']['decision'], 'restart_all' if restart_all else 'bootstrap')
                with self.transport():
                    review = self.review(report, self.names[0], row_id)
                    calls_before = len(self.clients.calls)
                    def run(argv, record, secret, timeout_s, **kwargs):
                        self.assertEqual(len(self.clients.calls) - calls_before, 3)
                        self.assertEqual(argv, review['argv'])
                        self.assertEqual(timeout_s, 900)
                        return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}
                    with mock.patch.object(galera_host, 'run', side_effect=run) as runner:
                        result = self.run_review(report, self.names[0], review)
                    runner.assert_called_once()
                    self.assertEqual(result['status'], 'ok')

    def test_bootstrap_refuses_when_recollection_finds_a_more_advanced_node(self):
        report = self.prepare_start_plan()
        with self.transport():
            review = self.review(report, self.names[0], 'bootstrap')
            host = self.ssh_records[self.names[1]]['host']
            self.files[host]['/data/grastate.dat'] = recovery_fixtures.grastate(seqno=200, safe=1)
            with mock.patch.object(galera_host, 'run') as runner:
                with self.assertRaisesRegex(ValueError, 'Nothing was run'):
                    self.run_review(report, self.names[0], review)
                runner.assert_not_called()

    def test_ssh_edit_during_audit_insert_cannot_reach_runner(self):
        report = self.prepare_stopped()
        self.enable_runs()
        original = self.store.audit_insert
        def insert_then_edit(row):
            result = original(row)
            saved = self.ssh_records[self.names[0]]
            draft = {key: saved[key] for key in ssh_connections._FIELDS}
            ssh_connections.save(self.store, {'connection': dict(draft, id=saved['id'], name='Edited during audit')})
            return result
        with self.transport():
            review = self.review(report, self.names[0])
            with mock.patch.object(self.store, 'audit_insert', side_effect=insert_then_edit), \
                    mock.patch.object(galera_host, 'run') as runner:
                with self.assertRaisesRegex(ValueError, 'Nothing was run|nothing was run'):
                    self.run_review(report, self.names[0], review)
                runner.assert_not_called()
        self.assertFalse(self.store.audit_records(status='pending'))

    def test_same_node_run_is_exclusive_and_cancel_sets_runner_event(self):
        report = self.prepare_stopped()
        self.enable_runs()
        entered, release = threading.Event(), threading.Event()
        outcomes = []
        errors = []
        def runner(argv, record, secret, timeout_s, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError('Test did not release the fake host command.')
            self.assertTrue(kwargs['cancel'].is_set())
            return {'exit_code': None, 'output': '', 'truncated': False, 'outcome': 'unknown', 'reason': 'Cancelled'}
        with self.transport():
            review = self.review(report, self.names[0])
            def send():
                try:
                    outcomes.append(self.run_review(report, self.names[0], review))
                except BaseException as exc:
                    errors.append(exc)
            with mock.patch.object(galera_host, 'run', side_effect=runner) as run:
                thread = threading.Thread(target=send)
                thread.start()
                try:
                    self.assertTrue(entered.wait(5))
                    with self.assertRaisesRegex(ValueError, 'already running'):
                        self.run_review(report, self.names[0], review)
                    result = self.request_api('cancel', {'session': report['session'], 'node': self.names[0]})
                    self.assertTrue(result['cancelled'])
                finally:
                    release.set()
                    thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(outcomes[0]['status'], 'unknown')
                run.assert_called_once()
        progress = ui._action_progress(self.workspace).get(review['progress_id'])
        self.assertEqual(progress['phase'], 'finished')
        self.assertEqual(progress['status'], 'unknown')

    def test_matching_address_does_not_map_an_unread_saved_route_to_component_member(self):
        target = self.names[1] + '.example'
        self.clients.failures[target] = connector.ConnectorError('Connection refused')
        self.answers[self.active['host']]['status']['wsrep_incoming_addresses'] += ',' + target + ':3306'
        with self.transport():
            result = self.collect()
        unresolved = [row for row in result['nodes'] if row['profile_id'] is None]
        self.assertTrue(any(target in json.dumps(row) for row in unresolved), result)
        saved = next(row for row in result['nodes'] if row['profile_id'] == self.names[1])
        self.assertEqual(saved['sql'], 'failed')

    def test_host_proof_loss_is_covered_by_the_reviewed_conditional_warning(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            self.assertIn('If gvwstate.dat is missing at execution:', json.dumps(review['warnings']))
            self.assertIn('grastate UUID only', json.dumps(review['warnings']))
            self.files[self.ssh_records[self.names[0]]['host']].pop('/data/gvwstate.dat')
            outcome = {'exit_code': 1, 'output': '', 'truncated': False, 'outcome': 'error', 'reason': None}
            with mock.patch.object(galera_host, 'run', return_value=outcome) as runner:
                result = self.run_review(report, self.names[0], review)
            runner.assert_called_once()
            self.assertEqual(result['status'], 'error')

    def test_bootstrap_checks_file_position_again_after_recollection(self):
        report = self.prepare_start_plan()
        original = cluster_recovery._collect_into
        def collect_then_change(*args, **kwargs):
            result = original(*args, **kwargs)
            host = self.ssh_records[self.names[0]]['host']
            self.files[host]['/data/grastate.dat'] = recovery_fixtures.grastate(seqno=1, safe=0)
            return result
        with self.transport():
            review = self.review(report, self.names[0], 'bootstrap')
            with mock.patch.object(cluster_recovery, '_collect_into', side_effect=collect_then_change), \
                    mock.patch.object(galera_host, 'run') as runner, self.assertRaises(ValueError):
                self.run_review(report, self.names[0], review)
            runner.assert_not_called()

    def test_cancel_can_stop_a_run_after_the_evidence_session_expires(self):
        report = self.prepare_stopped()
        self.enable_runs()
        entered, release = threading.Event(), threading.Event()
        outcomes, errors = [], []
        def runner(argv, record, secret, timeout_s, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError('Test did not release the fake host command.')
            self.assertTrue(kwargs['cancel'].is_set())
            return {'exit_code': None, 'output': '', 'truncated': False, 'outcome': 'unknown', 'reason': 'Cancelled'}
        with self.transport():
            review = self.review(report, self.names[0])
            def send():
                try:
                    outcomes.append(self.run_review(report, self.names[0], review))
                except BaseException as exc:
                    errors.append(exc)
            with mock.patch.object(galera_host, 'run', side_effect=runner):
                thread = threading.Thread(target=send)
                thread.start()
                try:
                    self.assertTrue(entered.wait(5))
                    cluster_recovery._registry(self.workspace).sessions[report['session']]['window'].expired = True
                    result = self.request_api('cancel', {'session': report['session'], 'node': self.names[0]})
                    self.assertTrue(result['cancelled'])
                finally:
                    release.set()
                    thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(outcomes[0]['status'], 'unknown')

    def test_bootstrap_peer_callable_uses_action_connection_on_plan_and_execution(self):
        seen = []
        peer_rows = [{'profile_id': self.names[1], 'outcome': 'read'}]
        def sampler(*args, **kwargs):
            self.assertIsNone(args[5])
            self.assertIs(args[7], seen[-1])
            self.assertTrue(kwargs['recovery'])
            args[6]()
            return {'peers': peer_rows}
        def plan(kind, module, conn, payload, target=None, group_checks=None):
            seen.append(conn)
            self.assertIs(module, cluster)
            self.assertEqual(group_checks()['bootstrap_peers'](), peer_rows)
            return {'action': 'bootstrap_pc', 'statements': ["SET GLOBAL wsrep_provider_options = 'pc.bootstrap=YES';"],
                    'expect': {'kind': 'galera', 'target': target}}
        def execute(conn, reviewed, **kwargs):
            seen.append(conn)
            self.assertEqual(kwargs['group_checks']()['bootstrap_peers'](), peer_rows)
            kwargs['before_send']()
            return {'status': 'applied'}
        with self.transport(), mock.patch.object(ui, '_action_plan', side_effect=plan), \
                mock.patch.object(cluster, 'execute_action', side_effect=execute), \
                mock.patch.object(galera_peers, 'read_peers', side_effect=sampler) as sampled:
            reviewed = ui.api_response('/api/live/cluster/plan',
                                       {'connection': self.connection, 'action': 'bootstrap_pc'}, self.workspace)
            result = ui.api_response('/api/live/cluster/action',
                                     {'connection': self.connection, 'plan': reviewed,
                                      'review_token': reviewed['review_token'], 'confirmed': True,
                                      'typed': 'ignored by replay executor'}, self.workspace)
            self.assertEqual(result['status'], 'applied')
            self.assertEqual(sampled.call_count, 2)
        self.assertEqual(len(seen), 2)
        self.assertIsNot(seen[0], seen[1])
        self.assertTrue(all(conn.closed for conn in seen))

    def test_bootstrap_peer_callable_rechecks_consent_before_sampling(self):
        def plan(kind, module, conn, payload, target=None, group_checks=None):
            checks = group_checks()
            self.store.delete_connection_group('G')
            self.store.save_connection_group('G', self.names)
            checks['bootstrap_peers']()
            raise AssertionError('Consent revocation must stop the action plan.')
        with self.transport(), mock.patch.object(ui, '_action_plan', side_effect=plan), \
                mock.patch.object(galera_peers, 'read_peers') as sampled:
            with self.assertRaises(ValueError):
                ui.api_response('/api/live/cluster/plan',
                                {'connection': self.connection, 'action': 'bootstrap_pc'}, self.workspace)
            sampled.assert_not_called()

    def test_nonbootstrap_action_has_no_peer_comparison(self):
        def plan(kind, module, conn, payload, target=None, group_checks=None):
            if group_checks is not None:
                self.assertNotIn('bootstrap_peers', group_checks())
            return {'action': 'desync_on', 'statements': ['SET GLOBAL wsrep_desync=ON;'],
                    'expect': {'kind': 'galera', 'target': target}}
        with self.transport(), mock.patch.object(ui, '_action_plan', side_effect=plan), \
                mock.patch.object(galera_peers, 'read_peers') as sampled:
            ui.api_response('/api/live/cluster/plan',
                            {'connection': self.connection, 'action': 'desync_on'}, self.workspace)
            sampled.assert_not_called()

    def test_effective_ssh_redirects_or_dynamic_trust_refuse_before_runner(self):
        report = self.prepare_stopped()
        self.enable_runs()
        original = self.local_ssh
        for extra in ('proxycommand external-command', 'knownhostscommand external-command',
                      'hostkeyalias different-host', 'remotecommand external-command'):
            def changed(argv, *args, **kwargs):
                result = original(argv, *args, **kwargs)
                if '-G' in argv:
                    result.stdout += (extra + '\n').encode('ascii')
                return result
            with self.subTest(extra=extra), \
                    mock.patch.object(connector, '_run_bounded', side_effect=changed), \
                    mock.patch.object(galera_host, 'run') as runner, self.assertRaises(ValueError):
                self.review(report, self.names[0])
            runner.assert_not_called()

    def test_effective_ssh_configuration_change_invalidates_review(self):
        report = self.prepare_stopped()
        self.enable_runs()
        original = self.local_ssh
        def changed(argv, *args, **kwargs):
            result = original(argv, *args, **kwargs)
            if '-G' in argv:
                result.stdout += b'hostkeyalgorithms ssh-ed25519\n'
            return result
        with self.transport():
            review = self.review(report, self.names[0])
            with mock.patch.object(connector, '_run_bounded', side_effect=changed), \
                    mock.patch.object(galera_host, 'run') as runner, self.assertRaises(ValueError):
                self.run_review(report, self.names[0], review)
            runner.assert_not_called()

    def test_final_runner_boundary_rechecks_ssh_after_authentication_setup(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            def runner(argv, record, secret, timeout_s, **kwargs):
                self.assertNotIn(review['token'], ui._review_tokens(self.workspace).entries)
                self.assertFalse(kwargs['cancel'].is_set())
                saved = self.ssh_records[self.names[0]]
                draft = {key: saved[key] for key in ssh_connections._FIELDS}
                ssh_connections.save(self.store, {'connection': dict(draft, id=saved['id'], name='Edited before spawn')})
                kwargs['cancel'].is_set()
                raise AssertionError('Changed SSH must be refused by the final spawn boundary.')
            with mock.patch.object(galera_host, 'run', side_effect=runner), self.assertRaisesRegex(ValueError, 'Nothing was run'):
                self.run_review(report, self.names[0], review)
        rows = [row for row in self.store.audit_records() if row['operation'] == 'galera_host_command']
        self.assertTrue(any(row['status'] == 'refused' for row in rows), rows)
        self.assertFalse(self.store.audit_records(status='pending'))

    def test_typed_pc_recovery_off_prevents_restart_all_advice(self):
        report = self.prepare_start_plan(restart_all=True)
        self.assertEqual(report['plan']['decision'], 'restart_all')
        facts = recovery_fixtures.installation()
        facts['config']['pc.recovery'] = False
        report = self.evidence(report, self.names[0], 'install', facts=facts)
        host = self.ssh_records[self.names[0]]['host']
        report = self.evidence(report, self.names[0], 'grastate_paste', text=self.files[host]['/data/grastate.dat'])
        report = self.evidence(report, self.names[0], 'gvwstate_paste', text=self.files[host]['/data/gvwstate.dat'])
        self.assertEqual(report['plan']['decision'], 'bootstrap', report['plan'])

    def test_sql_installation_change_clears_old_user_startup_attestations(self):
        self.link(self.names[0])
        with self.transport():
            report = self.collect()
        self.answers[self.active['host']]['variables']['datadir'] = '/srv/replacement'
        with self.transport():
            report = self.collect(report['session'])
        active = next(row for row in report['nodes'] if row['profile_id'] == self.names[0])
        self.assertEqual(active['install']['datadir'], '/srv/replacement')
        self.assertEqual(active['install']['kind'], 'unknown')
        self.assertIsNone(active['install']['unit'])
        self.assertIsNone(active['install']['os_user'])
        self.assertNotIn('bootstrap_matches', active['install']['config'])
        self.assertNotIn('defaults_file', active['install']['config'])

    def test_sql_engine_change_clears_old_service_account_and_startup_facts(self):
        self.link(self.names[0])
        prior = self.store.galera_node_effective(self.names[0])
        prior['install'].update(engine='mysql', product='galera', version='8.0.42')
        prior['install_provenance'].update(engine='sql', product='sql', version='sql')
        self.store.galera_node_save(self.names[0], prior)
        # The bound UUID and both paths match; only the engine identity changes.
        with self.transport():
            report = self.collect()
        active = next(row for row in report['nodes'] if row['profile_id'] == self.names[0])
        current = self.store.galera_node_effective(self.names[0])
        self.assertEqual(current['install']['engine'], 'mariadb')
        self.assertEqual(current['install']['product'], 'galera')
        self.assertEqual(active['install']['kind'], 'unknown')
        self.assertIsNone(active['install']['unit'])
        self.assertIsNone(active['install']['os_user'])
        self.assertNotIn('bootstrap_matches', active['install']['config'])
        self.assertNotIn('defaults_file', active['install']['config'])

    def test_sql_product_change_clears_old_service_account_and_startup_facts(self):
        self.link(self.names[0])
        prior = self.store.galera_node_effective(self.names[0])
        prior['install'].update(engine='mysql', product='galera', version='8.0.42')
        prior['install_provenance'].update(engine='sql', product='sql', version='sql')
        self.store.galera_node_save(self.names[0], prior)
        recorded = self.answers[self.active['host']]
        replacement = peers.recording('pxc-healthy-pxc-1')
        replacement['variables'].update({key: recorded['variables'][key] for key in
                                         ('datadir', 'wsrep_data_home_dir', 'wsrep_provider_options')})
        replacement['status']['wsrep_gcomm_uuid'] = recorded['status']['wsrep_gcomm_uuid']
        self.answers[self.active['host']] = replacement
        # This packet changes only the product of the saved MySQL install pair;
        # the existing communication UUID and install paths remain identical.
        with self.transport():
            report = self.collect()
        active = next(row for row in report['nodes'] if row['profile_id'] == self.names[0])
        current = self.store.galera_node_effective(self.names[0])
        self.assertEqual(current['install']['engine'], 'mysql')
        self.assertEqual(current['install']['product'], 'pxc')
        self.assertEqual(active['install']['kind'], 'unknown')
        self.assertIsNone(active['install']['unit'])
        self.assertIsNone(active['install']['os_user'])
        self.assertNotIn('bootstrap_matches', active['install']['config'])
        self.assertNotIn('defaults_file', active['install']['config'])

    def test_unsaved_members_survive_an_outage_without_recreating_resolved_members(self):
        self.answers[self.active['host']]['status']['wsrep_incoming_addresses'] += ',unlinked.example:3306'
        with self.transport():
            report = self.collect()
        missing_before = {row['node'] for row in report['nodes'] if row['profile_id'] is None}
        self.assertTrue(missing_before)
        self.assertTrue(any('unlinked.example' in row['name'] for row in report['nodes'] if row['profile_id'] is None))
        for name in self.names:
            self.clients.failures[name + '.example'] = connector.ConnectorError('Connection refused')
        with self.transport():
            report = self.collect(report['session'])
        missing_after = {row['node'] for row in report['nodes'] if row['profile_id'] is None}
        self.assertEqual(missing_after, missing_before)
        self.assertEqual(len(report['nodes']), len(self.names) + len(missing_before))

    def test_peer_database_secret_in_sql_path_never_leaves_as_a_path_or_argv(self):
        profile = self.store.get('profile', self.names[1])
        self.store.save('profile', profile, profile['id'], password=SECRET, remember=True)
        self.answers[profile['host']]['variables']['datadir'] = '/srv/' + SECRET + '/data'
        with self.transport():
            report = self.collect()
        row = next(row for row in report['nodes'] if row['profile_id'] == profile['id'])
        self.assertIsNone(row['install']['datadir'])
        self.assertNotIn(SECRET, json.dumps(report))
        self.assertFalse(any(row['runnable'] for row in self.command_rows(report, profile['id'])))
        record = self.store.galera_node_effective(profile['id'])
        self.assertNotIn(SECRET, json.dumps(record))
