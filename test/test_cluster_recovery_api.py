"""Recovery HTTP boundaries with real consent, policy, token and audit code.

Only the SQL and SSH transports are replayed. The isolated workspace owns its
profiles, host-key file and secrets; no database, SSH service or subprocess is
started by this module. Captured Galera packets are supplemented explicitly
with synthetic install paths and provider configuration for recovery tests.
"""
import base64
import contextlib
import copy
import datetime
import hashlib
import hmac
from email.message import Message
import json
import multiprocessing
import os
from pathlib import Path
import re
import shlex
import struct
import threading
import time
import types
import unittest
from unittest import mock

from myflames import cluster, cluster_recovery, connector, dbops, galera_host, galera_peers, galera_recovery
from myflames import read_cancel, remote_service, sftp, ssh_connections, topology_links, ui
from _perf_replay import batch
from _reviewed_replay import evidence_body, evidence_call, evidence_options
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
        # The stopped-node guard adds one literal read, and action planning
        # reads _DB_VARS_SQL inside a TargetEvidenceConnection frame.
        def recovery_response(conn, sql, answer):
            if sql.startswith('DELIMITER '):
                if galera_peers.STATUS_SQL in sql:
                    return peers.packet_response(sql, answer)
                body, marker = evidence_body(sql)
                if answer.get('status_denied'):
                    raise connector.PartialReadError(
                        'ERROR 1227 (42000) at line 2: Access denied: %s' % answer['status_denied'], '')
                values = dict(answer['variables'], **answer['status'])
                @evidence_options
                def packet():
                    return evidence_call(lambda: recovery_response(conn, body, answer), marker, values,
                                         preserve_login_errors=True)
                return packet(retain_partial_stdout=True)
            if sql == '/*myflames:cluster*/ SELECT 1':
                return '1\n'
            if sql == cluster.CLUSTER_TAG + topology_links._DB_VARS_SQL:
                names = re.findall(r"'([^']*)'", topology_links._DB_VARS_SQL)
                return batch([(name, answer['variables'][name]) for name in names if name in answer['variables']])
            return ClusterPeerClients.answer(conn, sql, answer)

        self.clients.response = recovery_response
        self.files, self.file_sessions, self.ssh_records = {}, [], {}
        self.secret = None
        self.original_ssh_options = sftp.ssh_options
        # Replay local ssh configuration/key lookup subprocesses too. Trust
        # parsing and fingerprint binding remain real, with no user SSH config.
        for patcher in (
                mock.patch.object(sftp, 'find_ssh', return_value='/synthetic/ssh'),
                mock.patch.object(sftp, 'known_hosts_config', return_value=([], [])),
                mock.patch.object(sftp, 'ssh_options', side_effect=self.ssh_options),
                mock.patch.object(sftp, 'session_overrides_ok', return_value=(True, None), create=True),
                mock.patch.object(connector, '_run_bounded', side_effect=self.local_ssh)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def local_ssh(self, argv, *args, **kwargs):
        if '-G' in argv:
            host = argv[argv.index('--') + 1] if '--' in argv else argv[-1]
            port = argv[argv.index('-p') + 1] if '-p' in argv else '22'
            user = argv[argv.index('-l') + 1] if '-l' in argv else 'operator'
            options = {}
            for index, option in enumerate(argv[:-1]):
                if option == '-o':
                    key, _, value = argv[index + 1].partition('=')
                    options.setdefault(key.lower(), value)
            values = {'hostname': host, 'port': port, 'user': user,
                      'stricthostkeychecking': 'true', 'updatehostkeys': 'false',
                      'permitlocalcommand': 'no', 'controlmaster': 'false', 'requesttty': 'no',
                      'forkafterauthentication': 'no', 'sessiontype': 'default', 'stdinnull': 'yes',
                      'userknownhostsfile': ' '.join(str(Path.home() / '.ssh' / name)
                                                    for name in ('known_hosts', 'known_hosts2')),
                      'globalknownhostsfile': '/etc/ssh/ssh_known_hosts /etc/ssh/ssh_known_hosts2'}
            for key in ('hostkeyalias', 'userknownhostsfile', 'globalknownhostsfile'):
                if key in options:
                    values[key] = (' '.join(shlex.split(options[key]))
                                   if key.endswith('knownhostsfile') else options[key])
            if 'hostkeyalias' in values:
                # OpenSSH prints the effective HostKeyAlias in lower case.
                values['hostkeyalias'] = values['hostkeyalias'].lower()
            config = ''.join('%s %s\n' % item for item in values.items())
            return types.SimpleNamespace(returncode=0, stdout=config.encode('utf-8'), stderr=b'')
        if '-F' in argv:
            host, path = argv[argv.index('-F') + 1], argv[argv.index('-f') + 1]
            raw = Path(path).read_text(encoding='ascii')
            matches = []
            for line in raw.splitlines():
                fields = line.split()
                index = 1 if fields and fields[0].startswith('@') else 0
                if len(fields) <= index:
                    continue
                names = fields[index].split(',')
                found = host in names
                if not found:
                    for name in names:
                        # OpenSSH hashed names: HMAC-SHA1 of the searched name.
                        if not name.startswith('|1|'):
                            continue
                        try:
                            _empty, _version, salt, digest = name.split('|')
                            candidate = hmac.new(base64.b64decode(salt), host.encode('ascii'),
                                                 hashlib.sha1).digest()
                            found = hmac.compare_digest(candidate, base64.b64decode(digest))
                        except (TypeError, ValueError):
                            found = False
                        if found:
                            break
                if found:
                    matches.append(line)
            return types.SimpleNamespace(returncode=0 if matches else 1,
                                         stdout=('\n'.join(matches) + '\n').encode('ascii'), stderr=b'')
        raise AssertionError('Unexpected local process: %r' % argv)

    def ssh_options(self, record, has_secret=False, binary=None, host_key_alias=None,
                    pin_known_hosts=False):
        """Replay the sibling transport lane's pinning interface, without SSH."""
        # The real transport options, so the trust check is tested against the
        # exact pins the runner uses (GlobalKnownHostsFile is the null device).
        return self.original_ssh_options(record, has_secret=has_secret, binary=binary,
                                         host_key_alias=host_key_alias, pin_known_hosts=pin_known_hosts)

    @contextlib.contextmanager
    def host_run(self, return_value=None, side_effect=None, spawned=True):
        """A transport fake signals its actual send boundary explicitly."""
        def invoke(*args, **kwargs):
            if spawned:
                kwargs['on_spawn']()
            if isinstance(side_effect, BaseException):
                raise side_effect
            if side_effect is not None:
                return side_effect(*args, **kwargs)
            return return_value
        with mock.patch.object(galera_host, 'run', side_effect=invoke) as runner:
            yield runner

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
        # A failed collection raises at once while other nodes' readers finish
        # on their worker threads and close their sessions just after; wait
        # for them (bounded), so a leaked session still fails here.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (
                self.clients.active == 0 and all(conn.closed for conn in self.clients.instances)
                and all(conn.closed for conn in self.file_sessions)):
            time.sleep(0.02)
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

    def link(self, name, password=False, trusted=True, user='dbadmin', sudo=False):
        draft = dict(name='SSH ' + name, host=name + '.ssh.example', port=22,
                     user=user, auth='password' if password else 'agent',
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
            'ssh_connection_id': public['id'], 'sftp_state_dir': '/data', 'sudo': sudo,
            'install': install,
            'install_provenance': {'kind': 'user', 'datadir': 'sql', 'state_dir': 'sql',
                                   'at': '2026-11-29T00:00:00Z', 'gcomm_uuid': gcomm}})
        self.files[draft['host']] = {
            '/data/grastate.dat': recovery_fixtures.grastate(seqno=-1),
            '/data/gvwstate.dat': recovery_fixtures.saved_view(local=gcomm, members=[gcomm], uuid=gcomm),
        }
        return public

    def prepare_stopped(self, password=False, missing_view=False, user='dbadmin', sudo=False):
        for name in self.names:
            self.link(name, password=password, user=user, sudo=sudo)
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

    def recover_position(self, report, node, source='pasted', seqno=777):
        output = recovery_fixtures.recovery_log(recovery_fixtures.HISTORY + ':' + str(seqno))
        if source == 'pasted':
            row = next(row for row in self.command_rows(report, node) if row['id'] == 'recover')
            return self.evidence(report, node, 'recovery_paste',
                                 text=output + 'myflames-attempt %s exit=0\n' % row['attempt_id'])
        self.enable_runs()
        with self.transport():
            review = self.review(report, node)
            with self.host_run(return_value=dict(
                    exit_code=0, outcome='ok', output=output, truncated=False, reason=None)) as runner:
                report = self.run_review(report, node, review)['report']
            runner.assert_called_once()
        return report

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
                self.host_run() as run:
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
        # The command line and MCP server are gone; the desktop backend and
        # ui.py are the only entry points left, and ui.py routes recovery
        # through the API. backend.py must not reach recovery directly.
        for name in ('cli.py', 'workspace_cli.py', 'mcp_server.py'):
            with self.subTest(path=name):
                self.assertFalse((ROOT / 'myflames' / name).exists())
        self.assertNotRegex((ROOT / 'myflames/backend.py').read_text(encoding='utf-8'),
                            r'cluster_recovery|galera_host|cluster/recovery')

    def test_review_run_mode_typed_name_and_untrusted_key_are_server_gates(self):
        report = self.prepare_stopped()
        with self.transport(), self.host_run() as run:
            with self.assertRaises(ValueError):
                self.review(report, self.names[0])
            self.enable_runs()
            review = self.review(report, self.names[0])
            self.assertEqual(review['typed'], self.names[0])
            self.assertIn('dbadmin@', review['ssh_target'])
            self.assertIn('SHA256:', review['host_key_fingerprint'])
            self.assertIn('dbadmin', review['runs_as'])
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
        with self.host_run() as run, self.assertRaises(ValueError):
            self.review(report, self.names[0])
        run.assert_not_called()
        rows = [row for row in self.store.audit_records() if row['operation'] == 'galera_host_command']
        self.assertTrue(rows)
        self.assertTrue(any(row['status'] == 'refused' for row in rows), rows)
        self.assertFalse(any(row['status'] == 'pending' for row in rows))

    def test_recovery_commands_require_the_linked_install_user_without_sudo(self):
        report = self.prepare_stopped()
        self.enable_runs()
        current = self.ssh_records[self.names[0]]
        draft = {key: current[key] for key in ssh_connections._FIELDS}
        for user in ('operator', '', 'root', 'dbadmin'):
            with self.subTest(user=user):
                ssh_connections.save(self.store, {'connection': dict(draft, id=current['id'], user=user)})
                # A login change bumps the node access revision: a report
                # collected before it refuses until collected again.
                with self.assertRaisesRegex(
                        ValueError, r'Node access or installation changed\. Collect again; nothing was run\.'):
                    self.command_rows(report, self.names[0])
                with self.transport():
                    report = self.collect(report['session'])
                report = self.evidence(report, self.names[0], 'stopped')
                with mock.patch.object(connector, 'MySQLConnection') as sql, \
                        mock.patch.object(sftp, 'SftpSession') as files, \
                        self.host_run() as runner:
                    row = next(row for row in self.command_rows(report, self.names[0]) if row['id'] == 'recover')
                    self.assertEqual(row['runnable'], user == 'dbadmin', row)
                    self.assertEqual(row['argv'][0], 'mariadbd')
                    self.assertNotIn('sudo', row['argv'])
                    if user != 'dbadmin':
                        self.assertIn('without sudo', row['runnable_reason'])
                        with self.assertRaisesRegex(ValueError, 'without sudo'):
                            self.review(report, self.names[0])
                    sql.assert_not_called()
                    files.assert_not_called()
                    runner.assert_not_called()

    def test_recovery_sudo_opt_in_is_applied_once_to_review_and_execution(self):
        report = self.prepare_stopped(user='operator', sudo=True)
        self.enable_runs()
        row = next(row for row in self.command_rows(report, self.names[0]) if row['id'] == 'recover')
        self.assertTrue(row['runnable'], row)
        self.assertEqual(row['argv'][:4], ['sudo', '-n', '--', 'mariadbd'])
        self.assertEqual(row['argv'].count('sudo'), 1)
        self.assertTrue(row['paste_envelope'].startswith(row['command'] + ';'))
        with self.transport():
            review = self.review(report, self.names[0])
            self.assertEqual(review['argv'], row['argv'])
            self.assertEqual(review['command'], row['command'])
            self.assertIn('operator@', review['ssh_target'])
            self.assertEqual(review['runs_as'], 'as root through sudo -n')
            with self.host_run(return_value=dict(
                    exit_code=0, outcome='ok', truncated=False, reason=None,
                    output=recovery_fixtures.recovery_log(recovery_fixtures.HISTORY + ':777'))) as runner:
                result = self.run_review(report, self.names[0], review)
            runner.assert_called_once()
            self.assertEqual(runner.call_args[0][0], row['argv'])
            recovered = next(node for node in result['report']['nodes'] if node['node'] == self.names[0])
            self.assertEqual(recovered['evidence']['seqno'], '777')

    def test_collect_blocks_ranking_until_each_sql_receive_queue_drains(self):
        for answer in self.answers.values():
            answer['status'].update(wsrep_cluster_status='non-Primary', wsrep_local_recv_queue='0')
        for name in self.names:
            with self.subTest(node=name), self.transport():
                self.answers[name + '.example']['status']['wsrep_local_recv_queue'] = '7'
                report = self.collect()
                report = self.evidence(report, name, 'inventory_complete')
                self.assertEqual(report['plan']['decision'], 'refuse')
                self.assertIn(name + ' is still applying 7 queued write sets', ' '.join(report['plan']['reasons']))
                self.answers[name + '.example']['status']['wsrep_local_recv_queue'] = '0'
                report = self.collect(report['session'])
                report = self.evidence(report, name, 'inventory_complete')
                self.assertEqual(report['plan']['decision'], 'bootstrap', report['plan'])

    def test_bootstrap_sql_advice_uses_the_selected_nodes_fresh_variable_presence(self):
        for answer in self.answers.values():
            answer['status'].update(wsrep_cluster_status='non-Primary', wsrep_local_recv_queue='0')
            answer['variables'].pop('wsrep_provider_pc_bootstrap', None)
        for name, value in zip(self.names[:2], ('OFF', 'ON')):
            self.answers[name + '.example']['variables']['wsrep_provider_pc_bootstrap'] = value
        report = None
        for selected in self.names + [self.names[0]]:
            if report is not None and selected == self.names[0]:
                # The capability is fresh SQL evidence, never retained in the installation.
                self.answers[selected + '.example']['variables'].pop('wsrep_provider_pc_bootstrap')
            for name in self.names:
                self.answers[name + '.example']['status']['wsrep_last_committed'] = (
                    '150' if name == selected else '100')
            with self.subTest(selected=selected), self.transport():
                report = self.collect(report['session'] if report else None)
                report = self.evidence(report, selected, 'inventory_complete')
                self.assertEqual(report['plan']['recommended'], selected)
                report = self.evidence(report, selected, 'ack')
                row = next(row for row in self.command_rows(report, selected) if row['id'] == 'bootstrap_sql')
                exposed = 'wsrep_provider_pc_bootstrap' in self.answers[selected + '.example']['variables']
                expected = ("SET GLOBAL wsrep_provider_pc_bootstrap = ON;" if exposed else
                            "SET GLOBAL wsrep_provider_options = 'pc.bootstrap=YES';")
                self.assertEqual(row['command'], expected)
                self.assertFalse(row['runnable'])
                self.assertTrue(row['sql'])
                self.assertNotIn('provider_bootstrap', json.dumps(self.store.galera_node_effective(selected)))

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
            with self.host_run(side_effect=run) as runner:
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
            with self.host_run() as run:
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
                    with self.host_run() as run, self.assertRaises(ValueError):
                        self.run_review(report, self.names[0], review)
                    run.assert_not_called()
                    if mutation == 'install':
                        # Restore the valid login/install pair so the next
                        # subcase reaches the node-revision gate independently.
                        report = self.evidence(report, self.names[0], 'install',
                                               facts=recovery_fixtures.installation())

    def test_missing_gvwstate_warns_but_changed_host_proof_refuses(self):
        report = self.prepare_stopped(missing_view=True)
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            self.assertIn('host identity not proved: grastate uuid only', json.dumps(review['warnings']).lower())
            host = self.ssh_records[self.names[0]]['host']
            other = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
            self.files[host]['/data/gvwstate.dat'] = recovery_fixtures.saved_view(local=other, members=[other], uuid=other)
            with self.host_run() as run, self.assertRaisesRegex(ValueError,
                    'either this is another host, or the node restarted without a saved view since that read'):
                self.run_review(report, self.names[0], review)
            run.assert_not_called()

    def test_recovery_rereads_grastate_and_refuses_changed_position(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            self.files[self.ssh_records[self.names[0]]['host']]['/data/grastate.dat'] = recovery_fixtures.grastate(seqno=42)
            with self.host_run() as run, self.assertRaises(ValueError):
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
            with self.host_run() as run, self.assertRaises(ValueError):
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
            with self.host_run(side_effect=run):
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
            with self.host_run(side_effect=ValueError(
                    'SSH failed: ' + SECRET + ' test-password')):
                with self.assertRaises(cluster_recovery.RunOutcomeUnknown) as caught:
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

    def test_plain_collect_keeps_run_and_pasted_positions_for_unchanged_stopped_nodes(self):
        report = self.prepare_stopped(missing_view=True)
        for index, name in enumerate(self.names[1:]):
            self.files[self.ssh_records[name]['host']]['/data/grastate.dat'] = recovery_fixtures.grastate(
                seqno=700 - index)
        with self.transport():
            report = self.collect(report['session'])
        for name in self.names:
            report = self.evidence(report, name, 'stopped')
            report = self.evidence(report, name, 'still_off')
        for source in ('recovered', 'pasted'):
            with self.subTest(source=source):
                report = self.recover_position(report, self.names[0], source=source)
                report = self.evidence(report, self.names[0], 'inventory_complete')
                self.assertEqual(report['plan']['recommended'], self.names[0], report['plan'])
                report = self.evidence(report, self.names[0], 'ack')
                self.assertTrue(report['acknowledged'])
                review = self.review(report, self.names[0])
                with self.transport():
                    report = self.collect(report['session'])
                node = next(row for row in report['nodes'] if row['node'] == self.names[0])
                self.assertEqual(node['evidence']['source'], source)
                self.assertEqual(node['evidence']['seqno'], '777')
                self.assertEqual(node['evidence']['state_uuid'], recovery_fixtures.HISTORY)
                self.assertIs(node['running'], False)
                self.assertEqual(node['running_source'], 'attested')
                self.assertFalse(report['inventory_complete'])
                self.assertFalse(report['acknowledged'])
                self.assertEqual(report['plan']['decision'], 'refuse')
                session = cluster_recovery._registry(self.workspace).sessions[report['session']]
                self.assertEqual(session['attempts'], {})
                self.assertEqual(session['reviews'], {})
                with self.host_run() as runner, self.assertRaises(ValueError):
                    self.run_review(report, self.names[0], review)
                runner.assert_not_called()
                # A fresh collect requires the existing override confirmation
                # and inventory consent even though the position is retained.
                for name in self.names:
                    report = self.evidence(report, name, 'still_off')
                report = self.evidence(report, self.names[0], 'inventory_complete')
                self.assertEqual(report['plan']['decision'], 'bootstrap', report['plan'])
                self.assertEqual(report['plan']['recommended'], self.names[0], report['plan'])

    def test_plain_collect_drops_recovered_positions_when_saved_state_changes_or_is_unreadable(self):
        report = self.prepare_stopped(missing_view=True)
        host = self.ssh_records[self.names[0]]['host']
        original = self.files[host]['/data/grastate.dat']
        variants = (
            ('uuid', recovery_fixtures.grastate(seqno=-1, uuid=recovery_fixtures.OTHER_HISTORY)),
            ('seqno', recovery_fixtures.grastate(seqno=100)),
            ('safe_flag', recovery_fixtures.grastate(seqno=-1, safe=1)),
            ('unreadable', sftp.SftpError('Permission denied', reason='permission')),
        )
        for change, value in variants:
            with self.subTest(change=change):
                self.files[host]['/data/grastate.dat'] = original
                with self.transport():
                    report = self.collect(report['session'])
                report = self.evidence(report, self.names[0], 'stopped')
                report = self.recover_position(report, self.names[0])
                self.files[host]['/data/grastate.dat'] = value
                with self.transport():
                    report = self.collect(report['session'])
                node = next(row for row in report['nodes'] if row['node'] == self.names[0])
                self.assertNotIn(node['evidence']['source'], ('pasted', 'recovered'))
                self.assertNotEqual(node['evidence']['seqno'], '777')
                if change == 'unreadable':
                    self.assertIsNone(node['evidence']['seqno'])
                    self.assertEqual(node['ssh'], 'failed')
                else:
                    self.assertEqual(node['evidence']['source'], 'grastate')

    def test_plain_collect_drops_recovered_position_after_node_access_revision_changes(self):
        report = self.recover_position(self.prepare_stopped(), self.names[0])
        record = self.store.galera_node_effective(self.names[0])
        self.store.galera_node_save(self.names[0], record)
        with self.transport():
            report = self.collect(report['session'])
        node = next(row for row in report['nodes'] if row['node'] == self.names[0])
        self.assertEqual(node['evidence']['source'], 'grastate')
        self.assertEqual(node['evidence']['seqno'], '-1')
        self.assertIsNone(node['running'])

    def test_plain_collect_drops_recovered_position_after_linked_ssh_host_changes(self):
        report = self.recover_position(self.prepare_stopped(missing_view=True), self.names[0])
        ssh = self.ssh_records[self.names[0]]
        new_host = 'replacement.ssh.example'
        draft = {key: ssh[key] for key in ssh_connections._FIELDS}
        ssh_connections.save(self.store, {'connection': dict(draft, id=ssh['id'], host=new_host)})
        # A host change marks the node link stale, so collect reads nothing from
        # the new host and drops the recovered position.
        self.files[new_host] = copy.deepcopy(self.files[ssh['host']])
        key_file = ssh_connections.known_hosts_file(self.store)
        line = next(line for line in Path(key_file).read_text(encoding='ascii').splitlines()
                    if line.startswith(ssh['host'] + ' '))
        with open(key_file, 'a', encoding='ascii') as output:
            output.write(line.replace(ssh['host'], new_host, 1) + '\n')
        with self.transport():
            report = self.collect(report['session'])
        self.assertFalse(any(session.record['host'] == new_host for session in self.file_sessions))
        node = next(row for row in report['nodes'] if row['node'] == self.names[0])
        self.assertEqual(node['ssh'], 'none')
        self.assertIsNone(node['evidence']['source'])
        self.assertIsNone(node['evidence']['seqno'])
        self.assertIsNone(node['running'])

    def test_plain_collect_drops_recovered_position_after_ssh_save_that_keeps_the_node_revision(self):
        # A non-target SSH edit (here the remote directory) changes the SSH
        # record's hash but neither the link nor the node revision, so only the
        # SSH-record guard in _apply_files can drop the recovered position.
        report = self.recover_position(self.prepare_stopped(), self.names[0])
        ssh = self.ssh_records[self.names[0]]
        before = self.store.galera_node_effective(self.names[0])
        draft = {key: ssh[key] for key in ssh_connections._FIELDS}
        ssh_connections.save(self.store, {'connection': dict(draft, id=ssh['id'], remote_dir='/srv/other')})
        after = self.store.galera_node_effective(self.names[0])
        self.assertIsNotNone(after)
        self.assertEqual(after['revision'], before['revision'])
        with self.transport():
            report = self.collect(report['session'])
        node = next(row for row in report['nodes'] if row['node'] == self.names[0])
        self.assertEqual(node['ssh'], 'linked')
        self.assertEqual(node['evidence']['source'], 'grastate')
        self.assertEqual(node['evidence']['seqno'], '-1')
        self.assertIsNone(node['running'])

    def test_stale_node_link_is_cleared_only_by_the_node_access_save(self):
        node = self.names[0]
        for name in self.names:
            self.link(name, user='operator', sudo=True)
        with self.transport():
            report = self.collect()
        ssh = self.ssh_records[node]
        draft = {key: ssh[key] for key in ssh_connections._FIELDS}
        ssh_connections.save(self.store, {'connection': dict(draft, id=ssh['id'], host='replacement.ssh.example')})
        for step in ('stale', 'after link save'):
            with self.transport():
                report = self.collect(report['session'])
            record = self.store.galera_node_get(node)
            self.assertEqual(record['bound'].get('stale_reason'), 'ssh_target_changed', step)
            self.assertEqual(record['ssh_connection_id'], ssh['id'], step)
            self.assertIsNone(self.store.galera_node_effective(node), step)
            access = self.store.remote_access_get(node)
            self.store.remote_access_save(node, {'ssh_connection_id': ssh['id'], 'unit': access['unit']},
                                          expect_revision=access['revision'])
        # Entered install facts stay in the session too: no node access save.
        with self.transport():
            self.evidence(report, node, 'install', facts={'kind': 'systemd', 'unit': 'mysql.service'})
        record = self.store.galera_node_get(node)
        self.assertEqual(record['bound'].get('stale_reason'), 'ssh_target_changed')
        self.assertIsNone(self.store.galera_node_effective(node))

    def test_node_limit_names_the_ssh_change_for_a_link_stale_by_the_ssh_edit(self):
        node = self.names[0]
        for name in self.names:
            self.link(name)
        ssh = self.ssh_records[node]
        draft = {key: ssh[key] for key in ssh_connections._FIELDS}
        ssh_connections.save(self.store, {'connection': dict(draft, id=ssh['id'], host='replacement.ssh.example')})
        with self.transport():
            report = self.collect()
        row = next(row for row in report['nodes'] if row['node'] == node)
        text = json.dumps(row)
        self.assertIn("host or port changed", text)
        self.assertNotIn('earlier topology or endpoint', text)

    def test_stale_mark_survives_ssh_edit_between_check_and_sql_save(self):
        node = self.names[0]
        for name in self.names:
            self.link(name, user='operator', sudo=True)
        ssh = self.ssh_records[node]
        draft = {key: ssh[key] for key in ssh_connections._FIELDS}
        # Node record is already stale for a topology change (no stale_reason, no revision guard).
        self.store.delete_connection_group('G')
        self.store.save_connection_group('G', self.names)
        original = cluster_recovery._save_record
        fired = []

        def edit_then_save(workspace, profile_id, value, guard):
            if profile_id == node and not fired:
                fired.append(True)
                ssh_connections.save(self.store, {'connection': dict(draft, id=ssh['id'], host='replacement.ssh.example')})
            return original(workspace, profile_id, value, guard)

        with self.transport(), mock.patch.object(cluster_recovery, '_save_record', side_effect=edit_then_save):
            self.collect()
        self.assertTrue(fired)
        stored = self.store.galera_node_get(node)
        self.assertEqual(stored['bound'].get('stale_reason'), 'ssh_target_changed')
        self.assertIs(stored['sudo'], False)
        self.assertIsNone(self.store.galera_node_effective(node))
        access = self.store.remote_access_get(node)
        self.store.remote_access_save(node, {'ssh_connection_id': ssh['id'], 'unit': access['unit']},
                                      expect_revision=access['revision'])
        self.assertEqual(self.store.galera_node_get(node)['bound'].get('stale_reason'), 'ssh_target_changed')
        self.assertIsNone(self.store.galera_node_effective(node))

    def test_stale_node_install_evidence_keeps_sql_facts_and_checks_sql_identity(self):
        control, node = self.names[1], self.names[0]
        for name in self.names:
            self.link(name, user='operator', sudo=True)
        with self.transport():
            report = self.collect()
        ssh = self.ssh_records[node]
        draft = {key: ssh[key] for key in ssh_connections._FIELDS}
        ssh_connections.save(self.store, {'connection': dict(draft, id=ssh['id'], host='replacement.ssh.example')})
        with self.transport():
            report = self.collect(report['session'])
        # Entered engine/product contradicting the session's SQL read is refused just like a valid node.
        for name in (control, node):
            with self.subTest(name=name), self.transport(), \
                    self.assertRaisesRegex(ValueError, 'installation identity differs from the last SQL read'):
                self.evidence(report, name, 'install', facts={'kind': 'unknown', 'engine': 'mysql', 'product': 'pxc'})
        # One entered fact merges with the session's SQL facts instead of clearing them.
        for name in (control, node):
            with self.transport():
                report = self.evidence(report, name, 'install', facts={'kind': 'systemd', 'unit': 'entered.service'})
        rows = {row['node']: row['install'] for row in report['nodes']}
        self.assertEqual(rows[node]['unit'], 'entered.service')
        self.assertEqual(rows[node]['datadir'], rows[control]['datadir'])
        self.assertIsNotNone(rows[node]['datadir'])
        self.assertEqual(rows[node]['state_dir'], rows[control]['state_dir'])
        self.assertIsNotNone(rows[node]['state_dir'])
        self.assertEqual(rows[node]['config'].get('pc.recovery'), rows[control]['config'].get('pc.recovery'))
        self.assertIsNotNone(rows[node]['config'].get('pc.recovery'))
        stored = self.store.galera_node_get(node)
        self.assertEqual(stored['bound'].get('stale_reason'), 'ssh_target_changed')
        self.assertIsNone(self.store.galera_node_effective(node))

    def test_plain_collect_drops_recovered_position_when_sql_answers(self):
        report = self.recover_position(self.prepare_stopped(), self.names[0])
        self.clients.failures.pop(self.active['host'])
        with self.transport():
            report = self.collect(report['session'])
        node = next(row for row in report['nodes'] if row['node'] == self.names[0])
        self.assertEqual(node['evidence']['source'], 'sql')
        self.assertEqual(node['evidence']['seqno'],
                         self.answers[self.active['host']]['status']['wsrep_last_committed'])
        self.assertIs(node['running'], True)
        self.assertEqual(node['running_source'], 'sql')

    def test_rejected_sql_rows_keep_their_own_reason_and_drop_old_recovered_authority(self):
        report = self.prepare_stopped()
        name, host = self.names[0], self.active['host']
        original = copy.deepcopy(self.answers[host])
        reader = galera_peers.read_peers
        observed = {}

        def read(*args, **kwargs):
            result = reader(*args, **kwargs)
            observed.update((row['profile_id'], row) for row in result['peers'])
            return result

        for outcome in ('unproved', 'mismatch', 'not_galera', 'invalid_identity'):
            with self.subTest(outcome=outcome):
                self.answers[host] = copy.deepcopy(original)
                self.clients.failures[host] = connector.ConnectorError('Connection refused')
                with self.transport():
                    report = self.collect(report['session'])
                report = self.evidence(report, name, 'stopped')
                report = self.recover_position(report, name)
                self.clients.failures.pop(host)
                answer = self.answers[host]
                if outcome == 'unproved':
                    answer['variables']['wsrep_on'] = 'OFF'
                    answer['status'].pop('wsrep_gcomm_uuid')
                elif outcome == 'mismatch':
                    answer['status']['wsrep_gcomm_uuid'] = 'unrelated-server'
                elif outcome == 'invalid_identity':
                    answer['variables']['hostname'] = 'unsafe host</script>'
                else:
                    answer['variables'].update(wsrep_on='OFF', wsrep_provider='none')
                    answer['status'].update(wsrep_connected='OFF', wsrep_cluster_size='0')
                with self.transport(), mock.patch.object(galera_peers, 'read_peers', side_effect=read):
                    report = self.collect(report['session'])
                self.assertEqual(observed[name]['outcome'], outcome)
                node = next(row for row in report['nodes'] if row['node'] == name)
                self.assertEqual(node['sql_reason'], observed[name]['message'])
                self.assertNotIn('until it answers', node['sql_reason'])
                self.assertNotIn(node['evidence']['source'], ('pasted', 'recovered'))
                self.assertNotEqual(node['evidence']['seqno'], '777')
                if outcome == 'invalid_identity':
                    self.assertIs(node['running'], True)
                    with self.assertRaises(ValueError):
                        self.evidence(report, name, 'stopped')
                else:
                    self.assertIsNone(node['running'])
                self.assertFalse(any(row['id'] == 'recover' and row['runnable']
                                     for row in self.command_rows(report, name)))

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
                with self.host_run(return_value=result):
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
        skipped = next(row for row in result['nodes'] if 'limit of 15' in json.dumps(row))['node']
        result = self.evidence(result, skipped, 'install', facts=dict(
            recovery_fixtures.installation(), engine='mariadb', product='galera'))
        result = self.evidence(result, skipped, 'stopped')
        result = self.evidence(result, skipped, 'grastate_paste', text=recovery_fixtures.grastate(seqno=-1))
        result = self.recover_position(result, skipped)
        sql_before, ssh_before = len(self.clients.instances), len(self.file_sessions)
        with self.transport():
            result = self.collect(result['session'])
        self.assertEqual(len(self.clients.instances) - sql_before, 16)
        self.assertEqual(len(self.file_sessions) - ssh_before, 15)
        node = next(row for row in result['nodes'] if row['node'] == skipped)
        self.assertNotIn(node['evidence']['source'], ('pasted', 'recovered'))
        self.assertIsNone(node['evidence']['seqno'])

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
                    '^This saved connection is outside the current topology[.]$'):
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

        def prepare_then_revoke(record, explicit, argv):
            result = prepare(record, explicit, argv)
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
                    self.host_run() as login:
                with self.assertRaisesRegex(ValueError,
                        '^This saved connection is outside the current topology[.]$'):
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
        with self.transport(), self.host_run() as run:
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

    def test_install_evidence_merges_only_supplied_facts_and_provenance(self):
        self.link(self.names[0])
        with self.transport():
            report = self.collect()
        original = self.store.galera_node_effective(self.names[0])
        expected = copy.deepcopy(original['install'])
        sources = copy.deepcopy(original['install_provenance'])
        edits = [
            {'config': {'wsrep_new_cluster': False,
                        'wsrep_cluster_address': 'gcomm://db-1:4567,[2001:db8::1]:4568'}},
            {'config': {'defaults_file': '/etc/another.cnf'}},
            {'os_user': 'otheruser'},
        ]
        edit_time = '2026-11-29T04:00:00+00:00'
        for facts in edits:
            with self.subTest(facts=facts):
                unchanged_input = copy.deepcopy(facts)
                with mock.patch.object(cluster_recovery, '_now', return_value=edit_time):
                    report = self.evidence(report, self.names[0], 'install', facts=facts)
                for key, value in facts.items():
                    if key == 'config':
                        expected['config'].update(value)
                        sources.update({'config.' + field: 'user' for field in value})
                    else:
                        expected[key] = value
                        sources[key] = 'user'
                sources['at'] = edit_time
                saved = self.store.galera_node_effective(self.names[0])
                self.assertEqual(saved['install'], expected)
                self.assertEqual(saved['install_provenance'], sources)
                self.assertEqual(facts, unchanged_input)
                node = next(row for row in report['nodes'] if row['profile_id'] == self.names[0])
                # The 1.0 public shape carries identity in limits and omits
                # its provenance fields, while the saved record keeps them.
                public_install = {key: value for key, value in expected.items()
                                  if key not in ('engine', 'product', 'version')}
                public_install['provenance'] = {key: value for key, value in sources.items()
                                               if key not in ('engine', 'product', 'version', 'sql_at')}
                self.assertEqual(node['install'], public_install)
                self.assertIsNone(node['evidence']['seqno'])
        self.assertEqual(saved['install_provenance']['sql_at'], original['install_provenance']['sql_at'])

    def test_install_evidence_explicit_null_clears_only_the_named_facts(self):
        self.link(self.names[0])
        with self.transport():
            report = self.collect()
        before = self.store.galera_node_effective(self.names[0])
        report = self.evidence(report, self.names[0], 'install', facts={'config': {'defaults_file': None}})
        saved = self.store.galera_node_effective(self.names[0])
        expected = copy.deepcopy(before['install'])
        expected['config']['defaults_file'] = None
        self.assertEqual(saved['install'], expected)
        self.assertEqual(saved['install_provenance']['config.defaults_file'], 'user')
        for key, source in before['install_provenance'].items():
            if key not in ('at', 'config.defaults_file'):
                self.assertEqual(saved['install_provenance'][key], source)
        self.evidence(report, self.names[0], 'install', facts={'config': None})
        saved = self.store.galera_node_effective(self.names[0])
        expected['config'] = None
        self.assertEqual(saved['install'], expected)
        self.assertFalse(any(key.startswith('config.') for key in saved['install_provenance']))
        self.assertEqual(saved['install_provenance']['config'], 'user')

    def test_invalid_install_config_delta_preserves_saved_and_session_evidence(self):
        report = self.prepare_stopped()
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        before = self.store.galera_node_effective(self.names[0])
        node_before = copy.deepcopy(session['nodes'][self.names[0]])
        invalid = ({'wsrep_new_cluster': 'false'}, {'wsrep_new_cluster': 0},
                   {'wsrep_cluster_address': 'gcomm://'}, {'wsrep_cluster_address': 'gcomm://[::]'},
                   {'wsrep_cluster_address': 'gcomm://db-1?pc.bootstrap=true'},
                   {'wsrep_cluster_address': 'gcomm://db-1:65536'}, {1: 'unknown setting'})
        for config in invalid:
            with self.subTest(config=config), self.assertRaises(ValueError):
                self.evidence(report, self.names[0], 'install', facts={'config': config})
            self.assertEqual(self.store.galera_node_effective(self.names[0]), before)
            self.assertEqual(session['nodes'][self.names[0]], node_before)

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
                self.assertFalse(row['runnable'], row)
                self.assertIn('without sudo', row['runnable_reason'])
                self.assertEqual(row['argv'][0], program)
                node = next(row for row in report['nodes'] if row['profile_id'] == name)
                self.assertIsNone(node['evidence']['gcomm_uuid'])
        self.assertTrue(any(row['id'] == 'need-engine' for row in self.command_rows(report, self.names[2])))
        report = self.evidence(report, self.names[2], 'install',
                               facts=dict(recovery_fixtures.installation(engine='mysql'),
                                          engine='mysql', product='galera'))
        rows = self.command_rows(report, self.names[2])
        self.assertFalse(any(row['runnable'] for row in rows))
        self.assertIn('Recovery commands are not supported for Galera Cluster for MySQL', json.dumps(rows))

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

    def prepare_start_plan(self, restart_all=False, user='dbadmin', sudo=False):
        report = self.prepare_stopped(missing_view=True, user=user, sudo=sudo)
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
                    with self.host_run(side_effect=run) as runner:
                        result = self.run_review(report, self.names[0], review)
                    runner.assert_called_once()
                    self.assertEqual(result['status'], 'ok')

    def test_bootstrap_refuses_when_recollection_finds_a_more_advanced_node(self):
        report = self.prepare_start_plan()
        with self.transport():
            review = self.review(report, self.names[0], 'bootstrap')
            host = self.ssh_records[self.names[1]]['host']
            self.files[host]['/data/grastate.dat'] = recovery_fixtures.grastate(seqno=200, safe=1)
            with self.host_run() as runner:
                with self.assertRaisesRegex(ValueError, 'Nothing was run'):
                    self.run_review(report, self.names[0], review)
                runner.assert_not_called()

    def test_ssh_edit_during_audit_insert_cannot_reach_runner(self):
        report = self.prepare_stopped()
        self.enable_runs()
        store_type = type(self.store)
        original = store_type.audit_insert
        def insert_then_edit(store, row):
            result = original(store, row)
            saved = self.ssh_records[self.names[0]]
            draft = {key: saved[key] for key in ssh_connections._FIELDS}
            ssh_connections.save(self.store, {'connection': dict(draft, id=saved['id'], name='Edited during audit')})
            return result
        with self.transport():
            review = self.review(report, self.names[0])
            with mock.patch.object(store_type, 'audit_insert', insert_then_edit), \
                    self.host_run() as runner:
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
            with self.host_run(side_effect=runner) as run:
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
            with self.host_run(return_value=outcome) as runner:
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
                    self.host_run() as runner, self.assertRaises(ValueError):
                self.run_review(report, self.names[0], review)
            runner.assert_not_called()

    def test_cancel_can_stop_a_run_after_the_evidence_session_expires(self):
        report = self.prepare_stopped()
        self.enable_runs()
        entered, release = threading.Event(), threading.Event()
        outcomes, errors = [], []
        def runner(argv, record, secret, timeout_s, **kwargs):
            # Match galera_host's two pre-spawn checks before the test marks
            # this command in flight and expires the evidence session.
            self.assertFalse(kwargs['cancel'].is_set())
            self.assertFalse(kwargs['cancel'].is_set())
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
            with self.host_run(side_effect=runner):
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
            identity = {'wsrep_node_uuid': self.answers[self.active['host']]['status']['wsrep_gcomm_uuid']}
            return {'action': 'bootstrap_pc', 'statements': ["SET GLOBAL wsrep_provider_options = 'pc.bootstrap=YES';"],
                    'expect': {'kind': 'galera', 'target': dict(target, server_identity=identity)}}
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
            identity = {'wsrep_node_uuid': self.answers[self.active['host']]['status']['wsrep_gcomm_uuid']}
            return {'action': 'desync_on', 'statements': ['SET GLOBAL wsrep_desync=ON;'],
                    'expect': {'kind': 'galera', 'target': dict(target, server_identity=identity)}}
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
                    self.host_run() as runner, self.assertRaises(ValueError):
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
                    self.host_run() as runner, self.assertRaises(ValueError):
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
            with self.host_run(side_effect=runner, spawned=False), self.assertRaisesRegex(ValueError, 'Nothing was run'):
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

    def test_unsaved_members_require_current_live_advertisement_after_outage(self):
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
        self.assertEqual(missing_after, set())
        self.assertEqual(len(report['nodes']), len(self.names))
        self.assertFalse(report['inventory_complete'])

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

    def test_reused_session_applies_requested_read_only_policy_and_audits_refusal(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            report = self.request_api('collect', {'connection': dict(self.connection, read_only=True),
                                                  'session': report['session']})
        for name in self.names:
            report = self.evidence(report, name, 'stopped')
        with self.host_run() as runner:
            with self.assertRaisesRegex(ValueError, 'Read-only'):
                self.review(report, self.names[0])
        runner.assert_not_called()
        rows = self.store.audit_records()
        self.assertTrue(any(row['status'] == 'refused' and row['outcome'] == 'read_only' for row in rows))

    def test_final_trust_inspection_cannot_outlive_authority(self):
        report = self.prepare_stopped()
        self.enable_runs()
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        original = cluster_recovery._transport_trust
        for change in ('mode', 'revision', 'ssh', 'expiry', 'host_key'):
            with self.subTest(change=change), self.transport():
                self.enable_runs()
                session['window'].expired = False
                session['nodes'][self.names[0]]['revision'] = self.store.galera_node_effective(self.names[0])['revision']
                review = self.review(report, self.names[0])
                changed = []
                def inspect_then_change(record, explicit, argv):
                    result = original(record, explicit, argv)
                    if self.store.audit_records(status='pending') and not changed:
                        changed.append(change)
                        if change == 'mode':
                            self.store.set_ui_preferences({'galera_host_commands': 'show'})
                        elif change == 'revision':
                            self.store.galera_node_save(self.names[0], self.store.galera_node_effective(self.names[0]))
                        elif change == 'ssh':
                            saved = self.ssh_records[self.names[0]]
                            draft = {key: saved[key] for key in ssh_connections._FIELDS}
                            ssh_connections.save(self.store, {'connection': dict(draft, id=saved['id'], name='Changed trust')})
                        elif change == 'expiry':
                            session['window'].expired = True
                        else:
                            with open(ssh_connections.known_hosts_file(self.store), 'a') as output:
                                output.write('# changed after inspection\n')
                    return result
                with mock.patch.object(cluster_recovery, '_transport_trust', side_effect=inspect_then_change), \
                        self.host_run() as runner:
                    with self.assertRaises(ValueError):
                        self.run_review(report, self.names[0], review)
                    runner.assert_not_called()
                self.assertEqual(changed, [change])
                self.assertFalse(self.store.audit_records(status='pending'))

    def test_sftp_consent_hook_is_passed_and_refuses_after_option_preparation(self):
        self.link(self.names[0])
        self.clients.failures[self.active['host']] = connector.ConnectorError('Connection refused')
        logins = []
        def prepare_then_login(**kwargs):
            self.store.assign_profile_group([self.active['id']], 'Other')
            hook = kwargs.get('before_login')
            if hook is not None:
                hook()
            logins.append(True)
            return FileTransport(self, {'host': kwargs['spec']['ssh_host']})
        with self.transport(), mock.patch.object(sftp, 'SftpSession', side_effect=prepare_then_login):
            with self.assertRaises(ValueError):
                self.collect()
        self.assertEqual(logins, [])

    def test_failed_recovery_replaces_prior_position_and_invalidates_reviews(self):
        report = self.prepare_stopped()
        self.enable_runs()
        for result in ({'exit_code': 1, 'outcome': 'error', 'output': 'failed'},
                       {'exit_code': 0, 'outcome': 'ok', 'output': 'no position'},
                       {'exit_code': None, 'outcome': 'unknown', 'output': 'lost'}):
            with self.subTest(result=result), self.transport():
                report = self.evidence(report, self.names[0], 'stopped')
                review = self.review(report, self.names[0])
                success = dict(exit_code=0, outcome='ok', truncated=False, reason=None,
                               output=recovery_fixtures.recovery_log(recovery_fixtures.HISTORY + ':777'))
                with self.host_run(return_value=success):
                    report = self.run_review(report, self.names[0], review)['report']
                unrelated = self.review(report, self.names[1])
                review = self.review(report, self.names[0])
                with self.host_run(return_value=dict(result, truncated=False, reason=None)):
                    report = self.run_review(report, self.names[0], review)['report']
                node = next(row for row in report['nodes'] if row['node'] == self.names[0])
                self.assertIsNone(node['evidence']['seqno'])
                self.assertIsNone(node['evidence']['state_uuid'])
                session = cluster_recovery._registry(self.workspace).sessions[report['session']]
                self.assertNotIn(unrelated['token'], session['reviews'])
                report = self.collect(report['session'])
                node = next(row for row in report['nodes'] if row['node'] == self.names[0])
                self.assertNotIn(node['evidence']['source'], ('pasted', 'recovered'))
                self.assertNotEqual(node['evidence']['seqno'], '777')

    def test_recover_checks_stopped_node_sql_once_and_refuses_if_it_answers(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            self.clients.failures.pop(self.active['host'])
            before = len(self.clients.calls)
            with self.host_run() as runner:
                with self.assertRaisesRegex(ValueError, self.names[0] + ' is running now[.] Nothing was run[.]'):
                    self.run_review(report, self.names[0], review)
            runner.assert_not_called()
            self.assertEqual(len(self.clients.calls) - before, 1)
        node = cluster_recovery._registry(self.workspace).sessions[report['session']]['nodes'][self.names[0]]
        self.assertIsNot(node['running'], False)
        self.assertNotEqual(node['running_source'], 'attested')

    def test_restart_all_keeps_remaining_starts_and_reviews_after_each_success(self):
        report = self.prepare_start_plan(restart_all=True)
        with self.transport():
            reviews = {name: self.review(report, name, 'start') for name in self.names}
            for review in reviews.values():
                self.assertEqual(review['argv'], ['systemctl', 'start', '--no-block', 'mariadb.service'])
                self.assertEqual(review['command'], 'systemctl start --no-block mariadb.service')
            for index, name in enumerate(self.names):
                with self.host_run(return_value=dict(
                        exit_code=0, outcome='ok', output='', truncated=False, reason=None)) as runner:
                    report = self.run_review(report, name, reviews[name])['report']
                runner.assert_called_once()
                current = next(row for row in report['nodes'] if row['node'] == name)
                self.assertIsNone(current['running'])
                for remaining in self.names[index + 1:]:
                    rows = self.command_rows(report, remaining)
                    self.assertTrue(any(row['id'] == 'start' and row['runnable'] for row in rows))
                    pending = next(row for row in report['nodes'] if row['node'] == remaining)
                    self.assertIs(pending['running'], False)
                    session = cluster_recovery._registry(self.workspace).sessions[report['session']]
                    self.assertIn(reviews[remaining]['token'], session['reviews'])

    def test_restart_all_with_sudo_binds_no_block_argv_command_and_sudoers_guidance(self):
        report = self.prepare_start_plan(restart_all=True, user='operator', sudo=True)
        expected_argv = ['sudo', '-n', '--', 'systemctl', 'start', '--no-block', 'mariadb.service']
        expected_cmd = 'sudo -n -- systemctl start --no-block mariadb.service'
        rows = self.command_rows(report, self.names[0])
        start = next(row for row in rows if row['id'] == 'start')
        self.assertEqual(start['argv'], expected_argv)
        self.assertEqual(start['command'], expected_cmd)
        self.assertIn('systemctl start --no-block mariadb.service', start['purpose'])
        with self.transport():
            review = self.review(report, self.names[0], 'start')
            self.assertEqual(review['argv'], expected_argv)
            self.assertEqual(review['command'], expected_cmd)
            self.assertEqual(review['runs_as'], 'as root through sudo -n')
            self.assertTrue(any(
                '/usr/bin/systemctl start --no-block mariadb.service' in warning
                for warning in review['warnings']
            ), review['warnings'])
            with self.host_run(return_value=dict(
                    exit_code=0, outcome='ok', output='', truncated=False, reason=None)) as runner:
                result = self.run_review(report, self.names[0], review)
            runner.assert_called_once()
            self.assertEqual(runner.call_args[0][0], expected_argv)
            self.assertEqual(result['outcome'], 'ok')
        audits = [row for row in self.store.audit_records() if row.get('operation') == cluster_recovery.OPERATION]
        self.assertEqual(audits[0]['statements'], [expected_cmd])

    def test_post_send_parsing_error_reports_unknown_with_audit(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            output = 'x' * ((1 << 20) + 1)
            with self.host_run(return_value=dict(
                    exit_code=0, outcome='ok', output=output, truncated=False, reason=None)) as runner:
                status, result = self.post('run', dict(session=report['session'], node=self.names[0],
                    row_id='recover', token=review['token'], typed=self.names[0]))
            runner.assert_called_once()
        self.assertEqual(status, 500, result)
        self.assertEqual(result['outcome'], 'unknown')
        self.assertIn('It may have run.', result['error'])
        rows = self.store.audit_records()
        self.assertEqual(rows[0]['status'], 'unknown')
        self.assertIn('It may have run.', rows[0]['message'])

    def test_output_error_after_public_report_build_still_audits_unknown(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            with self.host_run(return_value=dict(
                    exit_code=0, outcome='ok', output='', truncated=False, reason=None)), \
                    mock.patch.object(cluster_recovery, '_public', side_effect=ValueError('cannot construct report')):
                status, result = self.post('run', dict(session=report['session'], node=self.names[0],
                    row_id='recover', token=review['token'], typed=self.names[0]))
        self.assertEqual(status, 500, result)
        self.assertIn('It may have run.', result['error'])
        self.assertEqual(self.store.audit_records()[0]['status'], 'unknown')

    def test_password_matching_peer_outcome_does_not_change_collection_logic(self):
        target = self.profiles[1]
        self.store.save('profile', target, target['id'], password='read', remember=True)
        with self.transport():
            report = self.collect()
        row = next(row for row in report['nodes'] if row['profile_id'] == target['id'])
        self.assertEqual(row['sql'], 'read')
        self.assertIs(row['running'], True)
        self.assertEqual(row['evidence']['source'], 'sql')

    def test_password_matching_runner_outcome_does_not_change_run_result(self):
        report = self.prepare_stopped()
        self.enable_runs()
        for word in ('ok', 'error', 'unknown'):
            with self.subTest(word=word), self.transport():
                self.store.save('profile', self.profiles[0], self.active['id'], password=word, remember=True)
                report = self.evidence(report, self.names[0], 'stopped')
                review = self.review(report, self.names[0])
                with self.host_run(return_value=dict(exit_code=1, outcome=word,
                        output='private diagnostic: ' + word, truncated=False, reason='result: ' + word)):
                    result = self.run_review(report, self.names[0], review)
                self.assertEqual(result['outcome'], word)
                self.assertEqual(result['result']['outcome'], word)
                self.assertIn('[redacted]', result['result']['output'])

    def test_component_inventory_is_bounded_and_drops_extras_with_named_note(self):
        self.answers[self.active['host']]['status']['wsrep_incoming_addresses'] += ',' + ','.join(
            'unsaved-%03d.example:3306' % index for index in range(100))
        with self.transport(), mock.patch.object(self.store, 'galera_node_effective', wraps=self.store.galera_node_effective) as lookup:
            report = self.collect()
        missing = [row for row in report['nodes'] if row['profile_id'] is None]
        self.assertEqual(len(missing), 16)
        self.assertLessEqual(len(report['nodes']), 32)
        self.assertIn('16', json.dumps(report))
        self.assertTrue(any('component member limit' in text.lower()
                            for row in report['nodes'] for text in row['limits']))
        self.assertLess(lookup.call_count, 80)

    def test_component_inventory_does_not_carry_removed_advertisements(self):
        self.answers[self.active['host']]['status']['wsrep_incoming_addresses'] += ',old-unsaved.example:3306'
        with self.transport():
            report = self.collect()
            self.assertIn('old-unsaved.example', json.dumps(report))
            for answer in self.answers.values():
                answer['status']['wsrep_incoming_addresses'] = answer['status']['wsrep_incoming_addresses'].replace(',old-unsaved.example:3306', '')
            report = self.collect(report['session'])
        self.assertNotIn('old-unsaved.example', json.dumps(report))

    def test_node_audit_claim_is_exclusive_across_processes(self):
        if 'fork' not in multiprocessing.get_all_start_methods():
            self.skipTest('This process-isolation regression requires fork.')
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
        context = multiprocessing.get_context('fork')
        ready = context.Barrier(2)
        release = context.Event()
        store_type = type(self.store)
        original_insert = store_type.audit_insert

        def send_in_process(channel):
            # Both backends have checked the old pending rows before either
            # inserts. The claim must therefore live inside the store's write
            # transaction, not in a process-local lock or an earlier read.
            def simultaneous_insert(store, row):
                if row['operation'] == cluster_recovery.OPERATION and row['status'] == 'pending':
                    ready.wait(10)
                return original_insert(store, row)

            def run(argv, record, secret, timeout_s, **kwargs):
                channel.send(('spawn', None))
                if not release.wait(10):
                    raise AssertionError('Test did not release the host runner.')
                return dict(exit_code=0, output='', truncated=False, outcome='ok', reason=None)

            try:
                with self.transport(), mock.patch.object(store_type, 'audit_insert', simultaneous_insert), \
                        self.host_run(side_effect=run):
                    result = self.run_review(report, self.names[0], review)
                channel.send(('result', result['status']))
            except ValueError as exc:
                channel.send(('refused', str(exc)))
            except BaseException as exc:
                channel.send(('exception', '%s: %s' % (type(exc).__name__, exc)))
            finally:
                channel.close()

        workers, channels = [], []
        try:
            for _ in range(2):
                receiver, sender = context.Pipe(duplex=False)
                worker = context.Process(target=send_in_process, args=(sender,))
                worker.start()
                sender.close()
                workers.append(worker)
                channels.append(receiver)
            outcomes = []
            for channel in channels:
                self.assertTrue(channel.poll(10), 'A recovery backend did not reach the claim or runner.')
                outcomes.append(channel.recv())
            self.assertEqual([kind for kind, _ in outcomes].count('spawn'), 1, outcomes)
            self.assertEqual([kind for kind, _ in outcomes].count('refused'), 1, outcomes)
            self.assertIn('pending host-command audit', next(text for kind, text in outcomes if kind == 'refused'))
        finally:
            release.set()
            for worker in workers:
                worker.join(10)
                if worker.is_alive():
                    worker.terminate()
                    worker.join(5)
            for channel in channels:
                channel.close()
        self.assertTrue(all(worker.exitcode == 0 for worker in workers))
        self.assertFalse(self.store.audit_records(status='pending'))

    def _restart_after_first_start(self, answering=False, outcome='ok', raise_after_start=False):
        report = self.prepare_start_plan(restart_all=True)
        with self.transport():
            first = self.review(report, self.names[0], 'start')
            second = self.review(report, self.names[1], 'start')
            with self.host_run(return_value=dict(
                    exit_code=0 if outcome == 'ok' else 1, outcome=outcome, output='', truncated=False, reason=None),
                    side_effect=ValueError('result processing failed') if raise_after_start else None):
                if raise_after_start:
                    with self.assertRaises(cluster_recovery.RunOutcomeUnknown):
                        self.run_review(report, self.names[0], first)
                else:
                    report = self.run_review(report, self.names[0], first)['report']
        if answering:
            self.clients.failures.pop(self.active['host'])
            answer = self.answers[self.active['host']]
            answer['status']['wsrep_local_state_uuid'] = recovery_fixtures.HISTORY
            answer['status']['wsrep_last_committed'] = '200'
            # The first normal start waits for the other saved-view members.
            # Advertising a healthy three-node Primary while they are stopped
            # would be contradictory evidence, not normal restart progress.
            status = answer['status']
            address = status['wsrep_incoming_addresses'].split(',')[int(status['wsrep_local_index'])]
            status.update(wsrep_incoming_addresses=address, wsrep_local_index='0',
                          wsrep_cluster_size='1', wsrep_cluster_status='non-Primary')
        return report, second

    def test_restart_continuation_refuses_changed_remaining_node_revision(self):
        report, review = self._restart_after_first_start()
        record = self.store.galera_node_effective(self.names[2])
        record['sudo'] = not record['sudo']
        self.store.galera_node_save(self.names[2], record)
        with self.transport(), self.host_run() as runner:
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.run_review(report, self.names[1], review)
        runner.assert_not_called()

    def test_restart_continuation_allows_started_node_sql_progress(self):
        report, review = self._restart_after_first_start(answering=True)
        uuid = self.answers[self.active['host']]['status']['wsrep_gcomm_uuid']
        self.answers[self.active['host']]['status']['wsrep_gcomm_uuid'] = uuid[:19] + 'abcd' + uuid[23:]
        with self.transport(), self.host_run(return_value=dict(
                exit_code=0, outcome='ok', output='', truncated=False, reason=None)) as runner:
            result = self.run_review(report, self.names[1], review)
        runner.assert_called_once()
        started = next(row for row in result['report']['nodes'] if row['node'] == self.names[0])
        self.assertIs(started['running'], True)
        self.assertEqual(started['evidence']['seqno'], '200')

    def _assert_restart_refuses_started_change(self, field, value, variable=False):
        report, review = self._restart_after_first_start(answering=True)
        section = 'variables' if variable else 'status'
        self.answers[self.active['host']][section][field] = value
        with self.transport(), self.host_run() as runner:
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.run_review(report, self.names[1], review)
        runner.assert_not_called()

    def test_restart_continuation_refuses_started_node_history_change(self):
        self._assert_restart_refuses_started_change(
            'wsrep_local_state_uuid', '11111111-2222-3333-4444-555555555555')

    def test_restart_continuation_refuses_started_node_communication_uuid_change(self):
        self._assert_restart_refuses_started_change(
            'wsrep_gcomm_uuid', '11111111-2222-3333-4444-555555555555')

    def test_restart_continuation_refuses_started_node_installation_change(self):
        self._assert_restart_refuses_started_change('datadir', '/srv/replaced', variable=True)

    def test_restart_continuation_refuses_started_node_quorum_override_change(self):
        self._assert_restart_refuses_started_change('wsrep_provider_options',
            'base_dir=/srv/provider; pc.ignore_quorum=TRUE; pc.ignore_sb=FALSE; pc.recovery=TRUE;',
            variable=True)

    def test_restart_continuation_refuses_started_node_install_change_since_review(self):
        # The started node's SQL read fails during the recollection, so only
        # its saved record can supply install facts. A record changed since
        # the review (here: between the first authority check and the
        # recollection) must refuse the remaining starts.
        report, review = self._restart_after_first_start()
        original = cluster_recovery._collect_into
        def change_since_review(session, workspace, **kwargs):
            record = self.store.galera_node_effective(self.names[0])
            record['install'] = dict(record['install'], datadir='/srv/replaced')
            self.store.galera_node_save(self.names[0], record)
            return original(session, workspace, **kwargs)
        message = "%s's installation changed since the review. Nothing was run." % self.names[0]
        with self.transport(), \
                mock.patch.object(cluster_recovery, '_collect_into', side_effect=change_since_review), \
                self.host_run() as runner:
            with self.assertRaisesRegex(ValueError, re.escape(message)):
                self.run_review(report, self.names[1], review)
        runner.assert_not_called()

    def test_restart_continuation_binds_reviewed_install_and_unchanged_proceeds(self):
        report, review = self._restart_after_first_start()
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        continuation = session.get('restart_continuation')
        self.assertIsNotNone(continuation)
        self.assertEqual(set(continuation['reviewed']), set(session['nodes']))
        for key, snapshot in continuation['reviewed'].items():
            record = self.store.galera_node_effective(key) or {}
            self.assertEqual(snapshot['revision'], record.get('revision', 0))
            self.assertEqual(snapshot['install_hash'], cluster_recovery._hash(record.get('install')))
        with self.transport(), self.host_run(return_value=dict(
                exit_code=0, outcome='ok', output='', truncated=False, reason=None)) as runner:
            self.run_review(report, self.names[1], review)
        runner.assert_called_once()

    def test_restart_continuation_tolerates_started_node_login_refusal(self):
        report, review = self._restart_after_first_start()
        # The node this continuation started is expected to run; a refused
        # SQL login there must not block the remaining starts.
        self.clients.failures[self.active['host']] = connector.ConnectorError(
            'ERROR 1045 (28000): Access denied for user')
        with self.transport(), self.host_run(return_value=dict(
                exit_code=0, outcome='ok', output='', truncated=False, reason=None)) as runner:
            self.run_review(report, self.names[1], review)
        runner.assert_called_once()

    def test_restart_continuation_still_refuses_other_answering_node(self):
        report, review = self._restart_after_first_start()
        self.clients.failures[self.names[2] + '.example'] = connector.ConnectorError(
            'ERROR 1045 (28000): Access denied for user')
        with self.transport(), self.host_run() as runner:
            with self.assertRaisesRegex(ValueError, self.names[2] + ' is running now[.] Nothing was run[.]'):
                self.run_review(report, self.names[1], review)
        runner.assert_not_called()

    def test_answered_but_typed_states_refuse_stopped_attestation(self):
        self.link(self.names[1])
        host = self.names[1] + '.example'
        with self.transport():
            report = self.collect()
        original = copy.deepcopy(self.answers[host])
        reader = galera_peers.read_peers
        observed = {}
        def read(*args, **kwargs):
            result = reader(*args, **kwargs)
            observed.update((row['profile_id'], row) for row in result['peers'])
            return result
        for outcome in ('not_galera', 'unproved', 'mismatch'):
            with self.subTest(outcome=outcome):
                answer = self.answers[host] = copy.deepcopy(original)
                if outcome == 'unproved':
                    answer['variables']['wsrep_on'] = 'OFF'
                    answer['status'].pop('wsrep_gcomm_uuid')
                elif outcome == 'mismatch':
                    answer['status']['wsrep_gcomm_uuid'] = 'unrelated-server'
                else:
                    answer['variables'].update(wsrep_on='OFF', wsrep_provider='none')
                    answer['status'].update(wsrep_connected='OFF', wsrep_cluster_size='0')
                with self.transport(), mock.patch.object(galera_peers, 'read_peers', side_effect=read):
                    report = self.collect(report['session'])
                self.assertEqual(observed[self.names[1]]['outcome'], outcome)
                # The session keeps the typed answered state; the 1.0 report
                # contract still shows sql 'failed' for it.
                session = cluster_recovery._registry(self.workspace).sessions[report['session']]
                self.assertEqual(session['nodes'][self.names[1]]['sql'], outcome)
                row = next(row for row in report['nodes'] if row['node'] == self.names[1])
                self.assertEqual(row['sql'], 'failed')
                with self.assertRaisesRegex(ValueError, 'answered over SQL'):
                    self.evidence(report, self.names[1], 'stopped')

    def test_failed_recovery_paste_clears_previous_position_and_reviews(self):
        report = self.prepare_stopped()
        self.enable_runs()
        row = next(row for row in self.command_rows(report, self.names[0]) if row['id'] == 'recover')
        text = recovery_fixtures.recovery_log(recovery_fixtures.HISTORY + ':777')
        text += 'myflames-attempt %s exit=0\n' % row['attempt_id']
        report = self.evidence(report, self.names[0], 'recovery_paste', text=text)
        unrelated = self.review(report, self.names[1])
        row = next(row for row in self.command_rows(report, self.names[0]) if row['id'] == 'recover')
        text = 'recovery failed\nmyflames-attempt %s exit=1\n' % row['attempt_id']
        with self.assertRaisesRegex(ValueError, 'did not prove a position'):
            self.evidence(report, self.names[0], 'recovery_paste', text=text)
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        self.assertIsNone(session['nodes'][self.names[0]]['seqno'])
        self.assertIsNone(session['nodes'][self.names[0]]['state_uuid'])
        self.assertNotIn(unrelated['token'], session['reviews'])
        with self.transport():
            report = self.collect(report['session'])
        node = next(row for row in report['nodes'] if row['node'] == self.names[0])
        self.assertNotIn(node['evidence']['source'], ('pasted', 'recovered'))
        self.assertNotEqual(node['evidence']['seqno'], '777')

    def test_final_key_file_read_cannot_outlive_session_or_node_link(self):
        report = self.prepare_stopped()
        self.enable_runs()
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        original = cluster_recovery._host_keys
        for change in ('revision', 'expiry'):
            with self.subTest(change=change), self.transport():
                session['window'].expired = False
                session['nodes'][self.names[0]]['revision'] = self.store.galera_node_effective(self.names[0])['revision']
                review = self.review(report, self.names[0])
                calls = []
                def key_read(record):
                    result = original(record)
                    if self.store.audit_records(status='pending'):
                        calls.append(True)
                        if len(calls) == 2:
                            if change == 'revision':
                                self.store.galera_node_save(self.names[0], self.store.galera_node_effective(self.names[0]))
                            else:
                                session['window'].expired = True
                    return result
                with mock.patch.object(cluster_recovery, '_host_keys', side_effect=key_read), \
                        self.host_run(return_value=dict(
                            exit_code=1, outcome='error', output='', truncated=False, reason=None)) as runner:
                    with self.assertRaises(ValueError):
                        self.run_review(report, self.names[0], review)
                    runner.assert_not_called()
                self.assertGreaterEqual(len(calls), 2)

    def test_post_send_progress_failure_reports_and_audits_unknown(self):
        from myflames.reviewed_writes import Progress
        report = self.prepare_stopped()
        self.enable_runs()
        original = Progress.set
        def fail_completion(progress, phase, *args, **kwargs):
            if phase == 'finished':
                raise ValueError('progress result failed')
            return original(progress, phase, *args, **kwargs)
        with self.transport():
            review = self.review(report, self.names[0])
            with self.host_run(return_value=dict(
                    exit_code=0, outcome='ok', output='', truncated=False, reason=None)), \
                    mock.patch.object(Progress, 'set', fail_completion):
                status, result = self.post('run', dict(session=report['session'], node=self.names[0],
                    row_id='recover', token=review['token'], typed=self.names[0]))
        self.assertEqual(status, 500, result)
        self.assertEqual(result['outcome'], 'unknown')
        self.assertIn('It may have run.', result['error'])
        self.assertEqual(self.store.audit_records()[0]['status'], 'unknown')

    def test_stopped_check_preserves_server_refusal_as_answer(self):
        report = self.prepare_stopped()
        self.enable_runs()
        original = peers.FakeConnection.run
        def read(conn, sql, *args, **kwargs):
            if sql == '/*myflames:cluster*/ SELECT 1':
                # Mirror connector.run: statement failures are only typed as
                # PartialReadError when the caller asks for partial stdout.
                if not kwargs.get('retain_partial_stdout'):
                    raise connector.ConnectorError('ERROR 1047 (08S01): WSREP has not yet prepared node')
                self.assertIn('--skip-reconnect', kwargs.get('extra_flags') or [])
                raise connector.PartialReadError('ERROR 1047 (08S01): WSREP has not yet prepared node', '')
            return original(conn, sql, *args, **kwargs)
        with self.transport():
            review = self.review(report, self.names[0])
            with mock.patch.object(peers.FakeConnection, 'run', read), \
                    self.host_run(return_value=dict(
                        exit_code=1, outcome='error', output='', truncated=False, reason=None)) as runner:
                with self.assertRaisesRegex(ValueError, 'is running now[.] Nothing was run[.]'):
                    self.run_review(report, self.names[0], review)
            runner.assert_not_called()

    def _assert_remaining_restart_survives(self, outcome='ok', raise_after_start=False):
        report, review = self._restart_after_first_start(outcome=outcome, raise_after_start=raise_after_start)
        rows = self.command_rows(report, self.names[1])
        self.assertTrue(any(row['id'] == 'start' and row['runnable'] for row in rows))
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        self.assertIn(review['token'], session['reviews'])
        self.assertIsNone(session['nodes'][self.names[0]]['running'])
        self.assertIs(session['nodes'][self.names[1]]['running'], False)
        with self.transport(), self.host_run(return_value=dict(
                exit_code=0, outcome='ok', output='', truncated=False, reason=None)) as runner:
            self.run_review(report, self.names[1], review)
        runner.assert_called_once()

    def test_restart_all_preserves_remaining_starts_after_command_error(self):
        self._assert_remaining_restart_survives(outcome='error')

    def test_restart_all_preserves_remaining_starts_after_unknown_result(self):
        self._assert_remaining_restart_survives(outcome='unknown')

    def test_restart_all_preserves_remaining_starts_after_runner_exception(self):
        self._assert_remaining_restart_survives(raise_after_start=True)

    def test_runner_exception_clears_stale_authority_before_unlocking_session(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            with self.host_run(return_value=dict(exit_code=0, outcome='ok',
                    output=recovery_fixtures.recovery_log(recovery_fixtures.HISTORY + ':777'),
                    truncated=False, reason=None)):
                report = self.run_review(report, self.names[0], review)['report']
            self.review(report, self.names[1])
            review = self.review(report, self.names[0])
            session = cluster_recovery._registry(self.workspace).sessions[report['session']]
            lock, released = session['lock'], []
            class ObservedLock:
                def __enter__(inner):
                    return lock.__enter__()
                def __exit__(inner, kind, value, traceback):
                    if kind is not None:
                        released.append((session['nodes'][self.names[0]]['seqno'], dict(session['reviews'])))
                    return lock.__exit__(kind, value, traceback)
            session['lock'] = ObservedLock()
            try:
                with self.host_run(side_effect=ValueError('transport lost')):
                    with self.assertRaises(cluster_recovery.RunOutcomeUnknown):
                        self.run_review(report, self.names[0], review)
            finally:
                session['lock'] = lock
        self.assertEqual(released, [(None, {})])

    def test_nondefault_ssh_port_audits_only_workspace_alias_entries(self):
        saved = self.link(self.names[0])
        record = ssh_connections.get(self.store, saved['id'])
        record['port'] = 2222
        alias = '[%s]:2222' % record['host']
        workspace_file = Path(record['_known_hosts'])
        trusted = workspace_file.read_text(encoding='ascii').replace(
            record['host'] + ' ', '%s ' % alias)
        user_file = Path.home() / '.ssh' / 'known_hosts'
        user_file.parent.mkdir(parents=True, exist_ok=True)
        second_user_file = user_file.with_name('known_hosts2')
        global_file = workspace_file.parent / 'recovery-global-known-hosts'
        files = {'workspace': workspace_file, 'user': user_file,
                 'user2': second_user_file, 'global': global_file}
        algorithm = b'ssh-ed25519'
        blob = struct.pack('>I', len(algorithm)) + algorithm + struct.pack('>I', 32) + bytes(reversed(range(32)))
        encoded = base64.b64encode(blob).decode('ascii')
        bare = '%s ssh-ed25519 %s\n' % (record['host'], encoded)
        aliased = '%s ssh-ed25519 %s\n' % (alias, encoded)
        original = self.local_ssh
        searched = []
        def configured(argv, *args, **kwargs):
            result = original(argv, *args, **kwargs)
            if '-F' in argv:
                searched.append((argv[argv.index('-F') + 1], argv[argv.index('-f') + 1]))
            return result

        def write(where, extra):
            for name, path in files.items():
                path.write_text((trusted if name == 'workspace' else '') +
                                (extra if where == name else ''), encoding='ascii')

        def trust():
            explicit = cluster_recovery._host_keys(record)
            searched[:] = []
            with mock.patch.object(connector, '_run_bounded', side_effect=configured), \
                    mock.patch.object(sftp, 'known_hosts_config',
                                      return_value=([], [str(global_file)])):
                return cluster_recovery._transport_trust(record, explicit, ['galera_new_cluster'])

        # The pinned run reads only the workspace file and looks up only the
        # alias, so a bare-host key or marker in an ambient file is accepted.
        for where in ('user', 'user2', 'global'):
            for extra in (bare, '@cert-authority ' + bare, '@revoked ' + bare):
                with self.subTest(where=where, extra=extra.strip()):
                    write(where, extra)
                    trust()
                    self.assertEqual(searched, [(alias, str(workspace_file))])
        # A bare-host entry in the workspace file is never looked up either,
        # while a second plain key for the alias is part of the reviewed set.
        for extra in (bare, aliased):
            with self.subTest(where='workspace', extra=extra.strip()):
                write('workspace', extra)
                trust()
        # The workspace file still refuses markers matched by the alias.
        for extra in ('@cert-authority ' + aliased, '@revoked ' + aliased):
            with self.subTest(where='workspace', extra=extra.strip()):
                write('workspace', extra)
                with self.assertRaises(ValueError):
                    trust()
                self.assertEqual(searched, [(alias, str(workspace_file))])

    def test_real_ssh_options_keep_ambient_trust_files_in_review_snapshot(self):
        saved = self.link(self.names[0])
        record = ssh_connections.get(self.store, saved['id'])
        explicit = cluster_recovery._host_keys(record)
        trust = cluster_recovery._transport_trust(record, explicit, ['galera_new_cluster'])
        files = {row['path']: row['sha256'] for row in trust['trust_files']}
        self.assertEqual(files, {record['_known_hosts']: explicit['file_hash'],
                                str(Path.home() / '.ssh' / 'known_hosts'): None,
                                str(Path.home() / '.ssh' / 'known_hosts2'): None})
        for pinned in (False, True):
            options = self.ssh_options(record, binary='/synthetic/ssh',
                                       host_key_alias=record['host'], pin_known_hosts=pinned)
            config = self.local_ssh(['/synthetic/ssh', '-G'] + options + [record['host']]).stdout.decode('utf-8')
            if pinned:
                self.assertIn('userknownhostsfile ' + record['_known_hosts'] + '\n', config)
                self.assertIn('globalknownhostsfile ' + ('NUL' if os.name == 'nt' else '/dev/null') + '\n',
                              config)
            else:
                defaults = ' '.join(str(Path.home() / '.ssh' / name) for name in ('known_hosts', 'known_hosts2'))
                self.assertIn('userknownhostsfile ' + defaults + '\n', config)
                self.assertIn('globalknownhostsfile ' + record['_known_hosts'] + '\n', config)

    def test_recovery_transport_requires_exact_reviewed_host_key_alias(self):
        saved = self.link(self.names[0])
        record = ssh_connections.get(self.store, saved['id'])
        record['port'] = 2222
        path = Path(record['_known_hosts'])
        path.write_text(path.read_text(encoding='ascii').replace(
            record['host'] + ' ', '[%s]:2222 ' % record['host']), encoding='ascii')
        explicit = cluster_recovery._host_keys(record)
        original = self.local_ssh
        def changed(argv, *args, **kwargs):
            result = original(argv, *args, **kwargs)
            if '-G' in argv:
                result.stdout = result.stdout.replace(
                    ('hostkeyalias [%s]:2222\n' % record['host']).encode('ascii'),
                    ('hostkeyalias %s\n' % record['host']).encode('ascii'))
            return result
        with mock.patch.object(connector, '_run_bounded', side_effect=changed):
            with self.assertRaisesRegex(ValueError, 'hostkeyalias|host.key alias|HostKeyAlias'):
                cluster_recovery._transport_trust(record, explicit, ['galera_new_cluster'])

    def test_recovery_transport_host_key_alias_compare_ignores_case(self):
        saved = self.link(self.names[0])
        record = ssh_connections.get(self.store, saved['id'])
        record['host'] = 'DB1.Example'
        path = Path(record['_known_hosts'])
        # OpenSSH lowercases the host it writes to known_hosts; the saved
        # connection keeps the casing the user typed.
        path.write_text(path.read_text(encoding='ascii').replace(
            saved['host'] + ' ', 'db1.example '), encoding='ascii')
        explicit = cluster_recovery._host_keys(record)
        self.assertIn('SHA256:', explicit['fingerprint'])
        searched = []
        original = self.local_ssh
        def capture(argv, *args, **kwargs):
            if '-F' in argv:
                searched.append(argv[argv.index('-F') + 1])
            return original(argv, *args, **kwargs)
        # The fake ssh -G prints the alias in lower case, like OpenSSH.
        with mock.patch.object(connector, '_run_bounded', side_effect=capture):
            trust = cluster_recovery._transport_trust(record, explicit, ['galera_new_cluster'])
        self.assertEqual(trust['host'], 'DB1.Example')
        # The audit search uses the lowercase alias, the name ssh accepts.
        self.assertEqual(searched, ['db1.example'])

    def test_hashed_lowercase_entry_for_a_different_key_is_found_and_refused(self):
        saved = self.link(self.names[0])
        record = ssh_connections.get(self.store, saved['id'])
        record['host'] = 'DB1.Example'
        path = Path(record['_known_hosts'])
        path.write_text(path.read_text(encoding='ascii').replace(
            saved['host'] + ' ', 'db1.example '), encoding='ascii')
        explicit = cluster_recovery._host_keys(record)
        # A hand edit of the owner-only file adds a hashed lowercase entry for
        # a different key, exactly the shape OpenSSH writes for the lowercase
        # host. ssh accepts it at run time, so the review must find it too.
        algorithm = b'ssh-ed25519'
        blob = struct.pack('>I', len(algorithm)) + algorithm + struct.pack('>I', 32) + bytes(reversed(range(32)))
        salt = bytes(range(20))
        digest = hmac.new(salt, b'db1.example', hashlib.sha1).digest()
        hashed = '|1|%s|%s ssh-ed25519 %s\n' % (base64.b64encode(salt).decode('ascii'),
                                               base64.b64encode(digest).decode('ascii'),
                                               base64.b64encode(blob).decode('ascii'))
        with open(path, 'a', encoding='ascii') as output:
            output.write(hashed)
        widened = cluster_recovery._host_keys(record)
        expected = 'SHA256:' + base64.b64encode(hashlib.sha256(blob).digest()).decode('ascii').rstrip('=')
        self.assertIn(expected, widened['fingerprint'])
        self.assertNotEqual(widened['fingerprint'], explicit['fingerprint'])
        # The added key was not part of this review, so the run refuses.
        with self.assertRaisesRegex(ValueError, 'unreviewed key'):
            cluster_recovery._transport_trust(record, explicit, ['galera_new_cluster'])

    def test_trust_check_reads_effective_configuration_with_reviewed_command(self):
        report = self.prepare_stopped()
        self.enable_runs()
        reads = []
        original = self.local_ssh
        def capture(argv, *args, **kwargs):
            if '-G' in argv:
                reads.append(list(argv))
            return original(argv, *args, **kwargs)
        with self.transport(), mock.patch.object(connector, '_run_bounded', side_effect=capture):
            review = self.review(report, self.names[0])
        self.assertEqual(len(reads), 2)
        command = ' '.join(review['argv'])
        for argv in reads:
            self.assertEqual(argv[-1], command)
            self.assertEqual(argv[argv.index('--') + 1], self.ssh_records[self.names[0]]['host'])

    def test_pinned_ssh_configuration_refuses_host_key_lookup_bypasses(self):
        report = self.prepare_stopped()
        self.enable_runs()
        original = self.local_ssh
        null_global = 'GlobalKnownHostsFile=' + ('NUL' if os.name == 'nt' else '/dev/null')
        for extra in ('nohostauthenticationforlocalhost yes', 'nohostauthenticationforproxycommand yes',
                      'verifyhostkeydns yes', 'checkhostip yes', 'canonicalizehostname yes',
                      'knownhostscommand external-command'):
            def changed(argv, *args, **kwargs):
                result = original(argv, *args, **kwargs)
                # Only the pinned read (the one the run uses) reports the bypass.
                if '-G' in argv and null_global in argv:
                    result.stdout += (extra + '\n').encode('ascii')
                return result
            with self.subTest(extra=extra), self.transport(), \
                    mock.patch.object(connector, '_run_bounded', side_effect=changed), \
                    self.host_run() as runner, self.assertRaises(ValueError):
                self.review(report, self.names[0])
            runner.assert_not_called()

    def test_unpinned_localhost_authentication_bypass_is_overridden_by_the_pin(self):
        # A user ssh_config with NoHostAuthenticationForLocalhost yes shows up
        # only in the unpinned read; the run pins it to no on its command line
        # (OpenSSH keeps the first value), so the pinned read decides.
        report = self.prepare_stopped()
        self.enable_runs()
        original = self.local_ssh
        null_global = 'GlobalKnownHostsFile=' + ('NUL' if os.name == 'nt' else '/dev/null')
        pinned_reads = []
        def changed(argv, *args, **kwargs):
            result = original(argv, *args, **kwargs)
            if '-G' in argv and null_global not in argv:
                result.stdout += b'nohostauthenticationforlocalhost yes\n'
            elif '-G' in argv:
                pinned_reads.append(list(argv))
            return result
        with self.transport(), mock.patch.object(connector, '_run_bounded', side_effect=changed):
            self.review(report, self.names[0])
        self.assertTrue(pinned_reads)
        self.assertTrue(all('NoHostAuthenticationForLocalhost=no' in argv for argv in pinned_reads))

    def test_pinned_read_still_refuses_localhost_authentication_bypass(self):
        # If a client ignored the pin, the pinned read would show yes: refuse.
        report = self.prepare_stopped()
        self.enable_runs()
        original = self.local_ssh
        def changed(argv, *args, **kwargs):
            result = original(argv, *args, **kwargs)
            if '-G' in argv:
                result.stdout = result.stdout.replace(b'nohostauthenticationforlocalhost no\n', b'')
                result.stdout += b'nohostauthenticationforlocalhost yes\n'
            return result
        with self.transport(), mock.patch.object(connector, '_run_bounded', side_effect=changed), \
                self.host_run() as runner, self.assertRaises(ValueError):
            self.review(report, self.names[0])
        runner.assert_not_called()

    def test_recovery_sftp_and_host_command_receive_exact_alias_and_pinned_trust(self):
        report = self.prepare_stopped()
        saved = self.ssh_records[self.names[0]]
        draft = {key: saved[key] for key in ssh_connections._FIELDS}
        self.ssh_records[self.names[0]] = ssh_connections.save(self.store, {
            'connection': dict(draft, id=saved['id'], port=2222)})['connection']
        path = Path(ssh_connections.known_hosts_file(self.store))
        path.write_text(path.read_text(encoding='ascii').replace(
            saved['host'] + ' ', '[%s]:2222 ' % saved['host']), encoding='ascii')
        self.enable_runs()
        # Before re-linking, the port change left both links stale and nothing is read from the host.
        self.assertIsNone(self.store.remote_access_effective(self.names[0]))
        self.assertIsNone(self.store.galera_node_effective(self.names[0]))
        before_relink = []
        def files_before(**kwargs):
            before_relink.append(kwargs)
            return FileTransport(self, {'host': kwargs['spec']['ssh_host']})
        with self.transport(), mock.patch.object(sftp, 'SftpSession', side_effect=files_before):
            report = self.collect(report['session'])
        self.assertFalse([kw for kw in before_relink if kw['spec']['ssh_host'] == saved['host']])
        stale_node = next(row for row in report['nodes'] if row['node'] == self.names[0])
        self.assertEqual(stale_node['ssh'], 'none')
        # Re-link in the required order: save Remote management, save Galera node access
        # (which clears old install facts), then detect the engine again before recovery.
        stale_access = self.store.remote_access_get(self.names[0])
        self.store.remote_access_save(
            self.names[0], {'ssh_connection_id': saved['id'], 'unit': stale_access['unit']},
            expect_revision=stale_access['revision'])
        self.request_api('node', dict(
            connection=self.connection, profile_id=self.names[0],
            ssh_connection_id=saved['id'], sftp_state_dir='/data', sudo=False))
        self.assertIsNone(self.store.galera_node_effective(self.names[0])['install'])
        with self.transport():
            report = self.collect(report['session'])
        self.assertTrue(any(row['id'] == 'need-engine' for row in self.command_rows(report, self.names[0])))
        self.clients.failures.pop(self.names[0] + '.example')
        with self.transport():
            report = self.collect(report['session'])
        report = self.evidence(report, self.names[0], 'install', facts=recovery_fixtures.installation())
        self.clients.failures[self.names[0] + '.example'] = connector.ConnectorError('Connection refused')
        seen = []
        def files(**kwargs):
            seen.append(kwargs)
            return FileTransport(self, {'host': kwargs['spec']['ssh_host']})
        with self.transport(), mock.patch.object(sftp, 'SftpSession', side_effect=files):
            report = self.collect(report['session'])
            report = self.evidence(report, self.names[0], 'stopped')
            report = self.evidence(report, self.names[0], 'still_off')
            review = self.review(report, self.names[0])
            with self.host_run(return_value=dict(exit_code=1, outcome='error', output='',
                                                truncated=False, reason=None)) as runner:
                self.run_review(report, self.names[0], review)
        self.assertTrue(seen)
        self.assertTrue(any(
            kw['spec']['ssh_host'] == saved['host'] and kw['spec'].get('ssh_port') == 2222
            for kw in seen))
        for kwargs in seen:
            host = kwargs['spec']['ssh_host']
            port = kwargs['spec'].get('ssh_port') or 22
            self.assertEqual(kwargs.get('host_key_alias'), '[%s]:%s' % (host, port) if port != 22 else host)
            self.assertIs(kwargs.get('pin_known_hosts'), True)
        self.assertEqual(runner.call_args[1].get('host_key_alias'),
                         '[%s]:2222' % self.ssh_records[self.names[0]]['host'])
        self.assertTrue(callable(runner.call_args[1].get('on_spawn')))

    def test_invalid_member_install_facts_do_not_abort_other_members(self):
        victim = self.names[1]
        original = copy.deepcopy(self.answers[victim + '.example'])
        for variant in ('engine_product', 'provider_path', 'datadir', 'provider_home'):
            with self.subTest(variant=variant):
                self.answers[victim + '.example'] = copy.deepcopy(original)
                variables = self.answers[victim + '.example']['variables']
                if variant == 'engine_product':
                    variables['version_comment'] = 'Percona XtraDB Cluster (GPL)'
                elif variant == 'provider_path':
                    variables['wsrep_provider_options'] = (
                        'base_dir=/' + 'a' * 5000 + '; pc.ignore_quorum=FALSE; '
                        'pc.ignore_sb=FALSE; pc.recovery=TRUE;')
                else:
                    variables['datadir' if variant == 'datadir' else 'wsrep_data_home_dir'] = '/' + 'a' * 5000
                with self.transport():
                    report = self.collect()
                rows = {row['name']: row for row in report['nodes']}
                self.assertEqual(rows[victim]['sql'], 'invalid_identity')
                self.assertEqual(rows[victim]['sql_reason'],
                                 'This server answered, but its install facts could not be used.')
                self.assertIs(rows[victim]['running'], True)
                with self.assertRaises(ValueError):
                    self.evidence(report, victim, 'stopped')
                for name in (self.names[0], self.names[2]):
                    self.assertEqual(rows[name]['sql'], 'read')
                self.assertNotIn('/' + 'a' * 5000, json.dumps(report))

    def test_per_node_install_validation_error_uses_fixed_reason_and_continues(self):
        original = cluster_recovery._save_sql_install
        def save(session, node, facts, workspace):
            if node['node'] == self.names[1]:
                raise ValueError('sensitive-install-value ' + SECRET)
            return original(session, node, facts, workspace)
        with self.transport(), mock.patch.object(cluster_recovery, '_save_sql_install', side_effect=save):
            report = self.collect()
        rows = {row['name']: row for row in report['nodes']}
        self.assertIn('install facts could not be used', rows[self.names[1]]['sql_reason'])
        self.assertNotEqual(rows[self.names[1]]['sql'], 'read')
        self.assertEqual(rows[self.names[0]]['sql'], 'read')
        self.assertEqual(rows[self.names[2]]['sql'], 'read')
        self.assertNotIn('sensitive-install-value', json.dumps(report))

    def test_saved_active_read_only_applies_to_other_member_when_request_omits_flag(self):
        report = self.prepare_stopped()
        self.store.set_profile_safety(self.names[0], read_only=True)
        self.enable_runs()
        self.assertNotIn('read_only', self.connection)
        with self.transport(), self.host_run() as runner:
            for name in self.names:
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'Read-only'):
                    self.review(report, name)
            runner.assert_not_called()
        refused = [row for row in self.store.audit_records() if row['operation'] == cluster_recovery.OPERATION]
        self.assertEqual(len(refused), len(self.names))
        self.assertTrue(all(row['status'] == 'refused' and row['outcome'] == 'read_only' for row in refused))

    def test_run_mode_refuses_unchecked_or_session_changing_ssh_configuration(self):
        report = self.prepare_stopped()
        self.enable_runs()
        for helper in (None, mock.Mock(return_value=(False, 'Run over SSH requires SessionType=default in the SSH configuration.'))):
            with self.subTest(helper=helper), self.transport(), \
                    mock.patch.object(sftp, 'session_overrides_ok', helper, create=True), self.host_run() as runner:
                with self.assertRaisesRegex(ValueError, 'SSH|ssh'):
                    self.review(report, self.names[0])
                runner.assert_not_called()

    def test_server_login_refusals_cancel_stopped_attestation_before_recovery(self):
        report = self.prepare_stopped()
        self.enable_runs()
        for code in (1045, 1040, 1129, 1130, 3000):
            with self.subTest(code=code), self.transport():
                review = self.review(report, self.names[0])
                self.clients.failures[self.active['host']] = connector.ConnectorError(
                    'ERROR %d (HY000): server refused login' % code)
                with self.host_run() as runner, self.assertRaisesRegex(ValueError,
                        'is running now[.] Nothing was run[.]'):
                    self.run_review(report, self.names[0], review)
                runner.assert_not_called()
                session = cluster_recovery._registry(self.workspace).sessions[report['session']]
                node = session['nodes'][self.names[0]]
                self.assertIs(node['running'], True)
                self.assertIsNone(node['seqno'])
                self.assertIsNone(node['source'])
                self.clients.failures[self.active['host']] = connector.ConnectorError('Connection refused')
                report = self.collect(report['session'])
                report = self.evidence(report, self.names[0], 'stopped')
                report = self.evidence(report, self.names[0], 'still_off')

    def test_client_connect_failures_keep_explicit_stop_at_last_moment(self):
        report = self.prepare_stopped()
        self.enable_runs()
        for text in ('ERROR 2002 (HY000): local socket unavailable',
                     'ERROR 2003 (HY000): connection refused', 'ERROR 2005 (HY000): unknown host',
                     'Connection timed out'):
            with self.subTest(text=text), self.transport():
                review = self.review(report, self.names[0])
                self.clients.failures[self.active['host']] = connector.ConnectorError(text)
                with self.host_run(return_value=dict(exit_code=1, outcome='error', output='',
                                                     truncated=False, reason=None)) as runner:
                    result = self.run_review(report, self.names[0], review)
                runner.assert_called_once()
                report = result['report']
                node = next(row for row in report['nodes'] if row['node'] == self.names[0])
                self.assertIs(node['running'], False)
                self.assertEqual(node['running_source'], 'attested')

    def test_answered_but_refused_or_invalid_identity_cannot_be_marked_stopped(self):
        for outcome in ('refused', 'invalid_identity'):
            with self.subTest(outcome=outcome):
                if self.ssh_records:
                    for saved in self.ssh_records.values():
                        ssh_connections.delete(self.store, saved['id'])
                    self.ssh_records.clear()
                    self.clients.failures.clear()
                report = self.prepare_stopped()
                report = self.recover_position(report, self.names[1])
                host = self.names[1] + '.example'
                if outcome == 'refused':
                    self.clients.failures[host] = connector.ConnectorError('ERROR 1040 (08004): Too many connections')
                else:
                    self.clients.failures.pop(host)
                    self.answers[host]['variables']['hostname'] = 'uncheckable host'
                with self.transport():
                    report = self.collect(report['session'])
                node = next(row for row in report['nodes'] if row['node'] == self.names[1])
                self.assertEqual(node['sql'], outcome)
                self.assertNotEqual(node['running_source'], 'attested')
                self.assertNotIn(node['evidence']['source'], ('pasted', 'recovered'))
                self.assertNotEqual(node['evidence']['seqno'], '777')
                self.assertNotIn('until it answers', node['sql_reason'])
                with self.assertRaises(ValueError):
                    self.evidence(report, self.names[1], 'stopped')
                self.answers[host]['variables']['hostname'] = peers.recording('galera-healthy-' + self.names[1])['variables']['hostname']
                self.clients.failures.pop(host, None)

    def test_bootstrap_and_start_recollect_drop_answering_peer_stop_and_position(self):
        for restart_all in (False, True):
            for outcome in ('refused', 'invalid_identity'):
                with self.subTest(restart_all=restart_all, outcome=outcome):
                    if self.ssh_records:
                        for saved in self.ssh_records.values():
                            ssh_connections.delete(self.store, saved['id'])
                        self.ssh_records.clear()
                        self.clients.failures.clear()
                    report = self.prepare_start_plan(restart_all=restart_all)
                    host = self.names[1] + '.example'
                    row = 'start' if restart_all else 'bootstrap'
                    with self.transport():
                        review = self.review(report, self.names[0], row)
                        if outcome == 'refused':
                            self.clients.failures[host] = connector.ConnectorError('ERROR 1130 (HY000): Host is blocked')
                        else:
                            self.clients.failures.pop(host)
                            self.answers[host]['variables']['hostname'] = 'uncheckable host'
                        with self.host_run() as runner, self.assertRaises(ValueError):
                            self.run_review(report, self.names[0], review)
                        runner.assert_not_called()
                    session = cluster_recovery._registry(self.workspace).sessions[report['session']]
                    node = session['nodes'][self.names[1]]
                    self.assertEqual(node['sql'], outcome)
                    self.assertNotEqual(node['running_source'], 'attested')
                    self.assertNotIn(node['source'], ('pasted', 'recovered'))
                    self.assertEqual(session['plan']['decision'], 'refuse')
                    self.answers[host]['variables']['hostname'] = peers.recording('galera-healthy-' + self.names[1])['variables']['hostname']
                    self.clients.failures.pop(host, None)

    def test_failed_collect_keeps_previous_nodes_but_clears_inventory_ack_and_reviews(self):
        report = self.prepare_start_plan()
        with self.transport():
            review = self.review(report, self.names[0], 'bootstrap')
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        nodes, before = session['nodes'], copy.deepcopy(session['nodes'])
        self.assertTrue(session['inventory_complete'])
        self.assertIsNotNone(session['ack'])
        self.assertIn(review['token'], session['reviews'])
        original = cluster_recovery._read_files
        def files(current, node, workspace, **kwargs):
            if node['node'] == self.names[1]:
                raise RuntimeError('collection failed after building part of its table')
            return original(current, node, workspace, **kwargs)
        with self.transport(), mock.patch.object(cluster_recovery, '_read_files', side_effect=files):
            with self.assertRaisesRegex(RuntimeError, 'collection failed'):
                self.collect(report['session'])
        self.assertIs(session['nodes'], nodes)
        self.assertEqual(session['nodes'], before)
        self.assertFalse(session['inventory_complete'])
        self.assertIsNone(session['ack'])
        self.assertEqual(session['reviews'], {})
        with self.transport(), self.host_run() as runner, self.assertRaises(ValueError):
            self.run_review(report, self.names[0], review)
        runner.assert_not_called()

    def test_slow_node_ssh_read_is_reported_within_a_bounded_wait(self):
        # A peer that never answers must not stall the whole collection: the
        # shared wait reports the slow node and the other nodes still read.
        report = self.prepare_stopped()
        original = cluster_recovery._read_files
        stuck = threading.Event()
        self.addCleanup(stuck.set)

        def files(current, node, workspace, **kwargs):
            if node['node'] == self.names[1]:
                if not stuck.wait(20):
                    raise RuntimeError('The slow node was abandoned, not awaited.')
                raise AssertionError('The bounded wait returned before the slow node.')
            return original(current, node, workspace, **kwargs)

        with self.transport(), mock.patch.object(cluster_recovery, '_read_files', side_effect=files), \
                mock.patch.object(cluster_recovery, 'SSH_COLLECT_TIMEOUT', 1):
            started = time.monotonic()
            report = self.collect(report['session'])
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 20)
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        slow = session['nodes'][self.names[1]]
        self.assertEqual(slow['ssh'], 'failed')
        self.assertIn('did not answer its SSH file read', slow['ssh_reason'])
        self.assertIsNone(slow['grastate'])
        for name in (self.names[0], self.names[2]):
            self.assertEqual(session['nodes'][name]['ssh'], 'linked')
            self.assertIsNotNone(session['nodes'][name]['grastate'])

    def test_run_looks_up_node_only_after_session_lock_is_held(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            session = cluster_recovery._registry(self.workspace).sessions[report['session']]
            lock, held, lookups = session['lock'], [False], []
            class ObservedLock:
                def __enter__(inner):
                    result = lock.__enter__()
                    held[0] = True
                    return result
                def __exit__(inner, *args):
                    held[0] = False
                    return lock.__exit__(*args)
            original = cluster_recovery._node
            def node(current, key):
                self.assertTrue(held[0], 'Recovery node lookup preceded the session lock.')
                lookups.append(key)
                return original(current, key)
            session['lock'] = ObservedLock()
            try:
                with mock.patch.object(cluster_recovery, '_node', side_effect=node), \
                        self.host_run(return_value=dict(exit_code=1, outcome='error', output='',
                                                        truncated=False, reason=None)):
                    self.run_review(report, self.names[0], review)
            finally:
                session['lock'] = lock
        self.assertTrue(lookups)
        self.assertFalse(cluster_recovery._RUNS)

    def test_failure_before_spawn_is_refused_and_does_not_claim_unknown_outcome(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            with self.host_run(side_effect=ValueError('SSH executable is missing'), spawned=False):
                status, result = self.post('run', dict(session=report['session'], node=self.names[0],
                    row_id='recover', token=review['token'], typed=self.names[0]))
        self.assertEqual(status, 400, result)
        self.assertNotIn('may have run', json.dumps(result).lower())
        rows = [row for row in self.store.audit_records() if row['operation'] == cluster_recovery.OPERATION]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['status'], 'refused')
        self.assertNotIn('may have run', rows[0]['message'].lower())
        self.assertFalse(self.store.audit_records(status='pending'))

    def test_node_access_audits_ssh_link_and_sudo_opt_in_as_local_metadata(self):
        saved = self.link(self.names[0])
        payload = dict(connection=self.connection, profile_id=self.names[0], ssh_connection_id=saved['id'],
                       sftp_state_dir='/data', sudo=True)
        with mock.patch.object(connector, 'MySQLConnection') as sql, \
                mock.patch.object(sftp, 'SftpSession') as ssh, self.host_run() as runner:
            self.request_api('node', payload)
            self.request_api('node', dict(payload, ssh_connection_id=None, sudo=False))
            sql.assert_not_called()
            ssh.assert_not_called()
            runner.assert_not_called()
        rows = [row for row in self.store.audit_records() if row['operation'] == 'galera_node_access']
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row['status'] == 'ok' for row in rows))
        self.assertTrue(all(row['target']['node'] == self.names[0] for row in rows))
        self.assertEqual(rows[0]['after']['ssh_connection_id'], None)
        self.assertIs(rows[0]['after']['sudo'], False)
        self.assertEqual(rows[1]['after']['ssh_connection_id'], saved['id'])
        self.assertIs(rows[1]['after']['sudo'], True)
        self.assertNotIn(SECRET, json.dumps(rows))

    def pending_host_claim(self, node, age, spawn_delay=0):
        """Persist a real pending audit with controlled creation and spawn ages."""
        created = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=age)
        attempted_at = created.isoformat()
        target = {'node': node}
        if spawn_delay is not None:
            target['spawned_at'] = (created + datetime.timedelta(seconds=spawn_delay)).isoformat()
        profile = self.store.get('profile', node)
        audit = dbops.AuditTrail(self.store, cluster_recovery.OPERATION, 'ui', connection=self.request(profile))
        with mock.patch.object(dbops, '_now', return_value=attempted_at):
            audit.attempt(['mariadbd --wsrep-recover'], target=target)
        return audit.id

    def test_old_pending_claim_requires_explicit_unknown_acknowledgement_and_keeps_audit(self):
        report = self.prepare_start_plan()
        with self.transport():
            review = self.review(report, self.names[0], 'bootstrap')
        pending = self.pending_host_claim(self.names[0], cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN + 1)
        other = self.pending_host_claim(self.names[1], cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN + 1)
        with self.transport(), self.host_run() as runner:
            with self.assertRaisesRegex(ValueError, 'pending host-command audit'):
                self.review(report, self.names[0], 'bootstrap')
            report = self.evidence(report, self.names[0], 'outcome_unknown')
            runner.assert_not_called()
        rows = {row['id']: row for row in self.store.audit_records()}
        self.assertEqual(rows[pending]['status'], 'unknown')
        self.assertEqual(rows[pending]['outcome'], 'unknown')
        self.assertIs(rows[pending]['after']['acknowledged_outcome_unknown'], True)
        self.assertIn('may have run', rows[pending]['message'].lower())
        self.assertEqual(rows[other]['status'], 'pending')
        self.assertFalse(report['inventory_complete'])
        self.assertFalse(report['acknowledged'])
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        self.assertNotIn(review['token'], session['reviews'])
        self.assertEqual(session['reviews'], {})
        node = session['nodes'][self.names[0]]
        self.assertIsNone(node['running'])
        self.assertIsNone(node['source'])
        self.assertIsNone(node['seqno'])

    def test_pending_unknown_acknowledgement_refuses_young_or_live_claims(self):
        report = self.prepare_stopped()
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        young = self.pending_host_claim(self.names[0], cluster_recovery.RUN_TIMEOUT)
        with self.assertRaisesRegex(ValueError, 'Wait|wait'):
            self.evidence(report, self.names[0], 'outcome_unknown')
        self.assertEqual(self.store.audit_records(record_id=young)[0]['status'], 'pending')
        old = self.pending_host_claim(self.names[1], cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN
                                     + cluster_recovery.PRE_SPAWN_TIMEOUT + 1, spawn_delay=None)
        key = cluster_recovery._run_key(self.workspace, session['nodes'][self.names[1]])
        with cluster_recovery._RUN_LOCK:
            cluster_recovery._RUNS[key] = {'session': session['id'], 'event': threading.Event()}
        try:
            with self.assertRaisesRegex(ValueError, 'running'):
                self.evidence(report, self.names[1], 'outcome_unknown')
        finally:
            with cluster_recovery._RUN_LOCK:
                cluster_recovery._RUNS.pop(key, None)
        self.assertEqual(self.store.audit_records(record_id=old)[0]['status'], 'pending')

    def test_pending_claim_ages_from_late_spawn_not_creation(self):
        report = self.prepare_stopped()
        interval = cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN
        claim = self.pending_host_claim(self.names[0], interval + cluster_recovery.PRE_SPAWN_TIMEOUT + 1,
                                       spawn_delay=cluster_recovery.PRE_SPAWN_TIMEOUT + 90)
        row = self.store.audit_records(record_id=claim)[0]
        spawned_at = datetime.datetime.fromisoformat(row['target']['spawned_at'])
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        self.assertNotIn(cluster_recovery._run_key(self.workspace, session['nodes'][self.names[0]]),
                         cluster_recovery._RUNS)
        # No local runner owns this claim: another backend relies on its
        # durable spawn time, including the exact timeout-plus-margin boundary.
        for elapsed in (interval - 1, interval):
            with self.subTest(elapsed=elapsed), \
                    mock.patch.object(cluster_recovery.datetime, 'datetime', wraps=datetime.datetime) as clock:
                clock.now.return_value = spawned_at + datetime.timedelta(seconds=elapsed)
                with self.assertRaisesRegex(ValueError, 'Wait'):
                    self.evidence(report, self.names[0], 'outcome_unknown')
            self.assertEqual(self.store.audit_records(record_id=claim)[0], row)
        with mock.patch.object(cluster_recovery.datetime, 'datetime', wraps=datetime.datetime) as clock:
            clock.now.return_value = spawned_at + datetime.timedelta(seconds=interval, microseconds=1)
            self.evidence(report, self.names[0], 'outcome_unknown')
        self.assertEqual(self.store.audit_records(record_id=claim)[0]['status'], 'unknown')

    def test_pending_claim_without_spawn_time_waits_for_creation_and_preparation_bound(self):
        report = self.prepare_stopped()
        interval = cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN + cluster_recovery.PRE_SPAWN_TIMEOUT
        claim = self.pending_host_claim(self.names[0], interval + 1, spawn_delay=None)
        row = self.store.audit_records(record_id=claim)[0]
        created = datetime.datetime.fromisoformat(row['attempted_at'])
        # The backend may have died after SSH started but before recording it.
        # Neither the spawn-only wait nor the exact fallback boundary releases it.
        for elapsed in (cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN, interval - 1, interval):
            with self.subTest(elapsed=elapsed), \
                    mock.patch.object(cluster_recovery.datetime, 'datetime', wraps=datetime.datetime) as clock:
                clock.now.return_value = created + datetime.timedelta(seconds=elapsed)
                with self.assertRaisesRegex(ValueError, 'Wait'):
                    self.evidence(report, self.names[0], 'outcome_unknown')
            self.assertEqual(self.store.audit_records(record_id=claim)[0], row)
        with mock.patch.object(cluster_recovery.datetime, 'datetime', wraps=datetime.datetime) as clock, \
                self.host_run() as runner:
            clock.now.return_value = created + datetime.timedelta(seconds=interval, microseconds=1)
            with self.assertRaisesRegex(ValueError, 'pending host-command audit'):
                self.review(report, self.names[0])
            result = self.evidence(report, self.names[0], 'outcome_unknown')
            runner.assert_not_called()
        finished = self.store.audit_records(record_id=claim)[0]
        self.assertEqual(finished['status'], 'unknown')
        self.assertEqual(finished['outcome'], 'unknown')
        self.assertIs(finished['after']['acknowledged_outcome_unknown'], True)
        self.assertIn('may have run', finished['message'].lower())
        for field in ('id', 'attempted_at', 'target', 'statements', 'verified'):
            self.assertEqual(finished[field], row[field])
        self.assertFalse(result['inventory_complete'])
        session = cluster_recovery._registry(self.workspace).sessions[report['session']]
        node = session['nodes'][self.names[0]]
        self.assertIsNone(node['running'])
        self.assertIsNone(node['seqno'])

    def test_pending_claim_without_spawn_time_requires_valid_creation_time(self):
        report = self.prepare_stopped()
        claim = self.pending_host_claim(self.names[0], 86400, spawn_delay=None)
        future = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)).isoformat()
        for value in ('', 'not-a-time', '2026-01-01T00:00:00', future):
            with self.subTest(attempted_at=value):
                self.assertTrue(self.store.audit_complete(claim, {'attempted_at': value}))
                row = self.store.audit_records(record_id=claim)[0]
                with self.assertRaisesRegex(ValueError, 'Wait'):
                    self.evidence(report, self.names[0], 'outcome_unknown')
                self.assertEqual(self.store.audit_records(record_id=claim)[0], row)

    def test_pending_claim_with_invalid_spawn_time_never_ages_from_creation(self):
        report = self.prepare_stopped()
        claim = self.pending_host_claim(self.names[0], 86400)
        row = self.store.audit_records(record_id=claim)[0]
        future = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)).isoformat()
        earlier = (datetime.datetime.fromisoformat(row['attempted_at']) - datetime.timedelta(seconds=1)).isoformat()
        for value in ('', 'not-a-time', '2026-01-01T00:00:00', future, earlier, 123, {}):
            with self.subTest(spawned_at=value):
                target = dict(row['target'], spawned_at=value)
                self.assertTrue(self.store.audit_complete(claim, {'target': json.dumps(target)}))
                with self.assertRaises(ValueError):
                    self.evidence(report, self.names[0], 'outcome_unknown')
                self.assertEqual(self.store.audit_records(record_id=claim)[0]['status'], 'pending')

    def test_preparation_ceiling_refuses_a_delayed_final_spawn_guard(self):
        report = self.prepare_stopped()
        self.enable_runs()
        now = cluster_recovery.time.monotonic()
        clock = types.SimpleNamespace(monotonic=mock.Mock(return_value=now))
        def runner(*args, **kwargs):
            self.assertFalse(kwargs['cancel'].is_set())
            clock.monotonic.return_value = now + cluster_recovery.PRE_SPAWN_TIMEOUT + 1
            kwargs['cancel'].is_set()
            raise AssertionError('Expired preparation must refuse before spawning SSH.')
        with self.transport():
            review = self.review(report, self.names[0])
            with mock.patch.object(cluster_recovery, 'time', clock), \
                    self.host_run(side_effect=runner, spawned=False), \
                    self.assertRaisesRegex(ValueError, 'preparation timed out.*Nothing was run'):
                self.run_review(report, self.names[0], review)
        rows = [row for row in self.store.audit_records() if row['operation'] == cluster_recovery.OPERATION]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['status'], 'refused')
        self.assertNotIn('spawned_at', rows[0]['target'])
        self.assertFalse(self.store.audit_records(status='pending'))

    def test_runner_records_actual_spawn_time_and_preserves_claim_identity(self):
        report = self.prepare_stopped()
        self.enable_runs()
        creation = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=90)).isoformat()
        def runner(*args, **kwargs):
            rows = self.store.audit_records(status='pending')
            self.assertEqual(len(rows), 1)
            prior = rows[0]
            self.assertEqual(prior['attempted_at'], creation)
            self.assertNotIn('spawned_at', prior['target'])
            before = datetime.datetime.now(datetime.timezone.utc)
            kwargs['on_spawn']()
            after = datetime.datetime.now(datetime.timezone.utc)
            current = self.store.audit_records(record_id=prior['id'])[0]
            target = dict(current['target'])
            spawned_at = datetime.datetime.fromisoformat(target.pop('spawned_at'))
            self.assertLessEqual(before, spawned_at)
            self.assertLessEqual(spawned_at, after)
            self.assertEqual(target, prior['target'])
            self.assertIn('host_claim', target)
            self.assertEqual(current['status'], 'pending')
            self.assertEqual(current['attempted_at'], creation)
            return dict(exit_code=1, outcome='error', output='', truncated=False, reason=None)
        with self.transport():
            review = self.review(report, self.names[0])
            with mock.patch.object(dbops, '_now', return_value=creation), \
                    self.host_run(side_effect=runner, spawned=False):
                result = self.run_review(report, self.names[0], review)
        row = self.store.audit_records(record_id=result['audit_id'])[0]
        self.assertIn('spawned_at', row['target'])
        self.assertEqual(row['status'], 'error')

    def test_spawn_timestamp_write_failure_keeps_outcome_unknown(self):
        report = self.prepare_stopped()
        self.enable_runs()
        def runner(*args, **kwargs):
            with mock.patch.object(self.store, '_transaction', side_effect=OSError('audit unavailable')):
                kwargs['on_spawn']()
            raise AssertionError('A failed spawn record must stop result handling.')
        with self.transport():
            review = self.review(report, self.names[0])
            with self.host_run(side_effect=runner, spawned=False), \
                    self.assertRaises(cluster_recovery.RunOutcomeUnknown):
                self.run_review(report, self.names[0], review)
        rows = [row for row in self.store.audit_records() if row['operation'] == cluster_recovery.OPERATION]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['status'], 'unknown')
        self.assertNotIn('spawned_at', rows[0]['target'])

    def test_unknown_acknowledgement_is_atomic_when_one_matching_claim_is_too_young(self):
        report = self.prepare_stopped()
        old = self.pending_host_claim(self.names[0], cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN + 1)
        young = self.pending_host_claim(self.names[0], 10)
        before = copy.deepcopy(self.store.audit_records())
        with self.assertRaises(ValueError):
            self.evidence(report, self.names[0], 'outcome_unknown')
        self.assertEqual(self.store.audit_records(), before)
        self.assertEqual({row['id'] for row in self.store.audit_records(status='pending')}, {old, young})

    def test_server_error_number_matching_password_still_proves_running(self):
        self.store.save('profile', self.active, self.active['id'], password='1045', remember=True)
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            self.clients.failures[self.active['host']] = connector.ConnectorError(
                'ERROR 1045 (28000): Access denied for user')
            with self.host_run() as runner, self.assertRaisesRegex(ValueError,
                    'is running now[.] Nothing was run[.]'):
                self.run_review(report, self.names[0], review)
            runner.assert_not_called()
        node = cluster_recovery._registry(self.workspace).sessions[report['session']]['nodes'][self.names[0]]
        self.assertIs(node['running'], True)
        self.assertNotEqual(node['running_source'], 'attested')

    def test_runner_result_without_spawn_callback_cannot_supply_recovered_evidence(self):
        report = self.prepare_stopped()
        self.enable_runs()
        output = recovery_fixtures.recovery_log(recovery_fixtures.HISTORY + ':777')
        with self.transport():
            review = self.review(report, self.names[0])
            with self.host_run(return_value=dict(exit_code=0, outcome='ok', output=output,
                                                truncated=False, reason=None), spawned=False):
                with self.assertRaisesRegex(ValueError, 'SSH did not start'):
                    self.run_review(report, self.names[0], review)
        node = cluster_recovery._registry(self.workspace).sessions[report['session']]['nodes'][self.names[0]]
        self.assertNotEqual(node['source'], 'recovered')
        self.assertNotEqual(node['seqno'], 777)
        rows = [row for row in self.store.audit_records() if row['operation'] == cluster_recovery.OPERATION]
        self.assertEqual(rows[0]['status'], 'refused')
        self.assertFalse(self.store.audit_records(status='pending'))

    def test_unknown_acknowledgement_refuses_unusable_or_future_claim_time(self):
        report = self.prepare_stopped()
        claim = self.pending_host_claim(self.names[0], cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN + 1)
        future = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)).isoformat()
        for attempted_at in ('not-a-time', '', '2026-01-01T00:00:00', future):
            with self.subTest(attempted_at=attempted_at):
                connection = self.store._transaction()
                try:
                    connection.execute('UPDATE audit SET attempted_at = ? WHERE id = ?', (attempted_at, claim))
                    connection.execute('COMMIT')
                finally:
                    connection.close()
                with self.assertRaises(ValueError):
                    self.evidence(report, self.names[0], 'outcome_unknown')
                self.assertEqual(self.store.audit_records(record_id=claim)[0]['status'], 'pending')

    def test_unknown_acknowledgement_matches_original_claim_through_node_uuid(self):
        report = self.prepare_stopped()
        node = cluster_recovery._registry(self.workspace).sessions[report['session']]['nodes'][self.names[0]]
        attempted_at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
            seconds=cluster_recovery.RUN_TIMEOUT + cluster_recovery.PENDING_MARGIN + 1)).isoformat()
        audit = dbops.AuditTrail(self.store, cluster_recovery.OPERATION, 'ui', connection=self.request(self.active))
        with mock.patch.object(dbops, '_now', return_value=attempted_at):
            audit.attempt(['mariadbd --wsrep-recover'], target={
                'node': 'an-earlier-saved-route', 'gcomm_uuid': node['last_proved_gcomm_uuid'],
                'spawned_at': attempted_at})
        self.evidence(report, self.names[0], 'outcome_unknown')
        row = self.store.audit_records(record_id=audit.id)[0]
        self.assertEqual(row['status'], 'unknown')
        self.assertEqual(row['target']['node'], 'an-earlier-saved-route')
        self.assertEqual(row['after']['node'], self.names[0])

    def test_node_access_change_requires_durable_audit_before_mutation(self):
        saved = self.link(self.names[0])
        before = self.store.galera_node_effective(self.names[0])
        with mock.patch.object(self.store, 'audit_insert', side_effect=OSError('audit disk unavailable')):
            with self.assertRaises(OSError):
                self.request_api('node', dict(connection=self.connection, profile_id=self.names[0],
                    ssh_connection_id=saved['id'], sftp_state_dir='/data', sudo=True))
        self.assertEqual(self.store.galera_node_effective(self.names[0]), before)


    def test_overlong_effective_provider_directory_never_uses_safe_fallback_home(self):
        report = self.prepare_stopped()
        victim = self.names[1]
        host = victim + '.example'
        before = copy.deepcopy(self.store.galera_node_effective(victim))
        self.assertEqual(before['install']['state_dir'], '/srv/provider')
        self.clients.failures.pop(host)
        variables = self.answers[host]['variables']
        variables['wsrep_data_home_dir'] = '/srv/provider'
        variables['wsrep_provider_options'] = (
            'base_dir=/' + 'a' * 5000 + '; pc.ignore_quorum=FALSE; '
            'pc.ignore_sb=FALSE; pc.recovery=TRUE;')
        with self.transport():
            report = self.collect(report['session'])
        node = next(row for row in report['nodes'] if row['node'] == victim)
        self.assertEqual(node['sql'], 'invalid_identity')
        self.assertEqual(node['sql_reason'],
                         'This server answered, but its install facts could not be used.')
        self.assertIs(node['running'], True)
        self.assertEqual(self.store.galera_node_effective(victim), before)
        with self.assertRaises(ValueError):
            self.evidence(report, victim, 'stopped')
        self.assertFalse(any(row['id'] == 'recover' and row['runnable']
                             for row in self.command_rows(report, victim)))
        self.assertNotIn('/' + 'a' * 5000, json.dumps(report))

    def test_collect_and_install_save_succeed_without_touching_stale_remote_link(self):
        victim = self.names[1]
        ssh = self.link(victim, sudo=True)
        access = self.store.remote_access_get(victim)
        access = self.store.remote_access_save(
            victim, {'ssh_connection_id': ssh['id'], 'unit': 'mariadb.service'},
            expect_revision=access['revision'])
        # Edit the peer's endpoint so its shared remote_access link becomes stale.
        edited_host = victim + '-moved.example'
        self.answers[edited_host] = copy.deepcopy(self.answers[victim + '.example'])
        profile = self.store.get('profile', victim)
        self.store.save('profile', dict(profile, host=edited_host), victim,
                        password='test-password', remember=True)
        self.assertIsNone(self.store.remote_access_effective(victim))
        self.assertEqual(remote_service.base_report(self.store, victim)['state'], 'invalid_link')
        # First Collect: healthy edited node reads SQL (not invalid_identity),
        # saves Galera node without SSH, and leaves stale remote_access untouched.
        with self.transport():
            first = self.collect()
        row = next(item for item in first['nodes'] if item['node'] == victim)
        self.assertEqual(row['sql'], 'read')
        self.assertIsNone(row['ssh_connection_id'])
        self.assertEqual(row['ssh'], 'none')
        self.assertIs(row['sudo'], False)
        saved = self.store.galera_node_effective(victim)
        self.assertIsNotNone(saved)
        self.assertIsNone(saved['ssh_connection_id'])
        self.assertIs(saved['sudo'], False)
        self.assertEqual(self.store.remote_access_get(victim), access)
        self.assertIsNone(self.store.remote_access_effective(victim))
        self.assertEqual(remote_service.base_report(self.store, victim)['state'], 'invalid_link')
        # Second Collect copies ssh_connection_id=None from the effective node
        # and still leaves the stale remote_access row untouched.
        with self.transport():
            second = self.collect(first['session'])
        row2 = next(item for item in second['nodes'] if item['node'] == victim)
        self.assertEqual(row2['sql'], 'read')
        self.assertIsNone(row2['ssh_connection_id'])
        self.assertEqual(self.store.remote_access_get(victim), access)
        self.assertIsNone(self.store.remote_access_effective(victim))
        self.assertEqual(remote_service.base_report(self.store, victim)['state'], 'invalid_link')
        # Saving installation facts manually also succeeds without touching the stale link.
        updated = self.evidence(second, victim, 'install',
                                facts=recovery_fixtures.installation(os_user='otheruser'))
        row3 = next(item for item in updated['nodes'] if item['node'] == victim)
        self.assertEqual(row3['install']['os_user'], 'otheruser')
        self.assertIsNone(self.store.galera_node_effective(victim)['ssh_connection_id'])
        self.assertEqual(self.store.remote_access_get(victim), access)
        self.assertEqual(remote_service.base_report(self.store, victim)['state'], 'invalid_link')

    def test_clean_quit_marks_running_ssh_command_unknown_and_restart_reads_and_blocks_until_checked(self):
        report = self.prepare_stopped()
        self.enable_runs()
        started = threading.Event()
        finished = threading.Event()
        errors = []
        results = []

        def runner(*args, **kwargs):
            kwargs['on_spawn']()
            started.set()
            cancel = kwargs['cancel']
            deadline = time.monotonic() + 5.0
            while not cancel.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            return dict(exit_code=None, outcome='unknown', output='', truncated=False,
                        reason='SSH was cancelled; it may have run.')

        with self.transport():
            review = self.review(report, self.names[0])
            with self.host_run(side_effect=runner, spawned=False):
                def worker():
                    try:
                        results.append(self.run_review(report, self.names[0], review))
                    except BaseException as exc:
                        errors.append(exc)
                    finally:
                        finished.set()
                thread = threading.Thread(target=worker)
                thread.start()
                self.assertTrue(started.wait(5.0))
                cluster_recovery.shutdown(self.workspace)
                self.assertTrue(finished.wait(5.0))
                thread.join(5.0)
        self.assertFalse(errors, errors)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['outcome'], 'unknown')
        self.assertFalse(self.store.audit_records(status='pending'))
        rows = [row for row in self.store.audit_records() if row['operation'] == cluster_recovery.OPERATION]
        self.assertEqual(len(rows), 1)
        record = rows[0]
        self.assertEqual(record['status'], 'unknown')
        self.assertEqual(record['outcome'], 'unknown')
        self.assertIs(record['outcome_unknown'], True)
        self.assertIs(record['after']['interrupted_by_shutdown'], True)
        self.assertIs(record['after']['acknowledged_outcome_unknown'], False)
        self.assertIn('quit', record['message'].lower())
        self.assertIn('may have run', record['message'].lower())

        # Simulate a restart with a fresh workspace reading the same SQLite store.
        self.workspace = types.SimpleNamespace(store=self.store, token='restarted-token')
        with self.transport():
            restarted = self.collect()
        restarted_node = next(item for item in restarted['nodes'] if item['node'] == self.names[0])
        self.assertTrue(any('unknown' in text.lower() and 'quit' in text.lower()
                            for text in restarted_node['limits']), restarted_node['limits'])
        restarted = self.evidence(restarted, self.names[0], 'stopped')
        restarted = self.evidence(restarted, self.names[0], 'still_off')
        restarted = self.evidence(restarted, self.names[1], 'stopped')
        restarted = self.evidence(restarted, self.names[1], 'still_off')
        with self.transport(), self.host_run() as host_mock:
            # The unknown outcome blocks a new command on this node until the operator checks.
            with self.assertRaisesRegex(ValueError, 'unknown outcome'):
                self.review(restarted, self.names[0])
            # Other nodes are not blocked by this node's interrupted command.
            other_review = self.review(restarted, self.names[1])
            self.assertEqual(other_review['node'], self.names[1])
            # Operator confirms the check at once (no 960 s time limit wait).
            cleared = self.evidence(restarted, self.names[0], 'outcome_unknown')
            host_mock.assert_not_called()
        updated = self.store.audit_records(record_id=record['id'])[0]
        self.assertEqual(updated['status'], 'unknown')
        self.assertEqual(updated['outcome'], 'unknown')
        self.assertIs(updated['after']['interrupted_by_shutdown'], True)
        self.assertIs(updated['after']['acknowledged_outcome_unknown'], True)
        cleared_node = next(item for item in cleared['nodes'] if item['node'] == self.names[0])
        self.assertIsNone(cleared_node['running'])
        self.assertFalse(any('quit' in text.lower() for text in cleared_node['limits']))
        cleared = self.evidence(cleared, self.names[0], 'stopped')
        cleared = self.evidence(cleared, self.names[0], 'still_off')
        with self.transport():
            next_review = self.review(cleared, self.names[0])
        self.assertEqual(next_review['node'], self.names[0])

    def test_clean_quit_before_spawn_refuses_cleanly_and_blocks_later_runs_on_closing_workspace(self):
        report = self.prepare_stopped()
        self.enable_runs()
        with self.transport():
            review = self.review(report, self.names[0])
            def pre_spawn_runner(*args, **kwargs):
                cluster_recovery.shutdown(self.workspace, join_wait=0.05)
                self.assertTrue(kwargs['cancel'].is_set())
                return dict(exit_code=None, outcome='error', output='', truncated=False,
                            reason='Cancelled before SSH started; nothing was run.')
            with self.host_run(side_effect=pre_spawn_runner, spawned=False), \
                    self.assertRaisesRegex(ValueError, 'Nothing was run'):
                self.run_review(report, self.names[0], review)
        rows = [row for row in self.store.audit_records() if row['operation'] == cluster_recovery.OPERATION]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['status'], 'refused')
        self.assertFalse(self.store.audit_records(status='pending'))
        # A closed workspace refuses any subsequent run before spawning.
        with self.transport():
            fresh_review = self.review(report, self.names[0])
            with self.host_run() as host_mock, self.assertRaisesRegex(ValueError, 'closing'):
                self.run_review(report, self.names[0], fresh_review)
            host_mock.assert_not_called()

    def test_clean_quit_fallback_leaves_stuck_spawned_runner_pending_until_ssh_exit_confirmed(self):
        report = self.prepare_stopped()
        self.enable_runs()
        started = threading.Event()
        release = threading.Event()
        done = threading.Event()

        def stuck_runner(*args, **kwargs):
            kwargs['on_spawn']()
            started.set()
            release.wait(5.0)
            return dict(exit_code=None, outcome='unknown', output='', truncated=False,
                        reason='SSH was cancelled; it may have run.')

        with self.transport():
            review = self.review(report, self.names[0])
            with self.host_run(side_effect=stuck_runner, spawned=False):
                def worker():
                    try:
                        self.run_review(report, self.names[0], review)
                    except BaseException:
                        pass
                    finally:
                        done.set()
                thread = threading.Thread(target=worker)
                thread.start()
                self.assertTrue(started.wait(5.0))
                cluster_recovery.shutdown(self.workspace, join_wait=0.05)
                try:
                    # While the SSH client's exit has not been confirmed, the row
                    # MUST remain pending so a restart enforces the full time-limit wait.
                    pending = [row for row in self.store.audit_records(status='pending')
                               if row['operation'] == cluster_recovery.OPERATION]
                    self.assertEqual(len(pending), 1)
                    self.assertFalse([row for row in self.store.audit_records(status='unknown')
                                      if row['operation'] == cluster_recovery.OPERATION])
                finally:
                    release.set()
                    self.assertTrue(done.wait(5.0))
                    thread.join(5.0)
        # Once the runner finally exits cleanly, the worker records shutdown-unknown.
        persisted = self.store.audit_records(record_id=pending[0]['id'])[0]
        self.assertEqual(persisted['status'], 'unknown')
        self.assertIs(persisted['after']['interrupted_by_shutdown'], True)
        self.assertIs(persisted['after']['acknowledged_outcome_unknown'], False)

    def test_clean_quit_unknown_matches_node_across_restart_by_gcomm_uuid(self):
        report = self.prepare_stopped()
        node = cluster_recovery._registry(self.workspace).sessions[report['session']]['nodes'][self.names[0]]
        audit = dbops.AuditTrail(self.store, cluster_recovery.OPERATION, 'ui',
                                 connection=self.request(self.active))
        audit.attempt(['mariadbd --wsrep-recover'], target={
            'node': 'renamed-profile-before-quit', 'gcomm_uuid': node['last_proved_gcomm_uuid'],
            'spawned_at': cluster_recovery._now()})
        audit.complete('unknown', outcome='unknown',
                       message=cluster_recovery.SHUTDOWN_UNKNOWN_MESSAGE,
                       after={'interrupted_by_shutdown': True, 'acknowledged_outcome_unknown': False,
                              'shutdown_at': cluster_recovery._now(), 'node': 'renamed-profile-before-quit'})
        self.workspace = types.SimpleNamespace(store=self.store, token='restarted-uuid-token')
        with self.transport():
            restarted = self.collect()
        restarted_node = next(item for item in restarted['nodes'] if item['node'] == self.names[0])
        self.assertTrue(any('unknown' in text.lower() and 'quit' in text.lower()
                            for text in restarted_node['limits']), restarted_node['limits'])
        restarted = self.evidence(restarted, self.names[0], 'stopped')
        restarted = self.evidence(restarted, self.names[0], 'still_off')
        with self.transport():
            with self.assertRaisesRegex(ValueError, 'unknown outcome'):
                self.review(restarted, self.names[0])
        self.evidence(restarted, self.names[0], 'outcome_unknown')
        updated = self.store.audit_records(record_id=audit.id)[0]
        self.assertEqual(updated['status'], 'unknown')
        self.assertIs(updated['after']['acknowledged_outcome_unknown'], True)
        self.assertEqual(updated['target']['node'], 'renamed-profile-before-quit')
        self.assertEqual(updated['after']['node'], self.names[0])

    def test_shutdown_unknown_cannot_bypass_young_pending_claim_or_forged_pending_after(self):
        report = self.prepare_stopped()
        # Abuse case A: forging interrupted_by_shutdown in a still-pending row's after must never bypass wait.
        young = self.pending_host_claim(self.names[0], 10)
        self.assertTrue(self.store.audit_complete(young, {
            'after': json.dumps({'interrupted_by_shutdown': True, 'acknowledged_outcome_unknown': False})}))
        with self.assertRaisesRegex(ValueError, 'Wait'):
            self.evidence(report, self.names[0], 'outcome_unknown')
        self.assertEqual(self.store.audit_records(record_id=young)[0]['status'], 'pending')

        # Abuse case B: a legitimate shutdown-unknown row alongside a young pending row stays atomic.
        audit = dbops.AuditTrail(self.store, cluster_recovery.OPERATION, 'ui',
                                 connection=self.request(self.active))
        audit.attempt(['mariadbd --wsrep-recover'], target={'node': self.names[0]})
        audit.complete('unknown', outcome='unknown',
                       message='Outcome unknown: myflames quit while this host command was running over SSH.',
                       after={'interrupted_by_shutdown': True, 'acknowledged_outcome_unknown': False,
                              'shutdown_at': cluster_recovery._now()})
        before = copy.deepcopy(self.store.audit_records())
        with self.assertRaisesRegex(ValueError, 'Wait'):
            self.evidence(report, self.names[0], 'outcome_unknown')
        self.assertEqual(self.store.audit_records(), before)

    def test_workspace_server_close_shuts_down_cluster_recovery(self):
        import inspect
        source = inspect.getsource(ui.WorkspaceServer.server_close)
        self.assertIn('cluster_recovery.shutdown(self)', source)

    def test_clean_quit_during_final_check_after_claim_marks_proven_pre_spawn_refused(self):
        report = self.prepare_stopped()
        self.enable_runs()
        in_final_check = threading.Event()
        release = threading.Event()
        done = threading.Event()
        errors = []
        real_authority = cluster_recovery._authority
        calls = {'count': 0}

        def gated_authority(*args, **kwargs):
            calls['count'] += 1
            # Calls 1 and 2 precede _claim_attempt; call 3 is inside final_check() after _claim_attempt.
            if calls['count'] == 3:
                in_final_check.set()
                release.wait(5.0)
            return real_authority(*args, **kwargs)

        with self.transport():
            review = self.review(report, self.names[0])
            with mock.patch.object(cluster_recovery, '_authority', side_effect=gated_authority), \
                    self.host_run() as host_mock:
                def worker():
                    try:
                        self.run_review(report, self.names[0], review)
                    except BaseException as exc:
                        errors.append(exc)
                    finally:
                        done.set()
                thread = threading.Thread(target=worker)
                thread.start()
                self.assertTrue(in_final_check.wait(5.0))
                cluster_recovery.shutdown(self.workspace, join_wait=0.05)
                try:
                    # Before releasing the blocked thread, no pending row remains; proven pre-spawn is refused.
                    self.assertFalse(self.store.audit_records(status='pending'))
                    rows = [r for r in self.store.audit_records() if r['operation'] == cluster_recovery.OPERATION]
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]['status'], 'refused')
                finally:
                    release.set()
                    self.assertTrue(done.wait(5.0))
                    thread.join(5.0)
            host_mock.assert_not_called()
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertFalse(self.store.audit_records(status='pending'))
        rows = [r for r in self.store.audit_records() if r['operation'] == cluster_recovery.OPERATION]
        self.assertEqual(rows[0]['status'], 'refused')

    def test_clean_quit_between_popen_and_on_spawn_leaves_pending_until_ssh_exit_confirmed(self):
        report = self.prepare_stopped()
        self.enable_runs()
        in_host_before_on_spawn = threading.Event()
        release = threading.Event()
        done = threading.Event()
        errors = []

        def post_popen_pre_callback_runner(*args, **kwargs):
            # Simulates galera_host.run after Popen succeeded (galera_host.py:183)
            # and before on_spawn() ran (galera_host.py:191).
            in_host_before_on_spawn.set()
            release.wait(5.0)
            kwargs['on_spawn']()
            return dict(exit_code=None, outcome='unknown', output='', truncated=False,
                        reason='SSH cleanup could not be confirmed; it may have run.')

        with self.transport():
            review = self.review(report, self.names[0])
            with self.host_run(side_effect=post_popen_pre_callback_runner, spawned=False):
                def worker():
                    try:
                        self.run_review(report, self.names[0], review)
                    except BaseException as exc:
                        errors.append(exc)
                    finally:
                        done.set()
                thread = threading.Thread(target=worker)
                thread.start()
                self.assertTrue(in_host_before_on_spawn.wait(5.0))
                cluster_recovery.shutdown(self.workspace, join_wait=0.05)
                try:
                    # SSH exit is unconfirmed, so fallback leaves the audit row pending
                    # (never falsely marking it refused or shutdown-unknown).
                    pending = [r for r in self.store.audit_records(status='pending')
                               if r['operation'] == cluster_recovery.OPERATION]
                    self.assertEqual(len(pending), 1)
                finally:
                    release.set()
                    self.assertTrue(done.wait(5.0))
                    thread.join(5.0)
        # Because cleanup remained unconfirmed even on return, the row stays pending
        # so a restart enforces the full time-limit wait.
        persisted = self.store.audit_records(record_id=pending[0]['id'])[0]
        self.assertEqual(persisted['status'], 'pending')

    def test_clean_quit_racing_claim_attempt_leaves_no_pending_row(self):
        report = self.prepare_stopped()
        self.enable_runs()
        at_pending_check = threading.Event()
        release = threading.Event()
        done = threading.Event()
        errors = []
        real_pending = cluster_recovery._pending
        pending_calls = {'count': 0}

        def gated_pending(node, workspace, connection=None):
            pending_calls['count'] += 1
            # Call 2 is inside _claim_attempt's SQLite transaction, right before audit_insert.
            if connection is not None:
                at_pending_check.set()
                release.wait(5.0)
            return real_pending(node, workspace, connection)

        with self.transport():
            review = self.review(report, self.names[0])
            with mock.patch.object(cluster_recovery, '_pending', side_effect=gated_pending), \
                    self.host_run() as host_mock:
                def worker():
                    try:
                        self.run_review(report, self.names[0], review)
                    except BaseException as exc:
                        errors.append(exc)
                    finally:
                        done.set()
                thread = threading.Thread(target=worker)
                thread.start()
                self.assertTrue(at_pending_check.wait(5.0))
                cluster_recovery.shutdown(self.workspace, join_wait=0.05)
                release.set()
                self.assertTrue(done.wait(5.0))
                thread.join(5.0)
            host_mock.assert_not_called()
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertFalse(self.store.audit_records(status='pending'))

    def test_clean_quit_during_public_after_ssh_ok_never_returns_http_200_ok(self):
        report = self.prepare_stopped()
        self.enable_runs()
        in_public = threading.Event()
        release = threading.Event()
        done = threading.Event()
        results = []
        errors = []
        real_public = cluster_recovery._public

        def gated_public(*args, **kwargs):
            in_public.set()
            release.wait(5.0)
            return real_public(*args, **kwargs)

        with self.transport():
            review = self.review(report, self.names[0])
            with self.host_run(return_value=dict(
                    exit_code=0, outcome='ok', output='', truncated=False, reason=None)), \
                    mock.patch.object(cluster_recovery, '_public', side_effect=gated_public):
                def worker():
                    try:
                        results.append(self.run_review(report, self.names[0], review))
                    except BaseException as exc:
                        errors.append(exc)
                    finally:
                        done.set()
                thread = threading.Thread(target=worker)
                thread.start()
                self.assertTrue(in_public.wait(5.0))
                cluster_recovery.shutdown(self.workspace, join_wait=0.05)
                try:
                    self.assertFalse(self.store.audit_records(status='pending'))
                    unknowns = [r for r in self.store.audit_records(status='unknown')
                                if r['operation'] == cluster_recovery.OPERATION]
                    self.assertEqual(len(unknowns), 1)
                    self.assertIs(unknowns[0]['after']['interrupted_by_shutdown'], True)
                finally:
                    release.set()
                    self.assertTrue(done.wait(5.0))
                    thread.join(5.0)
        # Worker must disagree neither with DB nor return 200 ok after shutdown marked it unknown.
        self.assertEqual(results, [])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], cluster_recovery.RunOutcomeUnknown)
        persisted = self.store.audit_records(record_id=unknowns[0]['id'])[0]
        self.assertEqual(persisted['status'], 'unknown')
        self.assertIs(persisted['after']['interrupted_by_shutdown'], True)

    def test_shutdown_isolates_per_run_sqlite_error_so_later_runs_and_server_close_continue(self):
        import sqlite3
        audit1 = dbops.AuditTrail(self.store, cluster_recovery.OPERATION, 'ui',
                                  connection=self.request(self.active))
        audit1.attempt(['mariadbd --wsrep-recover'], target={'node': self.names[0]})
        audit2 = dbops.AuditTrail(self.store, cluster_recovery.OPERATION, 'ui',
                                  connection=self.request(self.active))
        audit2.attempt(['mariadbd --wsrep-recover'], target={'node': self.names[1]})
        bad_store = mock.Mock()
        bad_store._transaction.side_effect = sqlite3.OperationalError('database is locked')
        audit1.store = bad_store
        blocker = threading.Event()
        t1 = threading.Thread(target=lambda: blocker.wait(5.0), daemon=True)
        t2 = threading.Thread(target=lambda: blocker.wait(5.0), daemon=True)
        t1.start()
        t2.start()
        run1 = {'session': 's1', 'event': threading.Event(), 'shutdown': threading.Event(),
                'workspace': self.workspace, 'thread': t1, 'lock': threading.Lock(),
                'audit': audit1, 'command': 'mariadbd --wsrep-recover',
                'may_spawn': True, 'spawned': True, 'ssh_exited': True, 'shutdown_outcome': None, 'node': self.names[0]}
        run2 = {'session': 's2', 'event': threading.Event(), 'shutdown': threading.Event(),
                'workspace': self.workspace, 'thread': t2, 'lock': threading.Lock(),
                'audit': audit2, 'command': 'mariadbd --wsrep-recover',
                'may_spawn': True, 'spawned': True, 'ssh_exited': True, 'shutdown_outcome': None, 'node': self.names[1]}
        key1 = ('test-isolation-1', self.names[0])
        key2 = ('test-isolation-2', self.names[1])
        with cluster_recovery._RUN_LOCK:
            cluster_recovery._RUNS[key1] = run1
            cluster_recovery._RUNS[key2] = run2
        try:
            # Must not raise despite run1's SQLite error, and must still finalize run2.
            cluster_recovery.shutdown(self.workspace, join_wait=0.01)
            self.assertFalse(audit1.finished)
            self.assertTrue(audit2.finished)
            rec2 = self.store.audit_records(record_id=audit2.id)[0]
            self.assertEqual(rec2['status'], 'unknown')
            self.assertIs(rec2['after']['interrupted_by_shutdown'], True)
        finally:
            blocker.set()
            t1.join(5.0)
            t2.join(5.0)
            with cluster_recovery._RUN_LOCK:
                cluster_recovery._RUNS.pop(key1, None)
                cluster_recovery._RUNS.pop(key2, None)

    def test_shutdown_fallback_bounds_sqlite_busy_wait(self):
        import sqlite3
        audit = dbops.AuditTrail(self.store, cluster_recovery.OPERATION, 'ui',
                                 connection=self.request(self.active))
        audit.attempt(['mariadbd --wsrep-recover'], target={'node': self.names[0]})
        blocker = threading.Event()
        thread = threading.Thread(target=lambda: blocker.wait(5.0), daemon=True)
        thread.start()
        run = {'session': 's-lock', 'event': threading.Event(), 'shutdown': threading.Event(),
               'workspace': self.workspace, 'thread': thread, 'lock': threading.Lock(),
               'audit': audit, 'command': 'mariadbd --wsrep-recover',
               'may_spawn': True, 'spawned': True, 'ssh_exited': True,
               'shutdown_outcome': None, 'node': self.names[0]}
        key = ('test-sqlite-bound', self.names[0])
        locker = sqlite3.connect(str(self.store.path), isolation_level=None)
        try:
            locker.execute('BEGIN EXCLUSIVE')
            with cluster_recovery._RUN_LOCK:
                cluster_recovery._RUNS[key] = run
            started = time.monotonic()
            with mock.patch.object(cluster_recovery, 'SHUTDOWN_SQLITE_TIMEOUT', 0.15):
                cluster_recovery.shutdown(self.workspace, join_wait=0.01)
            elapsed = time.monotonic() - started
            # Must fail fast under the bounded shutdown timeout, well under the 10 s default.
            self.assertLess(elapsed, 2.0)
            self.assertFalse(audit.finished)
        finally:
            try:
                locker.execute('ROLLBACK')
            finally:
                locker.close()
            blocker.set()
            thread.join(5.0)
            with cluster_recovery._RUN_LOCK:
                cluster_recovery._RUNS.pop(key, None)

    def test_public_report_deduplicates_node_limits_needs_and_plan_reasons(self):
        self.answers[self.names[0] + '.example']['status']['wsrep_cluster_status'] = 'Primary'
        self.clients.failures[self.names[1] + '.example'] = connector.ConnectorError('Connection refused')
        self.clients.failures[self.names[2] + '.example'] = connector.ConnectorError('Connection refused')
        with self.transport():
            report = self.collect()
        self.assertEqual(report['plan']['decision'], 'refuse')
        self.assertEqual(len(report['plan']['reasons']), len(set(report['plan']['reasons'])))
        for reason in report['plan']['reasons']:
            self.assertLessEqual(reason.count('pc.ignore_sb'), 1, reason)
            self.assertLessEqual(reason.count('pc.ignore_quorum'), 1, reason)
        for node in report['nodes']:
            self.assertEqual(len(node['limits']), len(set(node['limits'])), node['limits'])
            self.assertEqual(len(node['needs']), len(set(node['needs'])), node['needs'])
            self.assertTrue(set(node['limits']).isdisjoint(set(node['needs'])), (node['limits'], node['needs']))
            for need in node['needs']:
                self.assertNotIn(need, node['why'], (node['name'], need, node['why']))


class OverrideCheckContractTest(unittest.TestCase):
    """The recovery transport calls sftp's real helper signature and shape."""

    def test_real_helper_signature_and_return_shape(self):
        import inspect
        from myflames import sftp as real_sftp
        params = list(inspect.signature(real_sftp.session_overrides_ok).parameters)
        self.assertEqual(params[:2], ['binary', 'record'])
        source = inspect.getsource(cluster_recovery)
        self.assertIn('override_check(binary, record)', source)


class UnpinnedKeywordCheckTest(unittest.TestCase):
    """Pinnable host-key keywords are judged on the pinned read only."""

    def test_unpinned_read_checks_only_unpinnable_keywords(self):
        import inspect
        source = inspect.getsource(cluster_recovery._transport_trust)
        self.assertIn('check_keywords(one, pinned=False)', source)
        self.assertEqual(source.count('check_keywords('), 3)
