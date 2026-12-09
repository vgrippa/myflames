"""Unit and abuse tests for Remote management Phase 2 service actions (RM-P2).

Covers:
- remote_service 1.1: per-verb sudo checks (restart, start, stop, restart_all /
  start --no-block, galera_new_cluster, mysql@bootstrap.service) on sudo
  1.9.15+ and older two-step sudo, real WorkspaceStore last_proved
  persistence/validation, and CatalogAction actions[].
- remote_actions: plan, run, cancel, acknowledge for service_restart, service_stop,
  service_start with mocked SSH/SFTP/SQL and real WorkspaceStore + galera_host
  allowlist checks.
- Mandatory abuse tests T1 (shape), T3 (token replay/expiry/typed/drift),
  T4 (proof/last_proved), T5 (per-verb sudo), T6 (SSH transport trust & known_hosts
  tampering including inside _SpawnGuard), T7 (Galera & Group Replication quorum
  guards across surfaces), T8 (concurrency/pending claim, cancel/timeout/crash,
  secret redaction across cap boundaries).
"""
import base64
import datetime
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from myflames import (
    cluster_recovery,
    connector,
    dbops,
    galera_host,
    read_cancel,
    remote_actions,
    remote_service,
    review_tokens,
    secret_store,
    sftp,
    ssh_connections,
    ui,
)
from myflames.connector import ConnectorError
from myflames.workspace_store import ENDPOINT_FIELDS, WorkspaceStore, _endpoint_fingerprint


def _fake_ssh_pubkey_line(host, seed=b'test-key-1'):
    key_type = b'ssh-ed25519'
    raw_key = hashlib.sha256(seed).digest()
    blob = struct.pack('>I', len(key_type)) + key_type + struct.pack('>I', len(raw_key)) + raw_key
    b64 = base64.b64encode(blob).decode('ascii')
    fp = 'SHA256:' + base64.b64encode(hashlib.sha256(blob).digest()).decode('ascii').rstrip('=')
    return '%s ssh-ed25519 %s\n' % (host, b64), fp


def _show_block(unit='mysql.service', load='loaded', active='active', sub='running',
                pid=104, started='@1700000000', frag='/usr/lib/systemd/system/mysql.service',
                tstop='90s', tstart='90s', restarts=0):
    return (
        'Id=%s\nLoadState=%s\nActiveState=%s\nSubState=%s\nMainPID=%d\n'
        'ExecMainStartTimestamp=%s\nFragmentPath=%s\nNRestarts=%d\n'
        'TimeoutStopUSec=%s\nTimeoutStartUSec=%s\n'
        % (unit, load, active, sub, pid, started, frag, restarts, tstop, tstart)
    )


def _sudo_1915(verb, unit='mysql.service', path='/usr/bin/systemctl', nopasswd=True, runas='root'):
    if verb == 'galera_new_cluster':
        cmd = path if path.endswith('galera_new_cluster') else '/usr/bin/galera_new_cluster'
    else:
        cmd = '%s %s %s' % (path, verb, unit)
    opts = '    Options: !authenticate\n' if nopasswd else ''
    return (
        'Sudoers entry: /etc/sudoers.d/ops\n'
        '    RunAsUsers: %s\n'
        '%s'
        '    Commands:\n'
        '\t%s\n'
        '    Matched: %s\n'
        % (runas, opts, cmd, cmd)
    )


def _ssh_g_output(host='db1.example', port=22, user='ops', known_hosts='/tmp/kh',
                  global_kh='/dev/null', extra=None):
    lines = [
        'hostkeyalias %s' % (host if port == 22 else '[%s]:%d' % (host, port)),
        'hostname %s' % host,
        'port %d' % port,
        'user %s' % user,
        'stricthostkeychecking yes',
        'updatehostkeys no',
        'permitlocalcommand no',
        'controlmaster no',
        'requesttty no',
        'proxycommand none',
        'proxyjump none',
        'knownhostscommand none',
        'remotecommand none',
        'canonicalizehostname no',
        'verifyhostkeydns no',
        'checkhostip no',
        'nohostauthenticationforlocalhost no',
        'nohostauthenticationforproxycommand no',
        'userknownhostsfile %s' % known_hosts,
        'globalknownhostsfile %s' % global_kh,
    ]
    if extra:
        overrides = dict(extra)
        out = []
        for line in lines:
            k = line.partition(' ')[0]
            if k in overrides:
                out.append('%s %s' % (k, overrides.pop(k)))
            else:
                out.append(line)
        for k, v in overrides.items():
            out.append('%s %s' % (k, v))
        lines = out
    return ('\n'.join(lines) + '\n').encode('utf-8')


# Thread handshakes: an Event wait returns as soon as the other side sets it, so a
# long limit costs nothing when the machine is fast and keeps a loaded CI runner
# from failing the handshake itself.
_HANDSHAKE_S = 30.0
_JOIN_S = 60.0


class _FakeSqlConn(object):
    def __init__(self, owner, options):
        self.owner = owner
        self.options = dict(options)
        self.closed = False
        owner.sql_opens.append(self.options)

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
        host = self.options.get('host')
        self.owner.sql_queries.append((host, sql))
        state = self.owner.host_sql.get(host, self.owner.default_sql)
        if callable(state):
            return state(sql)
        if state.get('down'):
            err = state.get('down_error')
            if err is not None:
                raise err
            raise ConnectorError("ERROR 2003 (HY000): Can't connect to MySQL server on '%s'" % host)
        if sql == remote_actions.SQL_PING:
            return [['1']]
        if sql == remote_service.SQL_IDENTITY:
            return state.get('identity', [['/run/mysqld/mysqld.pid', 'db1.example', '1700000100', '8.4.7']])
        if sql == remote_service.SQL_UPTIME:
            return state.get('uptime', [['Uptime', '100']])
        if sql == remote_service.SQL_MAIN_PID:
            val = state.get('main_pid', [['104']])
            if isinstance(val, Exception):
                raise val
            return val
        if sql == remote_actions.SQL_GALERA_VARS:
            return state.get('galera_vars', [])
        if sql == remote_actions.SQL_GALERA_STATUS:
            return state.get('galera_status', [])
        if sql == remote_actions.SQL_GR_VARS:
            val = state.get('gr_vars')
            if isinstance(val, Exception):
                raise val
            if val is None:
                raise ConnectorError("ERROR 1193 (HY000): Unknown system variable 'group_replication_start_on_boot'")
            return val
        if sql == remote_actions.SQL_GR_VARS_FALLBACK:
            return state.get('gr_vars_fallback', [])
        if sql == remote_actions.SQL_GR_MEMBERS:
            val = state.get('gr_members')
            if isinstance(val, Exception):
                raise val
            return val if val is not None else []
        if sql == remote_actions.SQL_GR_MEMBERS_57:
            val = state.get('gr_members_57')
            if isinstance(val, Exception):
                raise val
            return val if val is not None else []
        raise AssertionError('Unexpected SQL: ' + sql)


class _FakeSftpSession(object):
    def __init__(self, owner, kwargs):
        self.owner = owner
        self.kwargs = dict(kwargs)

    def __enter__(self):
        if self.kwargs.get('before_login'):
            self.kwargs['before_login']()
        return self

    def __exit__(self, *unused):
        return False

    def read_small(self, path, limit=65536):
        self.owner.sftp_reads.append((path, limit))
        if path in self.owner.sftp_files:
            val = self.owner.sftp_files[path]
            if isinstance(val, Exception):
                raise val
            return val
        raise sftp.SftpError('No such file', reason='missing')


class RemoteService11Tests(unittest.TestCase):
    """Per-verb sudo checks, last_proved persistence and remote-service-1.1 actions[]."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myflames-rm11-')
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(os.environ, HOME=self.temp.name, USERPROFILE=self.temp.name,
                              MYFLAMES_SECRET_BACKEND='vault')
        env.start()
        self.addCleanup(env.stop)
        self.store = WorkspaceStore(Path(self.temp.name) / 'private' / 'workspace.sqlite3')
        self.profile = self.store.save('profile', {
            'name': 'db1', 'host': 'db1.example', 'port': 3306, 'user': 'ops', 'type': 'production',
        }, 'p1')
        saved_ssh = ssh_connections.save(self.store, {'connection': {
            'name': 'DB1 SSH', 'host': 'db1.example', 'user': 'ops', 'auth': 'agent',
        }})['connection']
        self.ssh = ssh_connections.get(self.store, saved_ssh['id'])
        kh_line, self.host_fp = _fake_ssh_pubkey_line('db1.example')
        kh_path = Path(self.ssh['_known_hosts'])
        kh_path.parent.mkdir(parents=True, exist_ok=True)
        kh_path.write_text(kh_line, encoding='utf-8')
        os.chmod(kh_path, 0o600)

    def _record_proof(self, profile_id='p1', **overrides):
        cur = self.store.remote_access_get(profile_id)
        proof = {
            'proved_at': '2026-12-08T10:00:00+00:00',
            'endpoint_fingerprint': _endpoint_fingerprint(self.store.get('profile', profile_id)),
            'ssh_connection_id': self.ssh['id'],
            'unit': 'mysql.service',
            'host_key_fingerprint': self.host_fp,
            'hostname': 'db1',
        }
        proof.update(overrides)
        return self.store.remote_access_record_proof(profile_id, proof, expect_revision=cur['revision'])

    def test_per_verb_sudo_1915_and_older_two_step_and_galera_new_cluster(self):
        unit = 'mysql.service'
        # 1.9.15+: restart allowed, start/stop denied.
        res_restart = remote_service.sudo_result(
            {'exit_code': 0, 'output': _sudo_1915('restart', unit), 'outcome': 'ok'}, 'ops', unit, verb='restart')
        self.assertEqual(res_restart['status'], 'ok')
        # Output matched restart, so checking verb='stop' against restart output must NOT pass.
        res_mismatch = remote_service.sudo_result(
            {'exit_code': 0, 'output': _sudo_1915('restart', unit), 'outcome': 'ok'}, 'ops', unit, verb='stop')
        self.assertEqual(res_mismatch['status'], 'unknown')
        res_stop_ok = remote_service.sudo_result(
            {'exit_code': 0, 'output': _sudo_1915('stop', unit), 'outcome': 'ok'}, 'ops', unit, verb='stop')
        self.assertEqual(res_stop_ok['status'], 'ok')
        self.assertIn('systemctl stop mysql.service', res_stop_ok['detail'])

        # Older two-step sudo with restart-only rule: restart -> ok, start/stop -> denied.
        listing_restart_only = (
            'Matching Defaults entries for ops on db1:\n    env_reset\n\n'
            'User ops may run the following commands on db1:\n\n'
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n'
        )
        step2 = {'exit_code': 0, 'output': listing_restart_only, 'outcome': 'ok'}
        s1_restart = {'exit_code': 0, 'output': '/usr/bin/systemctl restart mysql.service\n', 'outcome': 'ok'}
        s1_stop = {'exit_code': 0, 'output': '/usr/bin/systemctl stop mysql.service\n', 'outcome': 'ok'}
        s1_start = {'exit_code': 0, 'output': '/usr/bin/systemctl start mysql.service\n', 'outcome': 'ok'}
        self.assertTrue(remote_service.sudo_needs_listing(s1_restart, unit, verb='restart'))
        self.assertTrue(remote_service.sudo_needs_listing(s1_stop, unit, verb='stop'))
        self.assertFalse(remote_service.sudo_needs_listing(s1_stop, unit, verb='restart'))
        self.assertEqual(remote_service.sudo_result(s1_restart, 'ops', unit, listing=step2, verb='restart')['status'], 'ok')
        self.assertEqual(remote_service.sudo_result(s1_stop, 'ops', unit, listing=step2, verb='stop')['status'], 'denied')
        self.assertEqual(remote_service.sudo_result(s1_start, 'ops', unit, listing=step2, verb='start')['status'], 'denied')

        # galera_new_cluster verb: ok when matched, denied when only systemctl restart is in listing.
        gnc_ok = remote_service.sudo_result(
            {'exit_code': 0, 'output': _sudo_1915('galera_new_cluster', path='/bin/galera_new_cluster'), 'outcome': 'ok'},
            'ops', None, verb='galera_new_cluster')
        self.assertEqual(gnc_ok['status'], 'ok')
        self.assertEqual(gnc_ok['sudoers_line'], 'ops ALL=(root) NOPASSWD: /bin/galera_new_cluster')
        s1_gnc = {'exit_code': 0, 'output': '/usr/bin/galera_new_cluster\n', 'outcome': 'ok'}
        self.assertEqual(remote_service.sudo_result(s1_gnc, 'ops', None, listing=step2, verb='galera_new_cluster')['status'], 'denied')

        # mysql@bootstrap.service sudoers line (start/stop only, never restart or start --no-block).
        boot = remote_service.sudo_result(
            {'exit_code': 1, 'output': 'sudo: a password is required\n', 'outcome': 'error'},
            'ops', 'mysql@bootstrap.service', verb='start')
        self.assertEqual(boot['status'], 'denied')
        self.assertEqual(
            boot['sudoers_line'],
            'ops ALL=(root) NOPASSWD: /usr/bin/systemctl start mysql@bootstrap.service, '
            '/usr/bin/systemctl stop mysql@bootstrap.service',
        )
        # Normal unit sudoers line includes restart, start, stop and start --no-block.
        expected_4 = (
            'ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart mysql.service, '
            '/usr/bin/systemctl start mysql.service, /usr/bin/systemctl stop mysql.service, '
            '/usr/bin/systemctl start --no-block mysql.service'
        )
        self.assertEqual(res_restart['sudoers_line'], expected_4)
        self.assertEqual(res_stop_ok['sudoers_line'], expected_4)

        # restart_all (start --no-block) works through check_sudo_verb and galera_host read_only allowlist.
        nb_cmd = '/usr/bin/systemctl start --no-block mysql.service'
        nb_1915 = (
            'Sudoers entry: /etc/sudoers.d/ops\n'
            '    RunAsUsers: root\n'
            '    Options: !authenticate\n'
            '    Commands:\n'
            '\t%s\n'
            '    Matched: %s\n' % (nb_cmd, nb_cmd)
        )
        nb_seen = []

        def fake_nb_run(argv, allow_truncated=False):
            galera_host._command(argv, read_only=True)
            nb_seen.append(list(argv))
            return {'exit_code': 0, 'output': nb_1915, 'outcome': 'ok'}

        nb_res, nb_matched = remote_service.check_sudo_verb(fake_nb_run, 'ops', unit, verb='restart_all')
        self.assertEqual(nb_seen, [['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', '--no-block', unit]])
        self.assertEqual(nb_res['status'], 'ok')
        self.assertEqual(nb_res['sudoers_line'], expected_4)
        self.assertEqual(nb_matched, nb_cmd)
        self.assertEqual(
            galera_host._command(remote_service.sudo_check_argv(None, verb='galera_new_cluster'), read_only=True),
            'sudo -n -l -l -- galera_new_cluster',
        )
        self.assertEqual(
            galera_host._command(remote_service.sudo_check_argv('mysql@bootstrap.service', verb='start'), read_only=True),
            'sudo -n -l -l -- systemctl start mysql@bootstrap.service',
        )

    def test_read_service_11_checks_all_three_verbs_persists_last_proved_and_builds_actions(self):
        saved_link = self.store.remote_access_save('p1', {'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service'})
        seen_cmds = []

        def fake_run(argv, record, secret, timeout_s, **kwargs):
            self.assertIs(kwargs.get('read_only'), True)
            galera_host._command(argv, read_only=True)
            seen_cmds.append(list(argv))
            if argv[0] == 'systemctl':
                return {'exit_code': 0, 'output': _show_block(), 'truncated': False, 'outcome': 'ok', 'reason': None}
            verb = argv[6]
            if verb == 'restart':
                return {'exit_code': 0, 'output': _sudo_1915('restart'), 'truncated': False, 'outcome': 'ok', 'reason': None}
            return {'exit_code': 1, 'output': 'sudo: a password is required\n', 'truncated': False, 'outcome': 'error', 'reason': None}

        class _Conn:
            def query_rows(self, sql):
                if sql == remote_service.SQL_IDENTITY:
                    return [['/run/mysqld/mysqld.pid', 'db1.example', '1700000100', '8.4.7']]
                if sql == remote_service.SQL_UPTIME:
                    return [['Uptime', '100']]
                if sql == remote_service.SQL_MAIN_PID:
                    return [['104']]
                raise AssertionError(sql)

        class _Sftp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read_small(self, path, limit=65536):
                return b'db1\n'

        with mock.patch.object(galera_host, 'run', side_effect=fake_run), \
                mock.patch.object(sftp, 'SftpSession', side_effect=lambda **kw: _Sftp()):
            report = remote_service.read_service(self.store, 'p1', _Conn())

        self.assertEqual(report['schema'], 'remote-service-1.1')
        self.assertEqual(seen_cmds[1:], [
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'restart', 'mysql.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', 'mysql.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'stop', 'mysql.service'],
        ])
        self.assertEqual(report['sudo']['status'], 'denied')
        self.assertEqual(report['sudo']['verbs']['restart']['status'], 'ok')
        self.assertEqual(report['sudo']['verbs']['start']['status'], 'denied')
        self.assertEqual(report['sudo']['verbs']['stop']['status'], 'denied')
        self.assertIsNotNone(report['last_proved'])
        self.assertTrue(report['last_proved']['valid'])
        self.assertEqual(report['last_proved']['host_key_fingerprint'], self.host_fp)
        stored = self.store.remote_access_get('p1')
        self.assertIsNotNone(stored['last_proved'])
        self.assertEqual(stored['last_proved']['host_key_fingerprint'], self.host_fp)
        self.assertEqual(report['revision'], stored['revision'])
        self.assertGreater(stored['revision'], saved_link['revision'])

        by_id = {a['id']: a for a in report['actions']}
        self.assertEqual(set(by_id), {'service_restart', 'service_stop', 'service_start'})
        for entry in by_id.values():
            self.assertEqual(set(entry), {'id', 'label', 'scope', 'danger', 'description',
                                          'enabled', 'why_not', 'fix', 'sudoers_line'})
        self.assertTrue(by_id['service_restart']['enabled'])
        self.assertIsNone(by_id['service_restart']['why_not'])
        self.assertFalse(by_id['service_stop']['enabled'])
        self.assertIn('systemctl stop mysql.service', by_id['service_stop']['why_not'])
        self.assertIn('systemctl start --no-block mysql.service', by_id['service_stop']['sudoers_line'])
        self.assertFalse(by_id['service_start']['enabled'])

    def test_read_service_11_handles_missing_hostname_and_bootstrap_unit_without_crashing(self):
        # 1. performance_schema proves PID+time when /etc/hostname is unreadable -> does not crash record_last_proved.
        self.store.remote_access_save('p1', {'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service'})

        def fake_run(argv, record, secret, timeout_s, **kwargs):
            galera_host._command(argv, read_only=True)
            if argv[0] == 'systemctl':
                return {'exit_code': 0, 'output': _show_block(), 'truncated': False, 'outcome': 'ok', 'reason': None}
            return {'exit_code': 0, 'output': _sudo_1915(argv[6], argv[7]),
                    'truncated': False, 'outcome': 'ok', 'reason': None}

        class _Conn:
            def query_rows(self, sql):
                if sql == remote_service.SQL_IDENTITY:
                    return [['/run/mysqld/mysqld.pid', 'db1.example', '1700000100', '8.4.7']]
                if sql == remote_service.SQL_UPTIME:
                    return [['Uptime', '100']]
                return [['104']]

        class _MissingHostSftp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read_small(self, path, limit=65536):
                raise sftp.SftpError('missing', reason='missing')

        with mock.patch.object(galera_host, 'run', side_effect=fake_run), \
                mock.patch.object(sftp, 'SftpSession', side_effect=lambda **kw: _MissingHostSftp()):
            rep = remote_service.read_service(self.store, 'p1', _Conn())
        self.assertEqual(rep['proof']['status'], 'proved')
        self.assertIsNone(rep['last_proved'])
        self.assertIsNone(self.store.remote_access_get('p1')['last_proved'])

        # 2. Saved mysql@bootstrap.service checks start/stop only (never illegal restart on bootstrap unit).
        cur = self.store.remote_access_get('p1')
        self.store.remote_access_save('p1', {'ssh_connection_id': self.ssh['id'], 'unit': 'mysql@bootstrap.service'},
                                      expect_revision=cur['revision'])
        boot_cmds = []

        def fake_boot_run(argv, record, secret, timeout_s, **kwargs):
            galera_host._command(argv, read_only=True)
            boot_cmds.append(list(argv))
            if argv[0] == 'systemctl':
                return {'exit_code': 0, 'output': _show_block(unit='mysql@bootstrap.service'),
                        'truncated': False, 'outcome': 'ok', 'reason': None}
            return {'exit_code': 0, 'output': _sudo_1915(argv[6], 'mysql@bootstrap.service'),
                    'truncated': False, 'outcome': 'ok', 'reason': None}

        with mock.patch.object(galera_host, 'run', side_effect=fake_boot_run), \
                mock.patch.object(sftp, 'SftpSession', side_effect=lambda **kw: _MissingHostSftp()):
            boot_rep = remote_service.read_service(self.store, 'p1', _Conn())
        self.assertEqual(boot_cmds[1:], [
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', 'mysql@bootstrap.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'stop', 'mysql@bootstrap.service'],
        ])
        self.assertEqual(boot_rep['sudo']['verbs']['start']['status'], 'ok')
        self.assertEqual(boot_rep['sudo']['verbs']['stop']['status'], 'ok')
        self.assertEqual(boot_rep['sudo']['verbs']['restart']['status'], 'unknown')
        self.assertTrue(all(not a['enabled'] and 'bootstrap unit' in a['why_not'] for a in boot_rep['actions']))

    def test_read_service_11_older_sudo_runs_step2_listing_once_and_stopped_server_enables_start(self):
        self.store.remote_access_save('p1', {'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service'})
        self._record_proof('p1')
        listing = (
            'Matching Defaults entries for ops on db1:\n    env_reset\n\n'
            'User ops may run the following commands on db1:\n\n'
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n'
            '\t/usr/bin/systemctl start mysql.service\n'
            '\t/usr/bin/systemctl stop mysql.service\n'
        )
        seen_cmds = []

        def fake_run(argv, record, secret, timeout_s, **kwargs):
            galera_host._command(argv, read_only=True)
            seen_cmds.append(list(argv))
            if argv[0] == 'systemctl':
                return {'exit_code': 0, 'output': _show_block(active='inactive', sub='dead', pid=0, started=''),
                        'truncated': False, 'outcome': 'ok', 'reason': None}
            if argv == ['sudo', '-n', '-l', '-l']:
                return {'exit_code': 0, 'output': listing, 'truncated': False, 'outcome': 'ok', 'reason': None}
            verb = argv[6]
            return {'exit_code': 0, 'output': '/usr/bin/systemctl %s mysql.service\n' % verb,
                    'truncated': False, 'outcome': 'ok', 'reason': None}

        class _DownConn:
            def query_rows(self, sql):
                raise ConnectorError("ERROR 2003 (HY000): Can't connect to MySQL server")

        class _Sftp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read_small(self, path, limit=65536):
                return b'db1\n'

        with mock.patch.object(galera_host, 'run', side_effect=fake_run), \
                mock.patch.object(sftp, 'SftpSession', side_effect=lambda **kw: _Sftp()):
            report = remote_service.read_service(self.store, 'p1', _DownConn())

        self.assertEqual(seen_cmds.count(['sudo', '-n', '-l', '-l']), 1)
        self.assertEqual(report['sudo']['status'], 'ok')
        self.assertTrue(report['last_proved']['valid'])
        by_id = {a['id']: a for a in report['actions']}
        self.assertTrue(by_id['service_start']['enabled'])
        self.assertFalse(by_id['service_restart']['enabled'])
        self.assertFalse(by_id['service_stop']['enabled'])

    def test_actions_disabled_on_read_only_no_link_invalid_link_and_missing_sudo(self):
        # no_link
        no_link = remote_service.base_report(self.store, 'p1')
        self.assertEqual(no_link['schema'], 'remote-service-1.1')
        self.assertTrue(all(not a['enabled'] and 'No SSH' in a['why_not'] for a in no_link['actions']))

        # invalid_link
        self.store.remote_access_save('p1', {'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service'})
        self.store.save('profile', {
            'name': 'db1', 'host': 'moved.example', 'port': 3306, 'user': 'ops', 'type': 'production',
        }, 'p1')
        inv = remote_service.base_report(self.store, 'p1')
        self.assertEqual(inv['state'], 'invalid_link')
        self.assertTrue(all(not a['enabled'] and 'endpoint changed' in a['why_not'] for a in inv['actions']))

        # Read-only profile disables all actions even when link is valid.
        self.store.save('profile', {
            'name': 'db1', 'host': 'db1.example', 'port': 3306, 'user': 'ops',
            'type': 'production', 'read_only': True,
        }, 'p1')
        ro = remote_service.base_report(self.store, 'p1')
        self.assertTrue(all(not a['enabled'] and 'Read-only' in a['why_not'] for a in ro['actions']))

        # Missing sudo short-circuits after first verb and disables all 3 actions.
        self.store.save('profile', {
            'name': 'db1', 'host': 'db1.example', 'port': 3306, 'user': 'ops',
            'type': 'production', 'read_only': False,
        }, 'p1')
        seen = []

        def missing_sudo_run(argv, record, secret, timeout_s, **kwargs):
            galera_host._command(argv, read_only=True)
            seen.append(list(argv))
            if argv[0] == 'systemctl':
                return {'exit_code': 0, 'output': _show_block(), 'truncated': False, 'outcome': 'ok', 'reason': None}
            return {'exit_code': 127, 'output': 'sh: 1: sudo: not found\n', 'truncated': False, 'outcome': 'error', 'reason': None}

        class _Conn:
            def query_rows(self, sql):
                if sql == remote_service.SQL_IDENTITY:
                    return [['/run/mysqld/mysqld.pid', 'db1.example', '1700000100', '8.4.7']]
                if sql == remote_service.SQL_UPTIME:
                    return [['Uptime', '100']]
                return [['104']]

        class _Sftp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read_small(self, path, limit=65536):
                return b'db1\n'

        with mock.patch.object(galera_host, 'run', side_effect=missing_sudo_run), \
                mock.patch.object(sftp, 'SftpSession', side_effect=lambda **kw: _Sftp()):
            rep = remote_service.read_service(self.store, 'p1', _Conn())
        self.assertEqual(len(seen), 2)
        self.assertEqual(rep['sudo']['status'], 'missing')
        self.assertTrue(all(rep['sudo']['verbs'][v]['status'] == 'missing' for v in remote_service.SERVICE_VERBS))
        self.assertTrue(all(not a['enabled'] and a['sudoers_line'] for a in rep['actions']))


class RemoteActionsHarness(unittest.TestCase):
    """Shared isolated workspace + mocked SSH/SFTP/SQL harness for Phase 2 actions."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myflames-rmp2-')
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(os.environ, HOME=self.temp.name, USERPROFILE=self.temp.name,
                              MYFLAMES_SECRET_BACKEND='vault')
        env.start()
        self.addCleanup(env.stop)
        self.store = WorkspaceStore(Path(self.temp.name) / 'private' / 'workspace.sqlite3')
        self.workspace = types.SimpleNamespace(
            store=self.store,
            origin='http://127.0.0.1:12345',
            token='rmp2-token',
            cookie_name='session',
            session_secret='rmp2-session',
        )
        self.profile = self.store.save('profile', {
            'name': 'db1-prod', 'host': 'db1.example', 'port': 3306, 'user': 'ops', 'type': 'production',
        }, 'p1', password='db-secret-value-42', remember=True)
        saved_ssh = ssh_connections.save(self.store, {
            'connection': {'name': 'DB1 SSH', 'host': 'db1.example', 'port': 22, 'user': 'ops', 'auth': 'password'},
            'secret': 'ssh-secret-value-99',
        })['connection']
        self.ssh = ssh_connections.get(self.store, saved_ssh['id'])
        self.kh_path = Path(self.ssh['_known_hosts'])
        self.kh_path.parent.mkdir(parents=True, exist_ok=True)
        self.kh_line, self.host_fp = _fake_ssh_pubkey_line('db1.example')
        self.kh_path.write_text(self.kh_line, encoding='utf-8')
        os.chmod(self.kh_path, 0o600)
        self.link = self.store.remote_access_save('p1', {'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service'})

        # Controllable transport state.
        self.sql_opens = []
        self.sql_queries = []
        self.sftp_reads = []
        self.ro_cmds = []
        self.write_cmds = []
        self.default_sql = {
            'down': False,
            'identity': [['/run/mysqld/mysqld.pid', 'db1.example', '1700000100', '8.4.7']],
            'uptime': [['Uptime', '100']],
            'main_pid': [['104']],
            'galera_vars': [],
            'galera_status': [],
            'gr_vars': None,
            'gr_vars_fallback': [],
            'gr_members': [],
        }
        self.host_sql = {}
        self.sftp_files = {'/etc/hostname': b'db1\n', '/run/mysqld/mysqld.pid': b'104\n'}
        self.show_text = _show_block(pid=104, started='@1700000000')
        self.sudo_verbs_ok = {'restart', 'start', 'stop'}
        self.sudo_override = {}
        self.write_handler = None
        self.ssh_g_extra = None
        self.keygen_override = None

        # Fast poll in unit tests.
        self.patchers = [
            mock.patch.object(remote_actions, 'VERIFY_POLL_S', 0.01),
            mock.patch.object(remote_actions, 'VERIFY_TIMEOUT_S', 0.25),
            mock.patch.object(remote_actions, 'VERIFY_GALERA_TIMEOUT_S', 0.25),
            mock.patch.object(connector, 'MySQLConnection', side_effect=lambda **opts: _FakeSqlConn(self, opts)),
            mock.patch.object(sftp, 'SftpSession', side_effect=lambda **kw: _FakeSftpSession(self, kw)),
            mock.patch.object(sftp, 'find_ssh', return_value='/usr/bin/ssh'),
            mock.patch.object(sftp, 'session_overrides_ok', return_value=(True, None)),
            mock.patch.object(sftp, 'ssh_options', side_effect=self._fake_ssh_options),
            mock.patch.object(connector, '_run_bounded', side_effect=self._fake_local_ssh_tool),
            mock.patch.object(galera_host, 'run', side_effect=self._fake_host_run),
        ]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._clear_runs)

    def _clear_runs(self):
        with cluster_recovery._RUN_LOCK:
            cluster_recovery._RUNS.clear()

    def _record_proof(self, profile_id='p1', **overrides):
        cur = self.store.remote_access_get(profile_id)
        proof = {
            'proved_at': '2026-12-08T10:00:00+00:00',
            'endpoint_fingerprint': _endpoint_fingerprint(self.store.get('profile', profile_id)),
            'ssh_connection_id': self.ssh['id'],
            'unit': 'mysql.service',
            'host_key_fingerprint': self.host_fp,
            'hostname': 'db1',
        }
        proof.update(overrides)
        return self.store.remote_access_record_proof(profile_id, proof, expect_revision=cur['revision'])

    def _conn_dict(self, profile=None, **extra):
        prof = profile or self.profile
        out = {k: prof[k] for k in ENDPOINT_FIELDS if k in prof}
        out['profile_id'] = prof['id']
        out.update(extra)
        return out

    def _fake_ssh_options(self, record, has_secret=False, binary=None, host_key_alias=None, pin_known_hosts=False):
        opts = ['-o', 'StrictHostKeyChecking=yes', '-o', 'UserKnownHostsFile=%s' % record['_known_hosts']]
        if pin_known_hosts:
            opts += ['-o', 'GlobalKnownHostsFile=/dev/null', '-o', 'HostKeyAlias=%s' % host_key_alias]
        return opts

    def _fake_local_ssh_tool(self, argv, timeout, **kwargs):
        exe = os.path.basename(argv[0])
        if exe == 'ssh':
            pinned = '-o' in argv and 'GlobalKnownHostsFile=/dev/null' in argv
            kh = str(self.kh_path)
            out = _ssh_g_output(
                host=self.ssh['host'], port=self.ssh.get('port') or 22, user=self.ssh['user'],
                known_hosts=kh, global_kh='/dev/null' if pinned else '/dev/null', extra=self.ssh_g_extra,
            )
            return subprocess.CompletedProcess(argv, 0, out, b'')
        if exe == 'ssh-keygen':
            if self.keygen_override is not None:
                return subprocess.CompletedProcess(argv, 0, self.keygen_override, b'')
            raw = self.kh_path.read_bytes()
            return subprocess.CompletedProcess(argv, 0, raw, b'')
        raise AssertionError('Unexpected local tool: %r' % (argv,))

    def _fake_host_run(self, argv, record, secret, timeout_s, cancel=None, cap=1 << 20,
                       host_key_alias=None, on_spawn=None, read_only=False, before_login=None,
                       remote_action=False):
        galera_host._command(argv, read_only=read_only, remote_action=remote_action)
        if read_only:
            if before_login:
                before_login()
            self.ro_cmds.append(list(argv))
            if argv[0] == 'systemctl':
                return {'exit_code': 0, 'output': self.show_text, 'truncated': False, 'outcome': 'ok', 'reason': None}
            if argv[:6] == ['sudo', '-n', '-l', '-l', '--', 'systemctl']:
                verb, unit = argv[6], argv[7]
                if verb in self.sudo_override:
                    return dict(self.sudo_override[verb])
                if verb in self.sudo_verbs_ok:
                    return {'exit_code': 0, 'output': _sudo_1915(verb, unit),
                            'truncated': False, 'outcome': 'ok', 'reason': None}
                return {'exit_code': 1, 'output': 'sudo: a password is required\n',
                        'truncated': False, 'outcome': 'error', 'reason': None}
            raise AssertionError('Unexpected read-only host command: %r' % (argv,))

        # Write path: enforce strict remote_action=True and mimic _SpawnGuard calls 1 and 2 + on_spawn.
        self.assertIs(remote_action, True)
        if cancel is not None and cancel.is_set():
            return {'exit_code': None, 'output': '', 'truncated': False, 'outcome': 'error',
                    'reason': 'Cancelled before SSH started; nothing was run.'}
        if cancel is not None and cancel.is_set():
            return {'exit_code': None, 'output': '', 'truncated': False, 'outcome': 'error',
                    'reason': 'Cancelled before SSH started; nothing was run.'}
        self.write_cmds.append((list(argv), timeout_s, host_key_alias))
        if self.write_handler is not None:
            return self.write_handler(argv, record, secret, timeout_s, cancel=cancel, on_spawn=on_spawn)
        if on_spawn is not None:
            on_spawn()
        verb = argv[4]
        if verb == 'restart':
            self.show_text = _show_block(pid=208, started='@1700000200')
            self.default_sql = dict(
                self.default_sql,
                identity=[['/run/mysqld/mysqld.pid', 'db1.example', '1700000210', '8.4.7']],
                uptime=[['Uptime', '10']],
                main_pid=[['208']],
            )
            self.sftp_files['/run/mysqld/mysqld.pid'] = b'208\n'
        elif verb == 'stop':
            self.show_text = _show_block(active='inactive', sub='dead', pid=0, started='')
            self.default_sql = dict(self.default_sql, down=True)
        elif verb == 'start':
            self.show_text = _show_block(pid=309, started='@1700000300')
            self.default_sql = dict(
                self.default_sql,
                down=False,
                identity=[['/run/mysqld/mysqld.pid', 'db1.example', '1700000305', '8.4.7']],
                uptime=[['Uptime', '5']],
                main_pid=[['309']],
            )
            self.sftp_files['/run/mysqld/mysqld.pid'] = b'309\n'
        return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

    def _plan_payload(self, action='service_restart', connection=None, profile_id='p1', options=None):
        return {
            'connection': connection if connection is not None else self._conn_dict(),
            'profile_id': profile_id,
            'action': action,
            'options': {} if options is None else options,
        }

    def _run_payload(self, planned, typed=None, connection=None, options=None):
        return {
            'connection': connection if connection is not None else self._conn_dict(),
            'profile_id': planned['profile_id'],
            'action': planned['action'],
            'options': {} if options is None else options,
            'review_token': planned['review_token'],
            'typed': typed,
            'progress_id': planned['progress_id'],
        }


class Phase2LifecycleAndAbuseTests(RemoteActionsHarness):
    """Happy paths + T1, T3-T8 for service_restart, service_stop and service_start."""

    def test_happy_path_restart_production_stop_development_and_start_with_last_proved(self):
        # 1. Production service_restart requires typed profile name and verifies new PID + last_proved.
        planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(planned['schema'], 'remote-action-plan-1.0')
        self.assertEqual(set(planned), {
            'schema', 'action', 'label', 'danger', 'profile_id', 'profile_name', 'unit',
            'ssh_target', 'host_key_fingerprint', 'runs_as', 'commands', 'proof', 'sudo',
            'cluster_impact', 'warnings', 'typed_guard', 'progress_id', 'review_token',
            'expires_in', 'policy',
        })
        self.assertEqual(planned['typed_guard'], 'db1-prod')
        self.assertEqual(planned['runs_as'], 'root via sudo -n')
        self.assertEqual(planned['commands'][0]['argv'], ['sudo', '-n', '--', 'systemctl', 'restart', 'mysql.service'])
        self.assertEqual(planned['commands'][0]['command'], 'sudo -n -- systemctl restart mysql.service')
        self.assertEqual(planned['host_key_fingerprint'], self.host_fp)

        res = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)
        self.assertEqual(res['schema'], 'remote-action-result-1.0')
        self.assertEqual(res['status'], 'done')
        self.assertEqual(res['outcome'], 'ok')
        self.assertEqual(res['steps'][0]['exit_code'], 0)
        self.assertEqual(res['steps'][0]['verification']['state'], 'verified')
        self.assertEqual(res['steps'][0]['verification']['main_pid'], 208)
        self.assertEqual(res['after_report']['schema'], 'remote-service-1.1')
        self.assertIsNotNone(self.store.remote_access_get('p1')['last_proved'])
        self.assertEqual(self.write_cmds[0][0], ['sudo', '-n', '--', 'systemctl', 'restart', 'mysql.service'])
        self.assertEqual(self.write_cmds[0][1], 240)
        audits = self.store.audit_records()
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]['operation'], 'remote_service_action')
        self.assertEqual(audits[0]['status'], 'ok')
        self.assertIsNotNone(audits[0]['target']['spawned_at'])
        self.assertTrue(audits[0]['target']['host_claim'])

        # 2. Development service_stop confirms with review sheet only (typed_guard is None, typed=None allowed).
        self.profile = self.store.save('profile', {
            'name': 'db1-dev', 'host': 'db1.example', 'port': 3306, 'user': 'ops', 'type': 'development',
        }, 'p1', password='db-secret-value-42', remember=True)
        stop_plan = remote_actions.plan(self._plan_payload('service_stop'), self.workspace)
        self.assertIsNone(stop_plan['typed_guard'])
        self.assertEqual(stop_plan['policy']['connection_type'], 'development')
        stop_res = remote_actions.run(self._run_payload(stop_plan, typed=None), self.workspace)
        self.assertEqual(stop_res['status'], 'done')
        self.assertEqual(stop_res['steps'][0]['verification']['state'], 'verified')
        self.assertIs(stop_res['steps'][0]['verification']['sql_answered'], False)

        # 3. Stopped server service_start uses persisted last_proved + live /etc/hostname.
        start_plan = remote_actions.plan(self._plan_payload('service_start'), self.workspace)
        self.assertEqual(start_plan['proof']['mode'], 'last_proved')
        self.assertEqual(start_plan['commands'][0]['argv'], ['sudo', '-n', '--', 'systemctl', 'start', 'mysql.service'])
        start_res = remote_actions.run(self._run_payload(start_plan, typed=None), self.workspace)
        self.assertEqual(start_res['status'], 'done')
        self.assertEqual(start_res['steps'][0]['verification']['state'], 'verified')
        self.assertEqual(start_res['steps'][0]['verification']['main_pid'], 309)

    def test_timeout_clamping_bounds(self):
        self.assertEqual(remote_actions._ssh_timeout_seconds({'timeout_stop_s': None, 'timeout_start_s': None}), 240)
        self.assertEqual(remote_actions._ssh_timeout_seconds({'timeout_stop_s': 10, 'timeout_start_s': 10}), 120)
        self.assertEqual(remote_actions._ssh_timeout_seconds({'timeout_stop_s': 600, 'timeout_start_s': 600}), 900)

    def test_t1_extra_and_tampered_fields_refused_before_ssh_sql_or_secret_lookup(self):
        with mock.patch.object(secret_store, 'get_secret') as get_secret:
            for extra in ('argv', 'command', 'unit', 'sudo', 'unexpected'):
                with self.subTest(fn='plan', extra=extra):
                    bad = dict(self._plan_payload(), **{extra: ['id']})
                    with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                        remote_actions.plan(bad, self.workspace)
                    self.assertEqual(ctx.exception.code, 'invalid_request')
                with self.subTest(fn='plan_options', extra=extra):
                    bad = self._plan_payload(options={extra: 'bad'})
                    with self.assertRaises(remote_actions.RemoteActionRefusal):
                        remote_actions.plan(bad, self.workspace)
                with self.subTest(fn='run', extra=extra):
                    bad = {
                        'connection': self._conn_dict(), 'profile_id': 'p1', 'action': 'service_restart',
                        'options': {}, 'review_token': 'tok', 'typed': 'db1-prod',
                        'progress_id': 'a' * 32, extra: 'tampered',
                    }
                    with self.assertRaises(remote_actions.RemoteActionRefusal):
                        remote_actions.run(bad, self.workspace)
                with self.subTest(fn='cancel', extra=extra):
                    with self.assertRaises(remote_actions.RemoteActionRefusal):
                        remote_actions.cancel({'connection': self._conn_dict(), 'profile_id': 'p1',
                                               'progress_id': 'a' * 32, extra: 1}, self.workspace)
                with self.subTest(fn='acknowledge', extra=extra):
                    with self.assertRaises(remote_actions.RemoteActionRefusal):
                        remote_actions.acknowledge({'connection': self._conn_dict(), 'profile_id': 'p1',
                                                    extra: 1}, self.workspace)
            get_secret.assert_not_called()
        self.assertEqual(self.sql_opens, [])
        self.assertEqual(self.ro_cmds, [])
        self.assertEqual(self.write_cmds, [])

    def test_t3_token_replay_expiry_backwards_clock_wrong_typed_and_state_drift(self):
        # 1. Wrong typed guard on Production -> audited refused, zero write spawns.
        planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        bad_typed = remote_actions.run(self._run_payload(planned, typed='wrong-name'), self.workspace)
        self.assertEqual(bad_typed['status'], 'refused')
        self.assertEqual(bad_typed['outcome'], 'typed_guard')
        self.assertEqual(self.write_cmds, [])
        self.assertEqual(self.store.audit_records()[0]['status'], 'refused')

        # 2. Token replay: first run succeeds, second run with same token is audited refused.
        ok = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)
        self.assertEqual(ok['status'], 'done')
        self.assertEqual(len(self.write_cmds), 1)
        replay = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)
        self.assertEqual(replay['status'], 'refused')
        self.assertEqual(replay['outcome'], 'review')
        self.assertEqual(len(self.write_cmds), 1)

        # 3. Monotonic clock expiry -> audited refused.
        mono = [1000.0]
        wall = [1700000000.0]
        self.workspace.review_tokens = review_tokens.ReviewTokens(ttl=300, clock=lambda: mono[0], wall_clock=lambda: wall[0])
        p_exp = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        mono[0] += 301.0
        res_exp = remote_actions.run(self._run_payload(p_exp, typed='db1-prod'), self.workspace)
        self.assertEqual(res_exp['status'], 'refused')
        self.assertEqual(res_exp['outcome'], 'review')

        # 4. Backwards wall-clock step (> 5 s) -> audited refused.
        p_back = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        wall[0] -= 10.0
        res_back = remote_actions.run(self._run_payload(p_back, typed='db1-prod'), self.workspace)
        self.assertEqual(res_back['status'], 'refused')
        self.assertEqual(res_back['outcome'], 'review')
        self.workspace.review_tokens = review_tokens.ReviewTokens()

        # 5. Bumped remote_access.revision -> audited refused.
        p_rev = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        cur = self.store.remote_access_get('p1')
        self.store.remote_access_save('p1', {'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service'},
                                      expect_revision=cur['revision'])
        res_rev = remote_actions.run(self._run_payload(p_rev, typed='db1-prod'), self.workspace)
        self.assertEqual(res_rev['status'], 'refused')
        self.assertEqual(res_rev['outcome'], 'review')

        # 6. Read-only flip -> audited refused.
        p_ro = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.store.save('profile', {
            'name': 'db1-prod', 'host': 'db1.example', 'port': 3306, 'user': 'ops',
            'type': 'production', 'read_only': True,
        }, 'p1', password='db-secret-value-42', remember=True)
        res_ro = remote_actions.run(self._run_payload(p_ro, typed='db1-prod'), self.workspace)
        self.assertEqual(res_ro['status'], 'refused')
        self.assertEqual(res_ro['outcome'], 'read_only')

        # Restore writable profile.
        self.store.save('profile', {
            'name': 'db1-prod', 'host': 'db1.example', 'port': 3306, 'user': 'ops',
            'type': 'production', 'read_only': False,
        }, 'p1', password='db-secret-value-42', remember=True)

        # 7. Recreated topology (group_generation changed) -> audited refused.
        self.store.save_connection_group('prod-topo', ['p1'])
        self.profile = self.store.get('profile', 'p1')
        p_topo = remote_actions.plan(
            self._plan_payload('service_restart', connection=self._conn_dict(group_name='prod-topo')),
            self.workspace,
        )
        # Recreate group to bump group_generation.
        self.store.delete_connection_group('prod-topo')
        self.store.save_connection_group('prod-topo', ['p1'])
        self.profile = self.store.get('profile', 'p1')
        res_topo = remote_actions.run(
            self._run_payload(p_topo, typed='db1-prod', connection=self._conn_dict(group_name='prod-topo')),
            self.workspace,
        )
        self.assertEqual(res_topo['status'], 'refused')
        self.assertEqual(res_topo['outcome'], 'review')

        # 8. Edited endpoint -> audited refused.
        self.store.delete_connection_group('prod-topo')
        self.profile = self.store.get('profile', 'p1')
        p_ep = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.store.save('profile', {
            'name': 'db1-prod', 'host': 'db2-moved.example', 'port': 3306, 'user': 'ops', 'type': 'production',
        }, 'p1', password='db-secret-value-42', remember=True)
        res_ep = remote_actions.run(self._run_payload(p_ep, typed='db1-prod'), self.workspace)
        self.assertEqual(res_ep['status'], 'refused')
        self.assertEqual(len(self.write_cmds), 1)  # Still only the single legitimate restart above.

    def test_t4_proof_and_stopped_last_proved_refusals(self):
        # Running server: warning (no PID, matching start_time + hostname) -> refused.
        self.default_sql = dict(self.default_sql, main_pid=[])
        self.sftp_files.pop('/run/mysqld/mysqld.pid', None)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx.exception.code, 'proof_warning')

        # Running server: failed (mismatched PID) -> refused.
        self.default_sql = dict(self.default_sql, main_pid=[['999']])
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_stop'), self.workspace)
        self.assertEqual(ctx.exception.code, 'proof_failed')

        # Running server: unknown (no start_time) -> refused.
        self.default_sql = dict(self.default_sql, main_pid=[['104']])
        self.show_text = _show_block(pid=104, started='')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx.exception.code, 'proof_unknown')

        # Stopped server: missing last_proved -> refused.
        self.show_text = _show_block(active='inactive', sub='dead', pid=0, started='')
        self.default_sql = dict(self.default_sql, down=True)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_start'), self.workspace)
        self.assertEqual(ctx.exception.code, 'proof_missing')

        # Stopped server: last_proved exists, but /etc/hostname differs -> refused.
        self._record_proof('p1')
        self.sftp_files['/etc/hostname'] = b'wrong-host\n'
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_start'), self.workspace)
        self.assertEqual(ctx.exception.code, 'proof_mismatch')

        # Stopped server: host key fingerprint differs from last_proved -> refused.
        self.sftp_files['/etc/hostname'] = b'db1\n'
        self._record_proof('p1', host_key_fingerprint='SHA256:differentfingerprint')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_start'), self.workspace)
        self.assertEqual(ctx.exception.code, 'proof_mismatch')

        # Stopped server: SQL answers (even Access Denied 1045) -> refused.
        self._record_proof('p1')
        self.default_sql = dict(
            self.default_sql, down=True,
            down_error=ConnectorError("ERROR 1045 (28000): Access denied for user 'ops'@'db1'"),
        )
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_start'), self.workspace)
        self.assertEqual(ctx.exception.code, 'already_running')

    def test_t5_per_verb_sudo_and_all_user_refusals(self):
        # Restart-only sudoers: restart succeeds, stop and start refuse with sudoers_line.
        self.sudo_verbs_ok = {'restart'}
        ok_plan = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ok_plan['action'], 'service_restart')

        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_stop:
            remote_actions.plan(self._plan_payload('service_stop'), self.workspace)
        self.assertEqual(ctx_stop.exception.code, 'sudo_denied')
        self.assertIn('systemctl stop mysql.service', ctx_stop.exception.sudoers_line)
        self.assertIn('systemctl start --no-block mysql.service', ctx_stop.exception.sudoers_line)

        self.show_text = _show_block(active='inactive', sub='dead', pid=0, started='')
        self.default_sql = dict(self.default_sql, down=True)
        self._record_proof('p1')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_start:
            remote_actions.plan(self._plan_payload('service_start'), self.workspace)
        self.assertEqual(ctx_start.exception.code, 'sudo_denied')
        self.assertIn('systemctl start mysql.service', ctx_start.exception.sudoers_line)
        self.assertIn('systemctl start --no-block mysql.service', ctx_start.exception.sudoers_line)

        # Missing sudo and unknown sudo.
        self.show_text = _show_block(pid=104, started='@1700000000')
        self.default_sql = dict(self.default_sql, down=False)
        self.sudo_override['restart'] = {
            'exit_code': 127, 'output': 'sh: 1: sudo: not found\n', 'truncated': False, 'outcome': 'error', 'reason': None,
        }
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_missing:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx_missing.exception.code, 'sudo_missing')

        self.sudo_override['restart'] = {
            'exit_code': 1, 'output': 'sudo: /etc/sudoers is world writable\n', 'truncated': False, 'outcome': 'error', 'reason': None,
        }
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_unk:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx_unk.exception.code, 'sudo_unknown')

        # SSH user ALL -> refused with sudoers_line=None and zero sudo commands run.
        ssh_all = ssh_connections.save(self.store, {'connection': {
            'name': 'ALL ssh', 'host': 'db1.example', 'port': 22, 'user': 'ALL', 'auth': 'agent',
        }})['connection']
        cur = self.store.remote_access_get('p1')
        self.store.remote_access_save('p1', {'ssh_connection_id': ssh_all['id'], 'unit': 'mysql.service'},
                                      expect_revision=cur['revision'])
        self.ro_cmds.clear()
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_all:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx_all.exception.code, 'sudo_unknown')
        self.assertIsNone(ctx_all.exception.sudoers_line)
        self.assertEqual(self.ro_cmds, [])

    def test_t6_ssh_transport_trust_and_known_hosts_tampering_pre_spawn(self):
        # 1. Dangerous ssh -G options refused pre-spawn.
        for key, value in (
            ('proxycommand', 'nc %h %p'),
            ('proxyjump', 'bastion.example'),
            ('remotecommand', 'id'),
            ('controlmaster', 'yes'),
        ):
            with self.subTest(option=key):
                self.ssh_g_extra = {key: value}
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                    remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
                self.assertEqual(ctx.exception.code, 'transport_untrusted')
        self.ssh_g_extra = None

        # 2. @cert-authority in known_hosts -> refused pre-spawn.
        self.keygen_override = b'@cert-authority db1.example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA\n'
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_ca:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx_ca.exception.code, 'transport_untrusted')
        self.keygen_override = None

        # 3. known_hosts edited between plan and run -> audited refused, zero write spawns.
        planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        alt_line, _alt_fp = _fake_ssh_pubkey_line('db1.example', seed=b'attacker-key')
        self.kh_path.write_text(alt_line, encoding='utf-8')
        res = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)
        self.assertEqual(res['status'], 'refused')
        self.assertEqual(res['outcome'], 'review')
        self.assertEqual(self.write_cmds, [])

        # 4. known_hosts edited right before Popen (inside _SpawnGuard!) -> refused pre-spawn!
        self.kh_path.write_text(self.kh_line, encoding='utf-8')
        planned2 = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        original_claim = remote_actions._claim_attempt

        def tamper_after_claim(*args, **kwargs):
            ret = original_claim(*args, **kwargs)
            self.kh_path.write_text(alt_line, encoding='utf-8')
            return ret

        with mock.patch.object(remote_actions, '_claim_attempt', side_effect=tamper_after_claim):
            res2 = remote_actions.run(self._run_payload(planned2, typed='db1-prod'), self.workspace)
        self.assertEqual(res2['status'], 'refused')
        self.assertEqual(res2['outcome'], 'host_key_changed')
        self.assertEqual(self.write_cmds, [])
        self.assertEqual(self.store.audit_records()[0]['status'], 'refused')

    def test_t7_galera_and_group_replication_quorum_guards_on_service_view(self):
        # 1. Sole Primary Galera (wsrep_cluster_size=1) -> refused.
        self.default_sql = dict(
            self.default_sql,
            galera_vars=[
                ['wsrep_on', 'ON'],
                ['wsrep_cluster_address', 'gcomm://10.0.0.1'],
                ['wsrep_provider_options', 'base_dir = /var/lib/mysql/; pc.weight = 1; '],
            ],
            galera_status=[
                ['wsrep_cluster_status', 'Primary'],
                ['wsrep_cluster_size', '1'],
                ['wsrep_cluster_weight', '1'],
                ['wsrep_local_state', '4'],
                ['wsrep_local_state_comment', 'Synced'],
                ['wsrep_ready', 'ON'],
                ['wsrep_connected', 'ON'],
                ['wsrep_cluster_state_uuid', '11111111-1111-1111-1111-111111111111'],
                ['wsrep_gcomm_uuid', '22222222-2222-2222-2222-222222222222'],
            ],
        )
        for act in ('service_stop', 'service_restart'):
            with self.subTest(case='sole_galera', act=act), self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                remote_actions.plan(self._plan_payload(act), self.workspace)
            self.assertEqual(ctx.exception.code, 'galera_sole_primary')

        # 2. 2-node equal-weight Galera -> refused (remaining 1*2 <= 2).
        self.default_sql['galera_status'] = [
            ['wsrep_cluster_status', 'Primary'],
            ['wsrep_cluster_size', '2'],
            ['wsrep_cluster_weight', '2'],
            ['wsrep_local_state', '4'],
            ['wsrep_ready', 'ON'],
            ['wsrep_cluster_state_uuid', '11111111-1111-1111-1111-111111111111'],
            ['wsrep_gcomm_uuid', '22222222-2222-2222-2222-222222222222'],
        ]
        self.default_sql['galera_vars'][1] = ['wsrep_cluster_address', 'gcomm://10.0.0.1,10.0.0.2']
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_quorum_loss')

        # 3. 3-node Galera with empty wsrep_cluster_address='gcomm://' -> refused.
        self.default_sql['galera_status'][1] = ['wsrep_cluster_size', '3']
        self.default_sql['galera_status'][2] = ['wsrep_cluster_weight', '3']
        self.default_sql['galera_vars'][1] = ['wsrep_cluster_address', 'gcomm://']
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_bootstrap_config')

        # 4. 3-node Galera healthy (weight 3, local 1 -> remaining 2*2 > 3) -> allowed; Joining at verify deadline -> done/joining!
        self.default_sql['galera_vars'][1] = ['wsrep_cluster_address', 'gcomm://10.0.0.1,10.0.0.2,10.0.0.3']
        g_plan = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(g_plan['cluster_impact']['kind'], 'galera')
        self.assertTrue(g_plan['cluster_impact']['quorum_after'])

        def restart_to_joining(argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            on_spawn()
            self.show_text = _show_block(pid=222, started='@1700000250')
            self.default_sql = dict(
                self.default_sql,
                identity=[['/run/mysqld/mysqld.pid', 'db1.example', '1700000260', '10.11.14-MariaDB']],
                uptime=[['Uptime', '10']],
                main_pid=[['222']],
                galera_status=[
                    ['wsrep_cluster_status', 'Primary'],
                    ['wsrep_cluster_size', '3'],
                    ['wsrep_cluster_weight', '3'],
                    ['wsrep_local_state', '2'],
                    ['wsrep_local_state_comment', 'Joining'],
                    ['wsrep_ready', 'OFF'],
                    ['wsrep_cluster_state_uuid', '11111111-1111-1111-1111-111111111111'],
                ],
            )
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = restart_to_joining
        g_res = remote_actions.run(self._run_payload(g_plan, typed='db1-prod'), self.workspace)
        self.write_handler = None
        self.assertEqual(g_res['status'], 'done')
        self.assertEqual(g_res['steps'][0]['verification']['state'], 'joining')

        # 5. Group Replication / InnoDB Cluster guards (reset Galera vars).
        self.show_text = _show_block(pid=104, started='@1700000000')
        self.default_sql = dict(
            self.default_sql,
            identity=[['/run/mysqld/mysqld.pid', 'db1.example', '1700000100', '8.4.7']],
            uptime=[['Uptime', '100']],
            main_pid=[['104']],
            galera_vars=[], galera_status=[],
        )
        # 2-node IC -> refused (quorum_loss: 2-1 <= 2//2).
        self.default_sql['gr_vars'] = [['uuid-1', 'ON', 'OFF', 'ON', 'OFF', 'cccccccc-1111-1111-1111-111111111111', None]]
        self.default_sql['gr_members'] = [
            ['uuid-1', 'db1', 3306, 'ONLINE', 'PRIMARY'],
            ['uuid-2', 'db2', 3306, 'ONLINE', 'SECONDARY'],
        ]
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx.exception.code, 'gr_quorum_loss')

        # 3-node IC with 1 UNREACHABLE -> refused.
        self.default_sql['gr_members'] = [
            ['uuid-1', 'db1', 3306, 'ONLINE', 'PRIMARY'],
            ['uuid-2', 'db2', 3306, 'ONLINE', 'SECONDARY'],
            ['uuid-3', 'db3', 3306, 'UNREACHABLE', 'SECONDARY'],
        ]
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_stop'), self.workspace)
        self.assertEqual(ctx.exception.code, 'gr_unhealthy_member')

        # 3-node IC with 1 OFFLINE -> refused.
        self.default_sql['gr_members'][2] = ['uuid-3', 'db3', 3306, 'OFFLINE', 'SECONDARY']
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx.exception.code, 'gr_unhealthy_member')

        # 3-node IC with group_replication_bootstrap_group=ON -> refused.
        self.default_sql['gr_members'][2] = ['uuid-3', 'db3', 3306, 'ONLINE', 'SECONDARY']
        self.default_sql['gr_vars'] = [['uuid-1', 'ON', 'ON', 'ON', 'OFF', 'cccccccc-1111-1111-1111-111111111111', None]]
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx.exception.code, 'gr_bootstrap_on')

        # 3-node IC with group_replication_start_on_boot=OFF on restart -> refused.
        self.default_sql['gr_vars'] = [['uuid-1', 'OFF', 'OFF', 'ON', 'OFF', 'cccccccc-1111-1111-1111-111111111111', None]]
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx.exception.code, 'gr_start_on_boot_off')

        # 3-node IC PRIMARY with 2 ONLINE secondaries + start_on_boot=ON -> allowed with failover warning!
        self.default_sql['gr_vars'] = [['uuid-1', 'ON', 'OFF', 'ON', 'OFF', 'cccccccc-1111-1111-1111-111111111111', None]]
        ic_plan = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ic_plan['cluster_impact']['kind'], 'group_replication')
        self.assertTrue(ic_plan['cluster_impact']['primary_failover'])
        self.assertTrue(any('failover' in w.lower() for w in ic_plan['warnings']))

    def test_t8_concurrency_pending_ack_cancel_timeout_crash_and_secret_boundary_redaction(self):
        # 1. Cross-process pending audit claim blocks plan and run; acknowledge enforces wait then resolves.
        audit = dbops.AuditTrail(self.store, remote_actions.OPERATION, 'ui', connection=self._conn_dict())
        pending_id = audit.attempt(
            ['sudo -n -- systemctl restart mysql.service'],
            target={'action': 'service_restart', 'profile_id': 'p1', 'unit': 'mysql.service',
                    'ssh_id': self.ssh['id'], 'spawned_at': datetime.datetime.now(datetime.timezone.utc).isoformat()},
        )
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_pend:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx_pend.exception.code, 'pending_audit')

        # Acknowledge too soon -> refused.
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_soon:
            remote_actions.acknowledge({'connection': self._conn_dict(), 'profile_id': 'p1'}, self.workspace)
        self.assertEqual(ctx_soon.exception.code, 'too_soon')

        # Age the pending claim past RUN_TIMEOUT + PENDING_MARGIN -> acknowledge succeeds!
        old_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=3000)).isoformat()
        conn = self.store._transaction()
        try:
            row = conn.execute('SELECT target FROM audit WHERE id = ?', (pending_id,)).fetchone()
            target = json.loads(row[0])
            target['spawned_at'] = old_ts
            conn.execute('UPDATE audit SET attempted_at = ?, target = ? WHERE id = ?',
                         (old_ts, json.dumps(target), pending_id))
            conn.execute('COMMIT')
        finally:
            conn.close()
        acked = remote_actions.acknowledge({'connection': self._conn_dict(), 'profile_id': 'p1'}, self.workspace)
        self.assertEqual(acked, {'acknowledged': True, 'audit_id': pending_id})
        resolved = next(r for r in self.store.audit_records() if r['id'] == pending_id)
        self.assertEqual(resolved['status'], 'unknown')

        # 2. Post-spawn timeout/unknown outcome returns status='unknown' (never 'refused') + secret boundary redaction!
        planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)

        def timeout_leaking_split_secrets(argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            on_spawn()
            # Place DB password across the 4096-byte preview boundary AND SSH secret split at truncated tail!
            body = ('A' * 4090) + 'db-secret-value-42' + ('B' * 50) + 'ssh-secret-va'
            return {
                'exit_code': None, 'output': body, 'truncated': True,
                'outcome': 'unknown', 'reason': 'SSH timed out near db-secret-value-42 and ssh-secret-value-99',
            }

        self.write_handler = timeout_leaking_split_secrets
        res_unk = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)
        self.write_handler = None
        self.assertEqual(res_unk['status'], 'unknown')
        self.assertEqual(res_unk['outcome'], 'unknown')
        res_json = json.dumps(res_unk)
        for leak in ('db-secret-value-42', 'ssh-secret-value-99', 'ssh-secret-va'):
            self.assertNotIn(leak, res_json)
        last_audit = self.store.audit_records()[0]
        self.assertEqual(last_audit['status'], 'unknown')
        audit_json = json.dumps(last_audit)
        for leak in ('db-secret-value-42', 'ssh-secret-value-99', 'ssh-secret-va'):
            self.assertNotIn(leak, audit_json)

        # 3. Cancel before spawn -> audited refused via complete_unsent, outcome='cancelled'.
        p_cancel_pre = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        started_pre = threading.Event()
        proceed_pre = threading.Event()
        orig_claim = remote_actions._claim_attempt

        def pause_before_spawn(*args, **kwargs):
            ret = orig_claim(*args, **kwargs)
            started_pre.set()
            proceed_pre.wait(_HANDSHAKE_S)
            return ret

        holder = {}

        def worker_pre():
            with mock.patch.object(remote_actions, '_claim_attempt', side_effect=pause_before_spawn):
                holder['res'] = remote_actions.run(self._run_payload(p_cancel_pre, typed='db1-prod'), self.workspace)

        t = threading.Thread(target=worker_pre, daemon=True)
        t.start()
        try:
            self.assertTrue(started_pre.wait(_HANDSHAKE_S), 'the run never claimed its attempt')
            # Wrong progress_id cannot cancel.
            with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_own:
                remote_actions.cancel({'connection': self._conn_dict(), 'profile_id': 'p1', 'progress_id': 'b' * 32}, self.workspace)
            self.assertEqual(ctx_own.exception.code, 'not_owner')
            # Owner cancels cleanly.
            self.assertEqual(
                remote_actions.cancel({'connection': self._conn_dict(), 'profile_id': 'p1',
                                       'progress_id': p_cancel_pre['progress_id']}, self.workspace),
                {'cancelled': True},
            )
        finally:
            proceed_pre.set()
        t.join(_JOIN_S)
        self.assertFalse(t.is_alive(), 'the run did not finish after the release')
        self.assertIn('res', holder, 'the run thread raised')
        self.assertEqual(holder['res']['status'], 'refused')
        self.assertEqual(holder['res']['outcome'], 'cancelled')

        # 4. Cancel during verification after exit 0 -> status='done', verification.state='cancelled'.
        p_cancel_ver = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)

        def exit_zero_then_cancel(argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            on_spawn()
            cancel.event.set()
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = exit_zero_then_cancel
        res_cv = remote_actions.run(self._run_payload(p_cancel_ver, typed='db1-prod'), self.workspace)
        self.write_handler = None
        self.assertEqual(res_cv['status'], 'done')
        self.assertEqual(res_cv['steps'][0]['verification']['state'], 'cancelled')

        # 5. Post-spawn local crash -> raises RunOutcomeUnknown (HTTP 500) with audit_id + progress_id.
        p_crash = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)

        def post_spawn_boom(argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            on_spawn()
            raise RuntimeError('local crash leaking ssh-secret-value-99')

        self.write_handler = post_spawn_boom
        with self.assertRaises(cluster_recovery.RunOutcomeUnknown) as ctx_crash:
            remote_actions.run(self._run_payload(p_crash, typed='db1-prod'), self.workspace)
        self.write_handler = None
        self.assertIsNotNone(ctx_crash.exception.audit_id)
        self.assertEqual(ctx_crash.exception.progress_id, p_crash['progress_id'])
        self.assertNotIn('ssh-secret-value-99', str(ctx_crash.exception))
        crash_audit = next(r for r in self.store.audit_records() if r['id'] == ctx_crash.exception.audit_id)
        self.assertEqual(crash_audit['status'], 'unknown')

    def test_galera_topology_peers_weighted_quorum_and_stopped_gvwstate_uuid(self):
        # Create 3-node Galera topology (p1, p2, p3).
        self.store.save('profile', {
            'name': 'db2', 'host': 'db2.example', 'port': 3306, 'user': 'ops', 'type': 'development',
        }, 'p2', password='peer2-password', remember=True)
        self.store.save('profile', {
            'name': 'db3', 'host': 'db3.example', 'port': 3306, 'user': 'ops', 'type': 'development',
        }, 'p3', password='peer3-password', remember=True)
        self.store.save_connection_group('gal-topo', ['p1', 'p2', 'p3'])
        self.profile = self.store.get('profile', 'p1')

        def g_sql(weight=1, total_weight=3, size=3, state='4', ready='ON', desync='OFF', comp='Primary',
                  uuid='11111111-1111-1111-1111-111111111111', gcomm='22222222-2222-2222-2222-222222222222'):
            return dict(
                self.default_sql,
                galera_vars=[
                    ['wsrep_on', 'ON'],
                    ['wsrep_cluster_address', 'gcomm://db1,db2,db3'],
                    ['wsrep_provider_options', 'base_dir = /var/lib/mysql/; pc.weight = %d; ' % weight],
                    ['wsrep_desync', desync],
                ],
                galera_status=[
                    ['wsrep_cluster_status', comp],
                    ['wsrep_cluster_size', str(size)],
                    ['wsrep_cluster_weight', str(total_weight)],
                    ['wsrep_local_state', state],
                    ['wsrep_local_state_comment', 'Synced' if state == '4' else 'Donor/Desynced'],
                    ['wsrep_ready', ready],
                    ['wsrep_cluster_state_uuid', uuid],
                    ['wsrep_gcomm_uuid', gcomm],
                ],
            )

        self.host_sql['db1.example'] = g_sql(weight=1, total_weight=3)
        self.host_sql['db2.example'] = g_sql(weight=1, total_weight=3, gcomm='33333333-3333-3333-3333-333333333333')
        self.host_sql['db3.example'] = g_sql(weight=1, total_weight=3, gcomm='44444444-4444-4444-4444-444444444444')
        topo_conn = self._conn_dict(group_name='gal-topo')
        ok_plan = remote_actions.plan(self._plan_payload('service_restart', connection=topo_conn), self.workspace)
        self.assertEqual(ok_plan['cluster_impact']['peers_checked'], 2)
        self.assertEqual(ok_plan['cluster_impact']['weight_after'], 2)

        # Peer desynced -> refused.
        self.host_sql['db3.example'] = g_sql(weight=1, total_weight=3, desync='ON',
                                             gcomm='44444444-4444-4444-4444-444444444444')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_desync:
            remote_actions.plan(self._plan_payload('service_restart', connection=topo_conn), self.workspace)
        self.assertEqual(ctx_desync.exception.code, 'galera_peer_unhealthy')

        # Peer down -> refused.
        self.host_sql['db3.example'] = {'down': True}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_down:
            remote_actions.plan(self._plan_payload('service_stop', connection=topo_conn), self.workspace)
        self.assertEqual(ctx_down.exception.code, 'galera_peer_unhealthy')

        # Weighted 3-node Galera: target pc.weight=2, peers 1+1 -> remaining 2*2 <= 4 -> refused.
        self.host_sql['db1.example'] = g_sql(weight=2, total_weight=4)
        self.host_sql['db2.example'] = g_sql(weight=1, total_weight=4, gcomm='33333333-3333-3333-3333-333333333333')
        self.host_sql['db3.example'] = g_sql(weight=1, total_weight=4, gcomm='44444444-4444-4444-4444-444444444444')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_wt:
            remote_actions.plan(self._plan_payload('service_restart', connection=topo_conn), self.workspace)
        self.assertEqual(ctx_wt.exception.code, 'galera_quorum_loss')

        # Stopped Galera node: Service Start refuses any saved Galera node before reading
        # gvwstate.dat and points to Start / Rejoin (R2).
        self.host_sql.clear()
        self.show_text = _show_block(active='inactive', sub='dead', pid=0, started='')
        self.default_sql = dict(self.default_sql, down=True)
        self._record_proof('p1')
        self.store.galera_node_save('p1', {
            'ssh_connection_id': self.ssh['id'],
            'sftp_state_dir': '/var/lib/mysql',
            'sudo': True,
            'install': {'kind': 'systemd', 'unit': 'mysql.service', 'state_dir': '/var/lib/mysql',
                        'datadir': '/var/lib/mysql', 'config': {'wsrep_new_cluster': False,
                                                                'wsrep_cluster_address': 'gcomm://db1,db2,db3'}},
            'install_provenance': {'gcomm_uuid': '22222222-2222-2222-2222-222222222222', 'at': '2026-12-08T10:00:00Z'},
            'bound': self.store._galera_profile_bound(self.profile),
        })
        self.sftp_files['/var/lib/mysql/grastate.dat'] = (
            b'version: 2.1\nuuid: 11111111-1111-1111-1111-111111111111\nseqno: 10\nsafe_to_bootstrap: 0\n'
        )
        self.sftp_files['/var/lib/mysql/gvwstate.dat'] = (
            b'my_uuid: 99999999-9999-9999-9999-999999999999\n'
            b'#vwbeg\nview_id: 3 99999999-9999-9999-9999-999999999999 1\nbootstrap: 0\n'
            b'member: 99999999-9999-9999-9999-999999999999 0\n#vwend\n'
        )
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_uuid:
            remote_actions.plan(self._plan_payload('service_start', connection=topo_conn), self.workspace)
        self.assertEqual(ctx_uuid.exception.code, 'galera_use_rejoin')

    def test_production_topology_promotes_development_member_typed_guard_and_gr_failover_and_nonzero_exit(self):
        # Development member in a topology with a Production peer gets Production typed_guard!
        dev_prof = self.store.save('profile', {
            'name': 'db-dev', 'host': 'db1.example', 'port': 3306, 'user': 'ops', 'type': 'development',
        }, 'p1', password='db-secret-value-42', remember=True)
        self.store.save('profile', {
            'name': 'db-prod-peer', 'host': 'db2.example', 'port': 3306, 'user': 'ops', 'type': 'production',
        }, 'p2')
        self.store.save_connection_group('mixed-topo', ['p1', 'p2'])
        self.profile = self.store.get('profile', 'p1')
        planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(planned['policy']['connection_type'], 'production')
        self.assertEqual(planned['typed_guard'], 'db-dev')
        refused = remote_actions.run(self._run_payload(planned, typed=None), self.workspace)
        self.assertEqual(refused['status'], 'refused')
        self.assertEqual(refused['outcome'], 'typed_guard')

        # Non-zero exit code from sudo/systemctl -> status='failed', outcome='error', audited 'error'.
        self.store.delete_connection_group('mixed-topo')
        self.profile = self.store.get('profile', 'p1')
        p_fail = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.write_handler = lambda argv, rec, sec, to, cancel=None, on_spawn=None: (
            on_spawn(),
            {'exit_code': 1, 'output': 'Job for mysql.service failed.\n', 'truncated': False,
             'outcome': 'error', 'reason': 'The host command exited with status 1.'},
        )[1]
        res_fail = remote_actions.run(self._run_payload(p_fail, typed=None), self.workspace)
        self.write_handler = None
        self.assertEqual(res_fail['status'], 'failed')
        self.assertEqual(res_fail['outcome'], 'error')
        self.assertEqual(self.store.audit_records()[0]['status'], 'error')

        # GR unreadable performance_schema.replication_group_members -> fail closed.
        self.default_sql['gr_vars'] = [['uuid-1', 'ON', 'OFF', 'ON', 'OFF', 'cccccccc-1111-1111-1111-111111111111', None]]
        self.default_sql['gr_members'] = ConnectorError('ERROR 1142 (42000): SELECT command denied')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_unr:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx_unr.exception.code, 'gr_unreadable')

        # GR PRIMARY -> SECONDARY switch reported on verification.
        self.default_sql['gr_members'] = [
            ['uuid-1', 'db1', 3306, 'ONLINE', 'PRIMARY'],
            ['uuid-2', 'db2', 3306, 'ONLINE', 'SECONDARY'],
            ['uuid-3', 'db3', 3306, 'ONLINE', 'SECONDARY'],
        ]
        gr_plan = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)

        def restart_gr_primary(argv, rec, sec, to, cancel=None, on_spawn=None):
            on_spawn()
            self.show_text = _show_block(pid=444, started='@1700000400')
            self.default_sql = dict(
                self.default_sql,
                identity=[['/run/mysqld/mysqld.pid', 'db1.example', '1700000410', '8.4.7']],
                uptime=[['Uptime', '10']],
                main_pid=[['444']],
                gr_members=[
                    ['uuid-1', 'db1', 3306, 'ONLINE', 'SECONDARY'],
                    ['uuid-2', 'db2', 3306, 'ONLINE', 'PRIMARY'],
                    ['uuid-3', 'db3', 3306, 'ONLINE', 'SECONDARY'],
                ],
            )
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = restart_gr_primary
        gr_res = remote_actions.run(self._run_payload(gr_plan, typed=None), self.workspace)
        self.write_handler = None
        self.assertEqual(gr_res['status'], 'done')
        self.assertEqual(gr_res['steps'][0]['verification']['state'], 'verified')
        self.assertEqual(gr_res['steps'][0]['verification']['member_role'], 'SECONDARY')
        self.assertTrue(gr_res['steps'][0]['verification']['primary_switched'])

    def test_in_process_busy_cluster_recovery_pending_claim_and_plan_read_cancel(self):
        # 1. Cross-process pending cluster_recovery galera_host_command blocks remote_actions.
        cr_audit = dbops.AuditTrail(self.store, cluster_recovery.OPERATION, 'ui', connection=self._conn_dict())
        cr_audit.attempt(['sudo -n -- systemctl start mysql.service'],
                         target={'node': 'p1', 'ssh_id': self.ssh['id']})
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_cr:
            remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        self.assertEqual(ctx_cr.exception.code, 'pending_audit')
        cr_audit.complete('ok', outcome='ok')

        # 2. In-process active run in cluster_recovery._RUNS blocks run() with audited busy refusal.
        planned = remote_actions.plan(self._plan_payload('service_restart'), self.workspace)
        run_key = remote_actions._run_key(self.workspace, 'p1')
        with cluster_recovery._RUN_LOCK:
            cluster_recovery._RUNS[run_key] = {'kind': remote_actions.OPERATION, 'event': threading.Event()}
        try:
            busy_res = remote_actions.run(self._run_payload(planned, typed='db1-prod'), self.workspace)
        finally:
            with cluster_recovery._RUN_LOCK:
                cluster_recovery._RUNS.pop(run_key, None)
        self.assertEqual(busy_res['status'], 'refused')
        self.assertEqual(busy_res['outcome'], 'busy')
        self.assertEqual(self.write_cmds, [])

        # 3. read_cancel cancels plan() before issuing any token.
        cancel = threading.Event()
        with read_cancel.scope(cancel):
            cancel.set()
            with self.assertRaises(read_cancel.CancelledRead):
                remote_actions.plan(self._plan_payload('service_restart'), self.workspace)


if __name__ == '__main__':
    unittest.main()
