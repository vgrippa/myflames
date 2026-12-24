"""Authenticated Remote management endpoints with local metadata and fake I/O.

The store, consent checks, command validator, policy and audit are real. Only
SQL and SSH/SFTP transport seams are replayed; no server or service is started.
"""
from email.message import Message
import json
import os
from pathlib import Path
import tempfile
import threading
import types
import unittest
from unittest import mock

from myflames import connector, galera_host, read_cancel, remote_service, secret_store, sftp, ssh_connections, ui
from myflames.workspace_store import ENDPOINT_FIELDS, WorkspaceStore


SHOW = ('Id=mysql.service\nLoadState=loaded\nActiveState=active\nSubState=running\n'
        'MainPID=123\nExecMainStartTimestamp=@1700000000\nFragmentPath=/usr/lib/systemd/system/mysql.service\n'
        'NRestarts=0\nTimeoutStopUSec=90s\nTimeoutStartUSec=90s\n')
SUDO_OK = ('Sudoers entry: /etc/sudoers.d/operator\n'
           '    RunAsUsers: root\n'
           '    Options: !authenticate\n'
           '    Commands:\n'
           '\t/usr/bin/systemctl restart mysql.service\n'
           '    Matched: /usr/bin/systemctl restart mysql.service\n')


# Thread handshakes: an Event wait returns as soon as the other side sets it, so a
# long limit costs nothing when the machine is fast and keeps a loaded CI runner
# from failing the handshake itself.
_HANDSHAKE_S = 30.0
_JOIN_S = 60.0


class DatabaseTransport(object):
    def __init__(self, owner, options):
        self.owner, self.options, self.closed = owner, dict(options), False
        owner.databases.append(self)

    def __enter__(self):
        guard = getattr(self, '_login_guard', None)
        if guard is not None:
            guard()
        return self

    def __exit__(self, *unused):
        self.closed = True

    def query_rows(self, sql):
        guard = getattr(self, '_login_guard', None)
        if guard is not None:
            guard()
        self.owner.sql.append((self.options['host'], sql))
        if sql == remote_service.SQL_IDENTITY:
            return [['/run/mysqld/mysqld.pid', 'db.example', '1700000100', '8.4.7']]
        if sql == remote_service.SQL_UPTIME:
            return [['Uptime', '100']]
        if sql == remote_service.SQL_MAIN_PID:
            if isinstance(self.owner.main_pid_rows, Exception):
                raise self.owner.main_pid_rows
            return self.owner.main_pid_rows
        raise AssertionError('Unexpected SQL: ' + sql)


class FileTransport(object):
    def __init__(self, owner, kwargs):
        self.owner, self.kwargs, self.closed = owner, dict(kwargs), False
        owner.files.append(self)

    def __enter__(self):
        self.kwargs['before_login']()
        if self.owner.sftp_error is not None:
            raise self.owner.sftp_error
        return self

    def __exit__(self, *unused):
        self.closed = True

    def read_small(self, path, limit=65536):
        self.owner.file_reads.append((path, limit))
        if path in self.owner.read_errors:
            raise self.owner.read_errors[path]
        data = {'/run/mysqld/mysqld.pid': b'123\n', '/etc/hostname': b'DB\n'}[path]
        if len(data) > limit:
            raise sftp.SftpError('The remote file exceeds its limit.', reason='too_large')
        return data


class RemoteAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myflames-remote-api-')
        self.addCleanup(self.temp.cleanup)
        environment = mock.patch.dict(os.environ, HOME=self.temp.name, USERPROFILE=self.temp.name,
                                      MYFLAMES_SECRET_BACKEND='vault')
        environment.start()
        self.addCleanup(environment.stop)
        self.store = WorkspaceStore(Path(self.temp.name) / 'private' / 'workspace.sqlite3')
        self.workspace = types.SimpleNamespace(store=self.store, origin='http://127.0.0.1:12345',
                                              token='remote-test-token', cookie_name='session',
                                              session_secret='remote-test-session')
        self.databases, self.sql, self.commands, self.files, self.file_reads = [], [], [], [], []
        self.show_output, self.show_code = SHOW, 0
        self.sudo_output, self.sudo_code = SUDO_OK, 0
        self.sudo_listing_output, self.sudo_listing_code = None, 0
        self.sudo_expected_unit = 'mysql.service'
        self.main_pid_rows = [['123']]
        self.read_errors = {}
        self.host_error, self.sftp_error = None, None
        for patcher in (
                mock.patch.object(connector, 'MySQLConnection', side_effect=lambda **options: DatabaseTransport(self, options)),
                mock.patch.object(galera_host, 'run', side_effect=self.run_host),
                mock.patch.object(sftp, 'SftpSession', side_effect=lambda **kwargs: FileTransport(self, kwargs))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.profile = self.save_profile('p1')
        self.ssh = ssh_connections.save(self.store, {'connection': {
            'name': 'Database host', 'host': 'ssh.example', 'user': 'operator', 'auth': 'agent'}})['connection']

    def save_profile(self, key, **changes):
        value = dict(name=key, host=key + '.example', user='reader', port=3306)
        value.update(changes)
        return self.store.save('profile', value, key)

    @staticmethod
    def connection(profile):
        return dict({key: profile.get(key) for key in ENDPOINT_FIELDS}, profile_id=profile['id'])

    def link(self, profile_id='p1', unit='mysql.service'):
        return self.store.remote_access_save(profile_id, {'ssh_connection_id': self.ssh['id'], 'unit': unit})

    def run_host(self, argv, record, secret, timeout_s, **kwargs):
        self.assertIs(kwargs.get('read_only'), True)
        galera_host._command(argv, read_only=True)
        self.assertEqual(timeout_s, 20)
        self.assertEqual(kwargs['cap'], 65536)
        self.assertTrue(kwargs.get('host_key_alias'))
        if kwargs.get('before_login'):
            kwargs['before_login']()
        self.commands.append((list(argv), dict(record), secret))
        if self.host_error is not None:
            raise self.host_error
        if argv[0] == 'systemctl':
            code, output = self.show_code, self.show_output
        elif argv == ['sudo', '-n', '-l', '-l']:
            code, output = self.sudo_listing_code, self.sudo_listing_output or ''
        else:
            self.assertEqual(len(argv), 8)
            self.assertEqual(argv[:6], ['sudo', '-n', '-l', '-l', '--', 'systemctl'])
            self.assertIn(argv[6], remote_service.SERVICE_VERBS)
            self.assertEqual(argv[7], self.sudo_expected_unit)
            code = self.sudo_code
            output = (self.sudo_output.replace('systemctl restart ', 'systemctl %s ' % argv[6])
                      if self.sudo_output == SUDO_OK else self.sudo_output)
        return {'exit_code': code, 'output': output, 'truncated': False,
                'outcome': 'ok' if code == 0 else 'error', 'reason': None}

    def request(self, path, payload, overrides=None):
        """Exercise real handler authentication and dispatch without a socket."""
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
        # No connection attribute means the cancellable read adapter is not
        # needed. Body decoding, auth, route allowlist and exceptions stay real.
        handler._read_body = lambda size: raw
        replies = []
        handler._send = lambda status, body: replies.append((status, body))
        handler.do_POST()
        self.assertEqual(len(replies), 1)
        return replies[0]

    def endpoint_payloads(self):
        payloads = {
            '/api/remote/access/list': {},
            '/api/remote/access/get': {'profile_id': 'p1'},
            '/api/remote/access/save': {'profile_id': 'p1', 'ssh_connection_id': self.ssh['id'],
                                        'unit': None, 'expect_revision': None},
            '/api/remote/access/delete': {'profile_id': 'p1', 'expect_revision': None},
            '/api/remote/service': {'connection': self.connection(self.profile)},
            '/api/remote/check': {'profile_id': 'p1'}}
        # A new remote path must be added here, so it cannot skip the authentication test.
        self.assertEqual(tuple(sorted(payloads)), tuple(sorted(remote_service.PATHS)))
        return payloads

    def test_every_remote_endpoint_requires_workspace_authentication(self):
        payloads = self.endpoint_payloads()
        for path, payload in payloads.items():
            for override in ({'Host': 'evil.test'}, {'Origin': 'https://evil.test'}, {'Origin': ''},
                             {'Cookie': ''}, {'X-Myflames-Token': 'wrong'}):
                with self.subTest(path=path, override=override):
                    self.assertEqual(self.request(path, payload, override)[0], 403)
            self.assertEqual(self.request(path, payload, {'Content-Type': 'text/plain'})[0], 415)
        self.assertEqual(self.databases, [])
        self.assertEqual(self.commands, [])
        self.assertIsNone(self.store.remote_access_get('p1'))

    def test_exact_outer_key_allowlists_refuse_missing_and_extra_fields(self):
        payloads = self.endpoint_payloads()
        for path, payload in payloads.items():
            for key in ('command', 'argv', 'sudo', 'unit_override', 'units', 'unknown'):
                with self.subTest(path=path, extra=key):
                    self.assertEqual(self.request(path, dict(payload, **{key: 'client-controlled'}))[0], 400)
            for key in payload:
                incomplete = dict(payload)
                del incomplete[key]
                with self.subTest(path=path, missing=key):
                    self.assertEqual(self.request(path, incomplete)[0], 400)
        self.assertEqual(self.commands, [])
        self.assertEqual(self.databases, [])
        self.assertIsNone(self.store.remote_access_get('p1'))

    def test_get_returns_secret_free_access_and_host_suggestions_without_logins(self):
        same_host = ssh_connections.save(self.store, {'connection': {
            'name': 'Suggested', 'host': 'P1.EXAMPLE', 'user': 'operator', 'auth': 'agent'}})['connection']
        with mock.patch.object(secret_store, 'get_secret') as secrets:
            status, result = self.request('/api/remote/access/get', {'profile_id': 'p1'})
            self.assertEqual(status, 200)
            self.assertIsNone(result['access'])
            self.assertEqual(result['suggestions'], [{'ssh_connection_id': same_host['id'],
                                                      'name': 'Suggested', 'reason': 'same_host'}])
            self.assertIsNone(self.store.remote_access_get('p1'))
            link = self.link()
            status, result = self.request('/api/remote/access/get', {'profile_id': 'p1'})
            self.assertEqual(status, 200)
            self.assertEqual(result['access'], {'profile_id': 'p1', 'ssh_connection_id': self.ssh['id'],
                                                'ssh_name': 'Database host', 'unit': 'mysql.service',
                                                'revision': link['revision'], 'valid': True,
                                                'stale_reason': None})
            secrets.assert_not_called()
        self.assertEqual(self.databases, [])
        self.assertEqual(self.commands, [])
        self.assertEqual(self.files, [])

    def test_loopback_tunnel_suggestion_uses_tunnel_host_only_for_loopback_database(self):
        profile = self.save_profile('tunnel', host='127.0.0.1', ssh_host='BASTION.EXAMPLE', ssh_user='jump')
        host = ssh_connections.save(self.store, {'connection': {
            'name': 'Tunnel host', 'host': 'bastion.example', 'user': 'operator', 'auth': 'agent'}})['connection']
        status, result = self.request('/api/remote/access/get', {'profile_id': profile['id']})
        self.assertEqual(status, 200)
        self.assertEqual(result['suggestions'], [{'ssh_connection_id': host['id'], 'name': 'Tunnel host',
                                                  'reason': 'tunnel_host'}])
        self.save_profile('tunnel', host='database.example', ssh_host='bastion.example', ssh_user='jump')
        self.assertEqual(self.request('/api/remote/access/get', {'profile_id': profile['id']})[1]['suggestions'], [])
        self.assertEqual(self.commands, [])
        self.assertEqual(self.databases, [])

    def test_read_only_connection_can_save_read_and_delete_link_with_metadata_audit(self):
        profile = self.save_profile('p1', read_only=True)
        payload = {'profile_id': 'p1', 'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service',
                   'expect_revision': None}
        status, result = self.request('/api/remote/access/save', payload)
        self.assertEqual(status, 200)
        access = result['access']
        self.assertTrue(access['valid'])
        audit = self.store.audit_records()[0]
        self.assertEqual(audit['operation'], 'remote_access')
        self.assertEqual(audit['status'], 'ok')
        self.assertEqual(audit['statements'], [])
        self.assertEqual(audit['target']['profile_id'], 'p1')
        self.assertEqual(audit['target']['ssh_connection_id'], self.ssh['id'])
        self.assertEqual(audit['target']['unit'], 'mysql.service')
        status, report = self.request('/api/remote/service', {'connection': self.connection(profile)})
        self.assertEqual(status, 200)
        self.assertEqual(report['state'], 'ready')
        self.assertEqual(report['proof']['status'], 'proved')
        self.assertEqual(report['sudo']['status'], 'ok')
        self.assertEqual(len(self.store.audit_records()), 1, 'Host reads must not add audit writes.')
        status, result = self.request('/api/remote/access/delete', {'profile_id': 'p1',
                                                                   'expect_revision': access['revision']})
        self.assertEqual((status, result), (200, {'deleted': True}))
        audits = self.store.audit_records()
        self.assertEqual(len(audits), 2)
        self.assertTrue(all(row['operation'] == 'remote_access' and row['status'] == 'ok' for row in audits))
        self.assertIsNone(self.store.remote_access_get('p1'))
        self.assertTrue(all(database.closed for database in self.databases))
        self.assertTrue(all(files.closed for files in self.files))

    def test_save_and_delete_revision_conflicts_answer_409_without_changing_link(self):
        link = self.link()
        save = {'profile_id': 'p1', 'ssh_connection_id': self.ssh['id'], 'unit': 'mariadb.service',
                'expect_revision': None}
        for path, payload in (('/api/remote/access/save', save),
                              ('/api/remote/access/delete', {'profile_id': 'p1', 'expect_revision': None})):
            with self.subTest(path=path):
                status, result = self.request(path, payload)
                self.assertEqual(status, 409)
                self.assertEqual(set(result), {'error', 'code'})
                self.assertEqual(result['code'], 'revision_changed')
                self.assertEqual(self.store.remote_access_get('p1'), link)
        self.assertEqual(self.databases, [])
        self.assertEqual(self.commands, [])

    def test_no_link_and_invalid_link_preflight_never_opens_sql_or_ssh(self):
        with mock.patch.object(secret_store, 'get_secret') as secrets:
            for path, payload in (('/api/remote/service', {'connection': self.connection(self.profile)}),
                                  ('/api/remote/check', {'profile_id': 'p1'})):
                status, report = self.request(path, payload)
                self.assertEqual(status, 200)
                self.assertEqual(report['state'], 'no_link')
                self.assertIsNone(report['ssh'])
            self.link()
            profile = self.save_profile('p1', host='changed.example')
            for path, payload in (('/api/remote/service', {'connection': self.connection(profile)}),
                                  ('/api/remote/check', {'profile_id': 'p1'})):
                status, report = self.request(path, payload)
                self.assertEqual(status, 200)
                self.assertEqual(report['state'], 'invalid_link')
            secrets.assert_not_called()
        self.assertEqual(self.databases, [])
        self.assertEqual(self.commands, [])
        self.assertEqual(self.files, [])
        self.assertFalse(self.request('/api/remote/access/get', {'profile_id': 'p1'})[1]['access']['valid'])

    def test_saved_form_check_opens_that_profiles_sql_exactly_once(self):
        self.profile = self.store.save('profile', dict(name='p1', host='p1.example', port=3306, user='reader'),
                                       'p1', password='saved-sql-password', remember=True)
        self.link()
        other = self.save_profile('other')
        self.link(other['id'])
        status, report = self.request('/api/remote/check', {'profile_id': 'p1'})
        self.assertEqual(status, 200)
        self.assertEqual(report['profile_id'], 'p1')
        self.assertEqual(report['state'], 'ready')
        self.assertEqual(len(self.databases), 1)
        self.assertEqual(self.databases[0].options['host'], 'p1.example')
        self.assertEqual(self.databases[0].options['password'], 'saved-sql-password')
        self.assertEqual([sql for host, sql in self.sql],
                         [remote_service.SQL_IDENTITY, remote_service.SQL_UPTIME, remote_service.SQL_MAIN_PID])
        self.assertNotIn('saved-sql-password', json.dumps(report))
        # When performance_schema provides the PID, the pid file is not read.
        self.assertEqual(self.file_reads, [('/etc/hostname', 255)])
        self.assertEqual([check['id'] for check in report['proof']['checks']], ['pid', 'start_time', 'hostname'])
        self.assertIn('performance_schema', report['proof']['checks'][0]['detail'])
        self.assertTrue(self.databases[0].closed)

    def test_server_picker_topology_member_reads_selected_member_only(self):
        first = self.save_profile('p1', group='G')
        selected = self.save_profile('p2', group='G')
        self.link(first['id'])
        self.link(selected['id'])
        connection = dict(self.connection(selected), group_name='G')
        status, report = self.request('/api/remote/service', {'connection': connection})
        self.assertEqual(status, 200)
        self.assertEqual(report['profile_id'], selected['id'])
        self.assertEqual(report['state'], 'ready')
        self.assertEqual([database.options['host'] for database in self.databases], ['p2.example'])
        self.assertTrue(all(host == 'p2.example' for host, sql in self.sql))

    def test_topology_member_outside_requested_group_refuses_before_any_transport(self):
        profile = self.save_profile('p1', group='G')
        self.link()
        connection = dict(self.connection(profile), group_name='other')
        status, result = self.request('/api/remote/service', {'connection': connection})
        self.assertEqual(status, 400)
        self.assertIn('This saved connection is outside the current topology.', result['error'])
        self.assertEqual(self.databases, [])
        self.assertEqual(self.commands, [])

    def test_classified_ssh_errors_are_report_states_with_existing_sentences(self):
        self.link()
        cases = (
            ('Host key verification failed.', 'not a trusted host yet', 'unknown'),
            ('REMOTE HOST IDENTIFICATION HAS CHANGED!', 'different host key from the trusted one', 'changed'),
            ('Permission denied (publickey).', 'SSH sign-in failed', 'unknown'),
            ('', 'was lost', 'unknown'))
        for output, sentence, key in cases:
            with self.subTest(output=output):
                self.show_code, self.show_output = 255, output
                status, report = self.request('/api/remote/service', {'connection': self.connection(self.profile)})
                self.assertEqual(status, 200)
                self.assertEqual(report['state'], 'ssh_error')
                self.assertIn(sentence, report['reason'])
                self.assertEqual(report['ssh']['host_key'], key)
        self.host_error = sftp.SftpSshMissing('ssh was not found. Install the OpenSSH client and try again.')
        status, report = self.request('/api/remote/check', {'profile_id': 'p1'})
        self.assertEqual(status, 200)
        self.assertEqual(report['state'], 'ssh_error')
        self.assertEqual(report['reason'], str(self.host_error))

    def test_sftp_classified_transport_failures_keep_classified_sentence(self):
        self.link()
        for error in (sftp.SftpHostKeyUnknown('ssh.example is not a trusted host yet.'),
                      sftp.SftpHostKeyChanged('ssh.example has a different host key from the trusted one.'),
                      sftp.SftpAuthError('SSH sign-in failed for ssh.example: the server did not accept your keys or agent.'),
                      sftp.SftpSshMissing('ssh was not found. Install the OpenSSH client and try again.'),
                      sftp.SftpError('The SSH connection to ssh.example was lost.')):
            with self.subTest(reason=getattr(error, 'reason', None)):
                self.sftp_error = error
                status, report = self.request('/api/remote/check', {'profile_id': 'p1'})
                self.assertEqual(status, 200)
                self.assertEqual(report['state'], 'ssh_error')
                self.assertEqual(report['reason'], str(error))

    def test_sftp_mid_read_io_error_aborts_to_ssh_error_while_permission_stays_ready(self):
        self.link()
        self.main_pid_rows = []
        self.read_errors = {'/run/mysqld/mysqld.pid': sftp.SftpError('permission denied', code=3, reason='permission')}
        status, report = self.request('/api/remote/check', {'profile_id': 'p1'})
        self.assertEqual(status, 200)
        self.assertEqual(report['state'], 'ready')
        self.assertEqual(report['proof']['status'], 'warning')
        self.assertEqual(report['proof']['detail'],
                         'Enable performance_schema, or add operator to the group that can read /run/mysqld/mysqld.pid.')
        self.read_errors = {'/run/mysqld/mysqld.pid': sftp.SftpError('The SFTP server did not finish the file read.', reason='io')}
        status, report = self.request('/api/remote/check', {'profile_id': 'p1'})
        self.assertEqual(status, 200)
        self.assertEqual(report['state'], 'ssh_error')
        self.assertIn('did not finish', report['reason'])

    def test_saved_alias_uses_canonical_unit_for_report_sudo_and_sudoers_line(self):
        self.link(unit='mysql.service')
        self.sudo_expected_unit = 'mariadb.service'
        self.show_output = SHOW.replace('Id=mysql.service', 'Id=mariadb.service')
        self.sudo_code, self.sudo_output = 1, 'sudo: a password is required\n'
        status, report = self.request('/api/remote/service', {'connection': self.connection(self.profile)})
        self.assertEqual(status, 200)
        self.assertEqual(report['state'], 'ready')
        self.assertEqual(report['unit'], 'mariadb.service')
        self.assertEqual(report['service']['unit'], 'mariadb.service')
        self.assertEqual(report['units'], [{'unit': 'mariadb.service', 'load_state': 'loaded', 'active_state': 'active'}])
        self.assertEqual(report['sudo']['status'], 'denied')
        self.assertEqual(report['sudo']['detail'],
                         'operator cannot run systemctl restart mariadb.service through sudo without a password on this host.')
        self.assertEqual(
            report['sudo']['sudoers_line'],
            'operator ALL=(root) NOPASSWD: /usr/bin/systemctl restart mariadb.service, '
            '/usr/bin/systemctl start mariadb.service, /usr/bin/systemctl stop mariadb.service, '
            '/usr/bin/systemctl start --no-block mariadb.service')

    def test_not_systemd_is_a_report_and_runs_no_sudo_or_file_reads(self):
        self.link()
        for code, output in ((127, 'systemctl: command not found'),
                             (1, 'System has not been booted with systemd as init system (PID 1). Can\'t operate.'),
                             (1, 'Failed to connect to bus: Host is down')):
            with self.subTest(output=output):
                self.show_code, self.show_output = code, output
                self.commands[:] = []
                status, report = self.request('/api/remote/service', {'connection': self.connection(self.profile)})
                self.assertEqual(status, 200)
                self.assertEqual(report['state'], 'not_systemd')
                self.assertIs(report['systemd'], False)
                self.assertEqual(len(self.commands), 1)
                self.assertEqual(self.commands[0][0][0:2], ['systemctl', 'show'])
        self.assertEqual(self.files, [])

    def test_malicious_service_units_are_refused_at_save_and_never_run(self):
        for unit in ('mysql.service; rm -rf /', '-H', '--now', r'a\x2db.service', 'a' * 201 + '.service'):
            with self.subTest(unit=unit):
                payload = {'profile_id': 'p1', 'ssh_connection_id': self.ssh['id'], 'unit': unit,
                           'expect_revision': None}
                status, result = self.request('/api/remote/access/save', payload)
                self.assertEqual(status, 400)
                self.assertIsNone(self.store.remote_access_get('p1'))
        self.assertEqual(self.commands, [])
        self.assertEqual(self.databases, [])

    def test_paths_are_allowed_reads_and_absent_workspace_is_refused(self):
        for path in remote_service.PATHS:
            self.assertNotIn(path, ui._WRITE_PATHS)
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'running workspace'):
                ui.api_response(path, {}, workspace=None)
        self.assertIn('/api/remote/service', ui._CANCELLABLE_READ_PATHS)
        self.assertIn('/api/remote/check', ui._CANCELLABLE_READ_PATHS)
        self.assertNotIn('/api/remote/service', ui._SERVER_VIEW_PATHS)
        self.assertNotIn('/api/remote/service', ui._CONNECTION_PATHS)

    def test_cancelled_remote_api_read_raises_cancelled_read_before_and_during_ssh(self):
        self.link()
        for path, payload in (('/api/remote/service', {'connection': self.connection(self.profile)}),
                              ('/api/remote/check', {'profile_id': 'p1'})):
            cancel = threading.Event()
            with self.subTest(phase='before', path=path), read_cancel.scope(cancel):
                cancel.set()
                with self.assertRaises(read_cancel.CancelledRead):
                    ui.api_response(path, payload, workspace=self.workspace)
        self.assertEqual(self.databases, [])
        self.assertEqual(self.commands, [])

        # Cancel while SSH is blocked waiting on the request cancel event.
        cancel = threading.Event()
        started = threading.Event()

        def slow_run(argv, record, secret, timeout_s, **kwargs):
            event = kwargs.get('cancel')
            self.assertIs(event, cancel)
            started.set()
            self.assertTrue(event.wait(_HANDSHAKE_S), 'cancel event was never signalled')
            return {'exit_code': None, 'output': '', 'truncated': False,
                    'outcome': 'unknown', 'reason': 'SSH was cancelled; it may have run.'}

        thread = threading.Thread(target=lambda: started.wait(_HANDSHAKE_S) and cancel.set(), daemon=True)
        thread.start()
        with mock.patch.object(galera_host, 'run', side_effect=slow_run), read_cancel.scope(cancel):
            with self.assertRaises(read_cancel.CancelledRead):
                ui.api_response('/api/remote/service', {'connection': self.connection(self.profile)},
                                workspace=self.workspace)
        thread.join(_JOIN_S)
        self.assertFalse(thread.is_alive(), 'the cancel trigger thread did not finish')


if __name__ == '__main__':
    unittest.main()
