"""Regression and abuse tests for Galera bootstrap, rejoin preflight, and cluster run locks (RMF-A1).

Covers:
- RMBR-A F1(a): PXC mysql@bootstrap.service checked stopped on every topology member.
- RMBR-A F1(b): Live sudo-free systemctl is-enabled -- mysql@bootstrap.service required 'disabled'.
- RMBR-A F1(c): Duplicate (ssh_id, unit) members refused; peer last_proved validated whenever present;
  peer ssh_record_hash and host_key_fingerprint bound in cluster_snapshot.
- RMBR-A F2: Bootstrap acquires topology run key and all member run keys atomically before preflight,
  plus cross-process topology-scoped pending audit claim under BEGIN IMMEDIATE.
- RMBR-A F7: Rejoin requires state_dir and grastate/gvwstate UUID proof, binds safe_to_bootstrap,
  full gvwstate view and systemd active_state in token details, and requires peer cluster state UUID.
- RMBR-A F8 gaps: T3 audit assertions and Production typed guard for single-node actions;
  T5 PXC bootstrap denied with normal-unit-only sudo and non-ALL sudo_unknown.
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
import types
import unittest
from unittest import mock

from myflames import (
    cluster_recovery,
    connector,
    dbops,
    galera_host,
    galera_recovery,
    remote_actions,
    remote_cluster_actions,
    remote_service,
    sftp,
    ssh_connections,
)
from myflames.connector import ConnectorError
from myflames.workspace_store import ENDPOINT_FIELDS, WorkspaceStore, _endpoint_fingerprint


STATE_UUID = '11111111-1111-1111-1111-111111111111'
OTHER_STATE_UUID = '22222222-2222-2222-2222-222222222222'
NIL_UUID = '00000000-0000-0000-0000-000000000000'
GCOMM_1 = 'aaaaaaa1-1111-1111-0001-111111111111'
GCOMM_2 = 'aaaaaaa2-2222-2222-0001-222222222222'
GCOMM_3 = 'aaaaaaa3-3333-3333-0001-333333333333'


def _fake_ssh_pubkey_line(host, seed):
    key_type = b'ssh-ed25519'
    raw_key = hashlib.sha256(seed).digest()
    blob = struct.pack('>I', len(key_type)) + key_type + struct.pack('>I', len(raw_key)) + raw_key
    b64 = base64.b64encode(blob).decode('ascii')
    fp = 'SHA256:' + base64.b64encode(hashlib.sha256(blob).digest()).decode('ascii').rstrip('=')
    return '%s ssh-ed25519 %s\n' % (host, b64), fp


def _show_block(unit='mariadb.service', load='loaded', active='active', sub='running',
                pid=104, started='@1700000000', frag=None,
                tstop='90s', tstart='90s', restarts=0):
    frag = frag or ('/usr/lib/systemd/system/' + unit)
    return (
        'Id=%s\nLoadState=%s\nActiveState=%s\nSubState=%s\nMainPID=%d\n'
        'ExecMainStartTimestamp=%s\nFragmentPath=%s\nNRestarts=%d\n'
        'TimeoutStopUSec=%s\nTimeoutStartUSec=%s\n'
        % (unit, load, active, sub, pid, started, frag, restarts, tstop, tstart)
    )


def _sudo_1915(verb, unit='mariadb.service', path='/usr/bin/systemctl', nopasswd=True, runas='root'):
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


def _ssh_g_output(host, port=22, user='ops', known_hosts='/tmp/kh', global_kh='/dev/null'):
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
    return ('\n'.join(lines) + '\n').encode('utf-8')


def _grastate_bytes(uuid=STATE_UUID, seqno=100, safe=0):
    return (
        '# GALERA saved state\n'
        'version: 2.1\n'
        'uuid:    %s\n'
        'seqno:   %d\n'
        'safe_to_bootstrap: %d\n'
        % (uuid, seqno, 1 if safe else 0)
    ).encode('utf-8')


def _gvwstate_bytes(my_uuid, members=(GCOMM_1, GCOMM_2, GCOMM_3), view_seq=5, bootstrap=0):
    lines = [
        'my_uuid: %s' % my_uuid,
        '#vwbeg',
        'view_id: 3 %s %d' % (members[0], view_seq),
        'bootstrap: %d' % bootstrap,
    ]
    for m in members:
        lines.append('member: %s 0' % m)
    lines.append('#vwend')
    return ('\n'.join(lines) + '\n').encode('utf-8')


def _galera_sql_state(hostname, pid, gcomm_uuid, state_uuid=STATE_UUID, cluster_size=3,
                      cluster_weight=3, pc_weight=1, comp='Primary', local_state=4,
                      comment='Synced', ready='ON', desync='OFF',
                      addr='gcomm://db1.example,db2.example,db3.example',
                      version='11.4.4-MariaDB', now='1700000100', uptime='100'):
    status = [
        ['wsrep_cluster_status', comp],
        ['wsrep_cluster_size', str(cluster_size)],
        ['wsrep_cluster_weight', str(cluster_weight)],
        ['wsrep_local_state', str(local_state)],
        ['wsrep_local_state_comment', comment],
        ['wsrep_last_committed', '100'],
        ['wsrep_ready', ready],
        ['wsrep_connected', 'ON'],
        ['wsrep_gcomm_uuid', gcomm_uuid],
        ['wsrep_local_recv_queue', '0'],
    ]
    if state_uuid is not None:
        status.append(['wsrep_cluster_state_uuid', state_uuid])
        status.append(['wsrep_local_state_uuid', state_uuid])
    return {
        'down': False,
        'identity': [['/run/mysqld/mysqld.pid', hostname, now, version]],
        'uptime': [['Uptime', uptime]],
        'main_pid': [[str(pid)]],
        'galera_vars': [
            ['wsrep_on', 'ON'],
            ['wsrep_cluster_address', addr],
            ['wsrep_provider_options', 'base_dir = /var/lib/mysql/; pc.weight = %d; ' % pc_weight],
            ['wsrep_data_home_dir', '/var/lib/mysql/'],
            ['datadir', '/var/lib/mysql/'],
            ['wsrep_desync', desync],
            ['wsrep_node_name', hostname],
        ],
        'galera_status': status,
        'gr_vars': None,
        'gr_vars_fallback': [],
        'gr_members': [],
    }


# Thread handshakes: an Event wait returns as soon as the other side sets it, so a
# long limit costs nothing when the machine is fast and keeps a loaded CI runner
# from failing the handshake itself.
_HANDSHAKE_S = 30.0
_JOIN_S = 60.0


class _FakeSqlConn(object):
    def __init__(self, owner, options):
        self.owner = owner
        self.options = dict(options)

    def __enter__(self):
        guard = getattr(self, '_login_guard', None)
        if guard is not None:
            guard()
        return self

    def __exit__(self, *unused):
        return False

    def query_rows(self, sql):
        guard = getattr(self, '_login_guard', None)
        if guard is not None:
            guard()
        host = self.options.get('host')
        state = self.owner.host_sql[host]
        if state.get('down'):
            raise ConnectorError("ERROR 2003 (HY000): Can't connect to MySQL server on '%s'" % host)
        if sql == remote_actions.SQL_PING:
            return [['1']]
        if sql == remote_service.SQL_IDENTITY:
            return state['identity']
        if sql == remote_service.SQL_UPTIME:
            return state['uptime']
        if sql == remote_service.SQL_MAIN_PID:
            return state['main_pid']
        if sql == remote_actions.SQL_GALERA_VARS:
            return state.get('galera_vars', [])
        if sql == remote_actions.SQL_GALERA_STATUS:
            return state.get('galera_status', [])
        if sql == remote_actions.SQL_GR_VARS:
            val = state.get('gr_vars')
            if val is None:
                raise ConnectorError("ERROR 1193 (HY000): Unknown system variable 'group_replication_start_on_boot'")
            return val
        if sql == remote_actions.SQL_GR_VARS_FALLBACK:
            return state.get('gr_vars_fallback', [])
        if sql == remote_actions.SQL_GR_MEMBERS:
            return state.get('gr_members', [])
        raise AssertionError('Unexpected SQL: ' + sql)


class _FakeSftpSession(object):
    def __init__(self, owner, kwargs):
        self.owner = owner
        self.kwargs = dict(kwargs)
        self.host = kwargs['spec']['ssh_host']

    def __enter__(self):
        if self.kwargs.get('before_login'):
            self.kwargs['before_login']()
        return self

    def __exit__(self, *unused):
        return False

    def read_small(self, path, limit=65536):
        files = self.owner.host_sftp.get(self.host, {})
        if path in files:
            val = files[path]
            if isinstance(val, Exception):
                raise val
            return val
        raise sftp.SftpError('No such file', reason='missing')


class BootstrapRejoinHarness(unittest.TestCase):
    """Isolated 3-node Galera/PXC harness with real store, review tokens, and allowlists."""

    GROUP_NAME = 'galera-prod'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myflames-rmfa1-')
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(os.environ, HOME=self.temp.name, USERPROFILE=self.temp.name,
                              MYFLAMES_SECRET_BACKEND='vault')
        env.start()
        self.addCleanup(env.stop)
        self.store = WorkspaceStore(Path(self.temp.name) / 'private' / 'workspace.sqlite3')
        self.workspace = types.SimpleNamespace(
            store=self.store,
            origin='http://127.0.0.1:12345',
            token='rmfa1-token',
            cookie_name='session',
            session_secret='rmfa1-session',
        )

        self.nodes = {}
        self.host_to_pid = {}
        self.host_sql = {}
        self.host_sftp = {}
        self.host_show = {}
        self.host_boot_show = {}
        self.host_boot_enabled = {}
        self.host_sudo_ok = {}
        self.host_sudo_override = {}
        self.ro_cmds = []
        self.write_cmds = []
        self.write_handler = None
        self.next_pid = 500
        self.lock = threading.Lock()

        specs = (
            ('n1', 'galera-1', 'db1.example', 'db1', 101, GCOMM_1, 'db-pass-n1', 'ssh-pass-n1'),
            ('n2', 'galera-2', 'db2.example', 'db2', 102, GCOMM_2, 'db-pass-n2', 'ssh-pass-n2'),
            ('n3', 'galera-3', 'db3.example', 'db3', 103, GCOMM_3, 'db-pass-n3', 'ssh-pass-n3'),
        )
        for pid, name, host, short_host, os_pid, gcomm, db_pw, ssh_pw in specs:
            prof = self.store.save('profile', {
                'name': name, 'host': host, 'port': 3306, 'user': 'ops', 'type': 'production',
            }, pid, password=db_pw, remember=True)
            saved_ssh = ssh_connections.save(self.store, {
                'connection': {'name': name + ' SSH', 'host': host, 'port': 22, 'user': 'ops', 'auth': 'password'},
                'secret': ssh_pw,
            })['connection']
            ssh = ssh_connections.get(self.store, saved_ssh['id'])
            kh_path = Path(ssh['_known_hosts'])
            kh_path.parent.mkdir(parents=True, exist_ok=True)
            kh_line, fp = _fake_ssh_pubkey_line(host, seed=('seed-' + pid).encode('ascii'))
            existing = kh_path.read_text(encoding='utf-8') if kh_path.exists() else ''
            kh_path.write_text(existing + kh_line, encoding='utf-8')
            os.chmod(kh_path, 0o600)
            link = self.store.remote_access_save(pid, {'ssh_connection_id': ssh['id'], 'unit': 'mariadb.service'})
            self.nodes[pid] = {
                'id': pid, 'name': name, 'host': host, 'short_host': short_host,
                'os_pid': os_pid, 'gcomm': gcomm, 'db_pw': db_pw, 'ssh_pw': ssh_pw,
                'profile': prof, 'ssh': ssh, 'kh_path': kh_path, 'kh_line': kh_line,
                'fp': fp, 'link': link, 'unit': 'mariadb.service',
            }
            self.host_to_pid[host] = pid
            self.host_sql[host] = _galera_sql_state(host, os_pid, gcomm)
            self.host_sftp[host] = {
                '/etc/hostname': (short_host + '\n').encode('utf-8'),
                '/run/mysqld/mysqld.pid': ('%d\n' % os_pid).encode('utf-8'),
                '/var/lib/mysql/grastate.dat': _grastate_bytes(STATE_UUID, 100, safe=0),
            }
            self.host_show[host] = _show_block(unit='mariadb.service', pid=os_pid, started='@1700000000')
            self.host_boot_show[host] = _show_block(
                unit='mysql@bootstrap.service', active='inactive', sub='dead', pid=0, started='')
            # Real Linux systemd returns exit_code=1 with stdout 'disabled\n' for a disabled unit.
            self.host_boot_enabled[host] = {
                'exit_code': 1, 'output': 'disabled\n', 'truncated': False, 'outcome': 'error', 'reason': None,
            }
            self.host_sudo_ok[host] = {'restart', 'start', 'stop', 'restart_all', 'galera_new_cluster'}

        self.store.save_connection_group(self.GROUP_NAME, ['n1', 'n2', 'n3'])
        for pid in ('n1', 'n2', 'n3'):
            self.nodes[pid]['profile'] = self.store.get('profile', pid)
            self._save_galera_node(pid)
            self._record_proof(pid)

        self.patchers = [
            mock.patch.object(remote_cluster_actions, 'VERIFY_POLL_S', 0.01),
            mock.patch.object(remote_cluster_actions, 'VERIFY_TIMEOUT_S', 0.25),
            mock.patch.object(remote_cluster_actions, 'VERIFY_GALERA_TIMEOUT_S', 0.25),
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

    def _save_galera_node(self, pid, engine='mariadb', product='galera', unit='mariadb.service',
                          config_overrides=None, gcomm=None, state_dir='/var/lib/mysql'):
        info = self.nodes[pid]
        cfg = {
            'wsrep_cluster_address': 'gcomm://db1.example,db2.example,db3.example',
            'wsrep_new_cluster': False,
            'pc.ignore_sb': False,
            'pc.ignore_quorum': False,
            'pc.recovery': False,
        }
        if config_overrides:
            cfg.update(config_overrides)
        install = {
            'kind': 'systemd',
            'engine': engine,
            'product': product,
            'unit': unit,
            'datadir': '/var/lib/mysql',
            'os_user': 'mysql',
            'config': cfg,
        }
        if state_dir is not None:
            install['state_dir'] = state_dir
        record = {
            'ssh_connection_id': info['ssh']['id'],
            'sudo': True,
            'install': install,
            'install_provenance': {
                'at': '2026-12-08T10:00:00+00:00',
                'sql_at': '2026-12-08T10:00:00+00:00',
            },
        }
        if state_dir is not None:
            record['sftp_state_dir'] = state_dir
        if gcomm is not None:
            record['install_provenance']['gcomm_uuid'] = gcomm
        elif gcomm is None and 'gcomm' in info:
            record['install_provenance']['gcomm_uuid'] = info['gcomm']
        self.store.galera_node_save(pid, record)

    def _configure_pxc_cluster(self):
        for pid in ('n1', 'n2', 'n3'):
            self.nodes[pid]['unit'] = 'mysql.service'
            cur = self.store.remote_access_get(pid)
            self.store.remote_access_save(
                pid, {'ssh_connection_id': self.nodes[pid]['ssh']['id'], 'unit': 'mysql.service'},
                expect_revision=cur['revision'],
            )
            self._record_proof(pid, unit='mysql.service')
            self._save_galera_node(
                pid, engine='mysql', product='pxc', unit='mysql.service',
                config_overrides={'bootstrap_unit': 'mysql@bootstrap.service', 'bootstrap_enabled': False},
            )
            host = self.nodes[pid]['host']
            self.host_sudo_ok[host] = {'restart', 'start', 'stop', ('start', 'mysql@bootstrap.service')}

    def _record_proof(self, pid, **overrides):
        info = self.nodes[pid]
        cur = self.store.remote_access_get(pid)
        proof = {
            'proved_at': '2026-12-08T10:00:00+00:00',
            'endpoint_fingerprint': _endpoint_fingerprint(self.store.get('profile', pid)),
            'ssh_connection_id': info['ssh']['id'],
            'unit': info['unit'],
            'host_key_fingerprint': info['fp'],
            'hostname': info['short_host'],
        }
        proof.update(overrides)
        return self.store.remote_access_record_proof(pid, proof, expect_revision=cur['revision'])

    def _conn_dict(self, pid='n1', group_name=GROUP_NAME, **extra):
        prof = self.store.get('profile', pid)
        out = {k: prof[k] for k in ENDPOINT_FIELDS if k in prof}
        out['profile_id'] = pid
        if group_name is not None:
            out['group_name'] = group_name
        out.update(extra)
        return out

    def _plan_payload(self, action, pid='n1', connection=None, options=None):
        return {
            'connection': connection if connection is not None else self._conn_dict(pid),
            'profile_id': pid,
            'action': action,
            'options': {} if options is None else options,
        }

    def _run_payload(self, planned, typed=None, connection=None, options=None):
        return {
            'connection': connection if connection is not None else self._conn_dict(planned['profile_id']),
            'profile_id': planned['profile_id'],
            'action': planned['action'],
            'options': {} if options is None else options,
            'review_token': planned['review_token'],
            'typed': typed,
            'progress_id': planned['progress_id'],
        }

    def _stop_node(self, pid, seqno=100, safe=0, state_uuid=STATE_UUID, gvwstate=None, active='inactive', sub='dead'):
        info = self.nodes[pid]
        host = info['host']
        self.host_sql[host] = {'down': True}
        self.host_show[host] = _show_block(unit=info['unit'], active=active, sub=sub, pid=0, started='')
        self.host_sftp[host]['/var/lib/mysql/grastate.dat'] = _grastate_bytes(state_uuid, seqno, safe=safe)
        if gvwstate is not None:
            self.host_sftp[host]['/var/lib/mysql/gvwstate.dat'] = gvwstate
        else:
            self.host_sftp[host].pop('/var/lib/mysql/gvwstate.dat', None)

    def _fake_ssh_options(self, record, has_secret=False, binary=None, host_key_alias=None, pin_known_hosts=False):
        opts = ['-o', 'StrictHostKeyChecking=yes', '-o', 'UserKnownHostsFile=%s' % record['_known_hosts']]
        if pin_known_hosts:
            opts += ['-o', 'GlobalKnownHostsFile=/dev/null', '-o', 'HostKeyAlias=%s' % host_key_alias]
        return opts

    def _fake_local_ssh_tool(self, argv, timeout, **kwargs):
        exe = os.path.basename(argv[0])
        if exe == 'ssh':
            host = argv[argv.index('--') + 1] if '--' in argv else argv[-1]
            pid = self.host_to_pid[host]
            info = self.nodes[pid]
            kh = str(info['kh_path'])
            out = _ssh_g_output(
                host=host, port=info['ssh'].get('port') or 22, user=info['ssh']['user'],
                known_hosts=kh, global_kh='/dev/null',
            )
            return subprocess.CompletedProcess(argv, 0, out, b'')
        if exe == 'ssh-keygen':
            alias = argv[argv.index('-F') + 1]
            kh_file = Path(argv[argv.index('-f') + 1])
            lines = [line for line in kh_file.read_text(encoding='utf-8').splitlines(True)
                     if line.startswith(alias + ' ') or line.startswith('@')]
            return subprocess.CompletedProcess(argv, 0, ''.join(lines).encode('utf-8'), b'')
        raise AssertionError('Unexpected local tool: %r' % (argv,))

    def _fake_host_run(self, argv, record, secret, timeout_s, cancel=None, cap=1 << 20,
                       host_key_alias=None, on_spawn=None, read_only=False, before_login=None,
                       remote_action=False):
        galera_host._command(argv, read_only=read_only, remote_action=remote_action)
        host = record['host']
        pid = self.host_to_pid[host]
        info = self.nodes[pid]
        if read_only:
            if before_login:
                before_login()
            with self.lock:
                self.ro_cmds.append((host, list(argv)))
            if argv == ['systemctl', 'is-enabled', '--', galera_host.BOOTSTRAP_UNIT]:
                return dict(self.host_boot_enabled[host])
            if argv[0] == 'systemctl' and argv[1] == 'show':
                if argv[-1] == galera_host.BOOTSTRAP_UNIT:
                    return {'exit_code': 0, 'output': self.host_boot_show[host], 'truncated': False, 'outcome': 'ok', 'reason': None}
                return {'exit_code': 0, 'output': self.host_show[host], 'truncated': False, 'outcome': 'ok', 'reason': None}
            if argv == ['sudo', '-n', '-l', '-l', '--', 'galera_new_cluster']:
                ov = self.host_sudo_override.get((host, 'galera_new_cluster'))
                if ov is not None:
                    return dict(ov)
                if 'galera_new_cluster' in self.host_sudo_ok[host]:
                    return {'exit_code': 0, 'output': _sudo_1915('galera_new_cluster'),
                            'truncated': False, 'outcome': 'ok', 'reason': None}
                return {'exit_code': 1, 'output': 'sudo: a password is required\n',
                        'truncated': False, 'outcome': 'error', 'reason': None}
            if argv[:6] == ['sudo', '-n', '-l', '-l', '--', 'systemctl']:
                if len(argv) == 9 and argv[6:8] == ['start', '--no-block']:
                    verb, cmd_verb, unit = 'restart_all', 'start --no-block', argv[8]
                else:
                    verb, cmd_verb, unit = argv[6], argv[6], argv[7]
                ov = self.host_sudo_override.get((host, verb, unit)) or self.host_sudo_override.get((host, verb))
                if ov is not None:
                    return dict(ov)
                # Keep mysql@bootstrap.service sudo distinct from normal unit sudo!
                if unit == galera_host.BOOTSTRAP_UNIT:
                    ok = (verb, unit) in self.host_sudo_ok[host]
                else:
                    ok = (verb, unit) in self.host_sudo_ok[host] or verb in self.host_sudo_ok[host]
                if ok:
                    return {'exit_code': 0, 'output': _sudo_1915(cmd_verb, unit),
                            'truncated': False, 'outcome': 'ok', 'reason': None}
                return {'exit_code': 1, 'output': 'sudo: a password is required\n',
                        'truncated': False, 'outcome': 'error', 'reason': None}
            raise AssertionError('Unexpected read-only command: %r' % (argv,))

        self.assertIs(remote_action, True)
        if cancel is not None and cancel.is_set():
            return {'exit_code': None, 'output': '', 'truncated': False, 'outcome': 'error',
                    'reason': 'Cancelled before SSH started; nothing was run.'}
        if cancel is not None and cancel.is_set():
            return {'exit_code': None, 'output': '', 'truncated': False, 'outcome': 'error',
                    'reason': 'Cancelled before SSH started; nothing was run.'}
        with self.lock:
            self.write_cmds.append((host, list(argv), timeout_s, host_key_alias))
        if self.write_handler is not None:
            return self.write_handler(host, argv, record, secret, timeout_s, cancel=cancel, on_spawn=on_spawn)
        if on_spawn is not None:
            on_spawn()
        with self.lock:
            self.next_pid += 1
            new_pid = self.next_pid
        new_started = '@1700000200'
        if argv == ['sudo', '-n', '--', 'galera_new_cluster']:
            self.host_show[host] = _show_block(unit='mariadb.service', pid=new_pid, started=new_started)
            self.host_sql[host] = _galera_sql_state(
                host, new_pid, info['gcomm'], state_uuid=STATE_UUID, cluster_size=1, cluster_weight=1,
                now='1700000205', uptime='5')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = ('%d\n' % new_pid).encode('utf-8')
        elif argv == ['sudo', '-n', '--', 'systemctl', 'start', galera_host.BOOTSTRAP_UNIT]:
            self.host_boot_show[host] = _show_block(unit=galera_host.BOOTSTRAP_UNIT, pid=new_pid, started=new_started)
            self.host_sql[host] = _galera_sql_state(
                host, new_pid, info['gcomm'], state_uuid=STATE_UUID, cluster_size=1, cluster_weight=1,
                version='8.0.39-30.1', now='1700000205', uptime='5')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = ('%d\n' % new_pid).encode('utf-8')
        elif argv[:5] == ['sudo', '-n', '--', 'systemctl', 'start']:
            unit = argv[6] if len(argv) == 7 and argv[5] == '--no-block' else argv[5]
            self.host_show[host] = _show_block(unit=unit, pid=new_pid, started=new_started)
            self.host_sql[host] = _galera_sql_state(
                host, new_pid, info['gcomm'], state_uuid=STATE_UUID, cluster_size=3, cluster_weight=3,
                now='1700000205', uptime='5')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = ('%d\n' % new_pid).encode('utf-8')
        return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

    def _assert_audited_refusal(self, res, expected_outcome):
        self.assertEqual(res['status'], 'refused')
        self.assertEqual(res['outcome'], expected_outcome)
        self.assertIsNotNone(res['audit_id'])
        row = next((r for r in self.store.audit_records() if r['id'] == res['audit_id']), None)
        self.assertIsNotNone(row)
        self.assertEqual(row['operation'], 'remote_cluster_action')
        self.assertEqual(row['status'], 'refused')
        self.assertEqual(row['outcome'], expected_outcome)


class RMBR_A_F1_BootstrapPreflightTests(BootstrapRejoinHarness):
    """Tests for RMBR-A F1(a), F1(b), and F1(c)."""

    def test_f1a_pxc_peer_running_or_activating_bootstrap_unit_refuses(self):
        self._configure_pxc_cluster()
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=290, safe=0)
        self._stop_node('n3', seqno=295, safe=0)

        for state, sub, pid in (
            ('activating', 'start', 444),
            ('active', 'running', 445),
            ('active', 'running', 0),
            ('deactivating', 'stop', 0),
        ):
            with self.subTest(state=state, pid=pid):
                self.host_boot_show['db2.example'] = _show_block(
                    unit='mysql@bootstrap.service', active=state, sub=sub, pid=pid, started='@1700000100')
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                    remote_cluster_actions.plan(
                        self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
                        self.workspace,
                    )
                self.assertEqual(ctx.exception.code, 'galera_node_running')
                self.assertIn('mysql@bootstrap.service', str(ctx.exception))

    def test_f1b_pxc_live_is_enabled_required_disabled_even_when_stored_false(self):
        self._configure_pxc_cluster()
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=290, safe=0)
        self._stop_node('n3', seqno=295, safe=0)

        # Even though stored bootstrap_enabled is False, any non-'disabled' live result must refuse.
        bad_results = (
            ('enabled', {'exit_code': 0, 'output': 'enabled\n', 'truncated': False, 'outcome': 'ok', 'reason': None}),
            ('enabled_runtime', {'exit_code': 0, 'output': 'enabled-runtime\n', 'truncated': False, 'outcome': 'ok', 'reason': None}),
            ('static', {'exit_code': 0, 'output': 'static\n', 'truncated': False, 'outcome': 'ok', 'reason': None}),
            ('indirect', {'exit_code': 0, 'output': 'indirect\n', 'truncated': False, 'outcome': 'ok', 'reason': None}),
            ('masked', {'exit_code': 1, 'output': 'masked\n', 'truncated': False, 'outcome': 'error', 'reason': None}),
            ('empty', {'exit_code': 1, 'output': '\n', 'truncated': False, 'outcome': 'error', 'reason': None}),
            ('multiline', {'exit_code': 1, 'output': 'Warning\ndisabled\n', 'truncated': False, 'outcome': 'error', 'reason': None}),
            ('exit_4', {'exit_code': 4, 'output': 'disabled\n', 'truncated': False, 'outcome': 'error', 'reason': None}),
        )
        for label, result in bad_results:
            with self.subTest(label=label):
                self.ro_cmds.clear()
                self.host_boot_enabled['db1.example'] = result
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                    remote_cluster_actions.plan(
                        self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
                        self.workspace,
                    )
                self.assertEqual(ctx.exception.code, 'pxc_bootstrap_enabled')
                self.assertIn(
                    ('db1.example', ['systemctl', 'is-enabled', '--', 'mysql@bootstrap.service']),
                    self.ro_cmds,
                )

        # Live 'disabled\n' with real systemd exit_code=1 succeeds at plan and run,
        # and flipping to 'enabled\n' between plan and run refuses without spawning.
        self.host_boot_enabled['db1.example'] = {
            'exit_code': 1, 'output': 'disabled\n', 'truncated': False, 'outcome': 'error', 'reason': None,
        }
        planned = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
            self.workspace,
        )
        self.host_boot_enabled['db1.example'] = {
            'exit_code': 0, 'output': 'enabled\n', 'truncated': False, 'outcome': 'ok', 'reason': None,
        }
        drifted = remote_cluster_actions.run(
            self._run_payload(planned, typed='galera-1', options={'ack': True}),
            self.workspace,
        )
        self._assert_audited_refusal(drifted, 'pxc_bootstrap_enabled')
        self.assertEqual(self.write_cmds, [])

        # Restore disabled -> run succeeds cleanly.
        self.host_boot_enabled['db1.example'] = {
            'exit_code': 1, 'output': 'disabled\n', 'truncated': False, 'outcome': 'error', 'reason': None,
        }
        planned_ok = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
            self.workspace,
        )
        res_ok = remote_cluster_actions.run(
            self._run_payload(planned_ok, typed='galera-1', options={'ack': True}),
            self.workspace,
        )
        self.assertEqual(res_ok['status'], 'done')
        self.assertEqual(res_ok['steps'][0]['verification']['state'], 'verified')

    def test_f1c_duplicate_ssh_unit_refused(self):
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=290, safe=0)
        self._stop_node('n3', seqno=295, safe=0)
        # Point n3 at n2's SSH connection and unit.
        cur = self.store.remote_access_get('n3')
        self.store.remote_access_save(
            'n3', {'ssh_connection_id': self.nodes['n2']['ssh']['id'], 'unit': 'mariadb.service'},
            expect_revision=cur['revision'],
        )
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
                self.workspace,
            )
        self.assertEqual(ctx.exception.code, 'duplicate_host_target')

        # Two distinct SSH connection IDs pointing to the same (host, port, unit) are also refused.
        dup_ssh = ssh_connections.save(self.store, {
            'connection': {'name': 'galera-2 SSH dup', 'host': 'db2.example', 'port': 22, 'user': 'ops', 'auth': 'password'},
            'secret': self.nodes['n2']['ssh_pw'],
        })['connection']
        cur = self.store.remote_access_get('n3')
        self.store.remote_access_save(
            'n3', {'ssh_connection_id': dup_ssh['id'], 'unit': 'mariadb.service'},
            expect_revision=cur['revision'],
        )
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx2:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
                self.workspace,
            )
        self.assertEqual(ctx2.exception.code, 'duplicate_host_target')

    def test_f1c_peer_last_proved_validated_even_when_hostname_unreadable(self):
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=290, safe=0)
        self._stop_node('n3', seqno=295, safe=0)
        # Make /etc/hostname unreadable on peer n2 AND give n2 a mismatched saved host_key_fingerprint.
        self.host_sftp['db2.example'].pop('/etc/hostname', None)
        self._record_proof('n2', host_key_fingerprint=self.nodes['n1']['fp'])
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
                self.workspace,
            )
        self.assertEqual(ctx.exception.code, 'proof_mismatch')

        # Even with matching host_key_fingerprint, missing live /etc/hostname when saved_lp recorded hostname refuses.
        self._record_proof('n2', host_key_fingerprint=self.nodes['n2']['fp'], hostname='db2')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
                self.workspace,
            )
        self.assertEqual(ctx.exception.code, 'proof_mismatch')

    def test_f1c_peer_ssh_record_hash_and_host_key_fingerprint_bound_in_cluster_snapshot(self):
        self._stop_node('n1', seqno=300, safe=1)
        # n2 keeps a gvwstate.dat naming its saved communication UUID: that is its host proof
        # (SEC N2), so a proof-less peer still plans and ONLY cluster_snapshot catches drift.
        self._stop_node('n2', seqno=290, safe=0, gvwstate=_gvwstate_bytes(GCOMM_2))
        self._stop_node('n3', seqno=295, safe=0)
        # Clear peer n2's last_proved so ONLY cluster_snapshot catches peer SSH/host-key drift.
        cur = self.store.remote_access_get('n2')
        self.store.remote_access_delete('n2', expect_revision=cur['revision'])
        self.store.remote_access_save(
            'n2', {'ssh_connection_id': self.nodes['n2']['ssh']['id'], 'unit': 'mariadb.service'})

        # 1. Peer SSH record edited (does not bump remote_access.revision) between plan and run -> review mismatch!
        p1 = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
            self.workspace,
        )
        ssh2 = self.nodes['n2']['ssh']
        ssh_connections.save(self.store, {
            'connection': {
                'id': ssh2['id'], 'name': 'galera-2 SSH renamed', 'host': ssh2['host'],
                'port': ssh2['port'], 'user': ssh2['user'], 'auth': 'password',
            },
            'secret': self.nodes['n2']['ssh_pw'],
        })
        r1 = remote_cluster_actions.run(
            self._run_payload(p1, typed='galera-1', options={'ack': True}),
            self.workspace,
        )
        self._assert_audited_refusal(r1, 'review')
        self.assertEqual(self.write_cmds, [])

        # 2. Peer host-key fingerprint rotated in known_hosts between plan and run -> review mismatch!
        p2 = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
            self.workspace,
        )
        new_line, _fp = _fake_ssh_pubkey_line('db2.example', seed=b'rotated-peer-key')
        kh2 = self.nodes['n2']['kh_path']
        rest = [l for l in kh2.read_text(encoding='utf-8').splitlines(True) if not l.startswith('db2.example ')]
        kh2.write_text(''.join(rest) + new_line, encoding='utf-8')
        r2 = remote_cluster_actions.run(
            self._run_payload(p2, typed='galera-1', options={'ack': True}),
            self.workspace,
        )
        self._assert_audited_refusal(r2, 'review')
        self.assertEqual(self.write_cmds, [])


class RMBR_A_F2_BootstrapConcurrencyTests(BootstrapRejoinHarness):
    """Tests for RMBR-A F2: topology run lock and topology-scoped pending claim."""

    def test_f2_two_concurrent_bootstraps_on_tied_seqno_nodes_exactly_one_spawns(self):
        # n1 and n2 are tied at highest seqno=300 and both have safe_to_bootstrap=1.
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=300, safe=1)
        self._stop_node('n3', seqno=290, safe=0)

        p1 = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
            self.workspace,
        )
        p2 = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}),
            self.workspace,
        )

        # Hold the winning bootstrap inside its SSH write so both threads definitely overlap.
        in_write = threading.Event()
        release_write = threading.Event()
        start_barrier = threading.Barrier(2)

        def slow_bootstrap(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            in_write.set()
            release_write.wait(_HANDSHAKE_S)
            info = self.nodes[self.host_to_pid[host]]
            self.host_show[host] = _show_block(unit='mariadb.service', pid=701, started='@1700000200')
            self.host_sql[host] = _galera_sql_state(
                host, 701, info['gcomm'], state_uuid=STATE_UUID, cluster_size=1, cluster_weight=1,
                now='1700000205', uptime='5')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = b'701\n'
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = slow_bootstrap
        results = {}

        def run_one(pid, planned, typed):
            start_barrier.wait(_HANDSHAKE_S)
            results[pid] = remote_cluster_actions.run(
                self._run_payload(planned, typed=typed, options={'ack': True}),
                self.workspace,
            )

        t1 = threading.Thread(target=run_one, args=('n1', p1, 'galera-1'), daemon=True)
        t2 = threading.Thread(target=run_one, args=('n2', p2, 'galera-2'), daemon=True)
        t1.start()
        t2.start()
        try:
            self.assertTrue(in_write.wait(_HANDSHAKE_S), 'no bootstrap reached its SSH write')
        finally:
            release_write.set()
        t1.join(_JOIN_S)
        t2.join(_JOIN_S)
        self.assertFalse(t1.is_alive() or t2.is_alive(), 'a run did not finish after the release')
        self.assertEqual(len(results), 2, 'a run thread raised')

        self.assertEqual(len(self.write_cmds), 1)
        statuses = sorted(r['status'] for r in results.values())
        self.assertEqual(statuses, ['done', 'refused'])
        loser = next(r for r in results.values() if r['status'] == 'refused')
        self._assert_audited_refusal(loser, 'busy')

    def test_f2_bootstrap_races_peer_service_start_mutually_exclusive(self):
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=290, safe=0)
        self._stop_node('n3', seqno=280, safe=0)

        p_boot = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
            self.workspace,
        )
        # Simulate an active service_start already holding peer n2's _run_key.
        peer_key = remote_actions._run_key(self.workspace, 'n2')
        with cluster_recovery._RUN_LOCK:
            cluster_recovery._RUNS[peer_key] = {
                'owner': ('profile', 'n2', ()),
                'profile_id': 'n2',
                'progress_id': 'c' * 32,
                'event': threading.Event(),
                'kind': remote_actions.OPERATION,
            }
        try:
            res = remote_cluster_actions.run(
                self._run_payload(p_boot, typed='galera-1', options={'ack': True}),
                self.workspace,
            )
        finally:
            with cluster_recovery._RUN_LOCK:
                cluster_recovery._RUNS.pop(peer_key, None)
        self._assert_audited_refusal(res, 'busy')
        self.assertEqual(self.write_cmds, [])

    def test_f2_cross_process_topology_scoped_pending_claim_blocks_peer_bootstrap_and_rejoin(self):
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=300, safe=1)
        self._stop_node('n3', seqno=290, safe=0)

        # Plan on both tied nodes.
        p1 = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
            self.workspace,
        )
        p2 = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}),
            self.workspace,
        )

        # Simulate Process 1 writing its pending claim and pausing before finishing,
        # while Process 2 (different process, so separate in-memory _RUNS) tries to bootstrap n2.
        p1_claimed = threading.Event()
        release_p1 = threading.Event()

        def hold_during_spawn(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            p1_claimed.set()
            release_p1.wait(_HANDSHAKE_S)
            info = self.nodes[self.host_to_pid[host]]
            self.host_show[host] = _show_block(unit='mariadb.service', pid=702, started='@1700000200')
            self.host_sql[host] = _galera_sql_state(
                host, 702, info['gcomm'], state_uuid=STATE_UUID, cluster_size=1, cluster_weight=1,
                now='1700000205', uptime='5')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = b'702\n'
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = hold_during_spawn
        out_p1 = []
        t1 = threading.Thread(
            target=lambda: out_p1.append(remote_cluster_actions.run(
                self._run_payload(p1, typed='galera-1', options={'ack': True}), self.workspace)),
            daemon=True,
        )
        t1.start()
        try:
            self.assertTrue(p1_claimed.wait(_HANDSHAKE_S), 'the first run never claimed its attempt')

            # Verify the pending audit row carries a topology claim, then clear in-memory _RUNS
            # to simulate a second OS process hitting the same SQLite store.
            pending_rows = self.store.audit_records(status='pending')
            self.assertEqual(len(pending_rows), 1)
            self.assertTrue(pending_rows[0]['target'].get('topology_claim'))

            saved_runs = {}
            with cluster_recovery._RUN_LOCK:
                saved_runs.update(cluster_recovery._RUNS)
                cluster_recovery._RUNS.clear()
            try:
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_plan:
                    remote_cluster_actions.plan(
                        self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}),
                        self.workspace,
                    )
                self.assertEqual(ctx_plan.exception.code, 'pending_audit')

                r2 = remote_cluster_actions.run(
                    self._run_payload(p2, typed='galera-2', options={'ack': True}),
                    self.workspace,
                )
                self._assert_audited_refusal(r2, 'pending_audit')

                # Rejoin on peer n3 is also blocked by the topology-scoped pending claim.
                self.host_sql['db1.example'] = _galera_sql_state('db1.example', 702, GCOMM_1, cluster_size=1, cluster_weight=1)
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_rejoin:
                    remote_cluster_actions.plan(
                        self._plan_payload('galera_rejoin', pid='n3'),
                        self.workspace,
                    )
                self.assertEqual(ctx_rejoin.exception.code, 'pending_audit')
            finally:
                with cluster_recovery._RUN_LOCK:
                    cluster_recovery._RUNS.update(saved_runs)
        finally:
            release_p1.set()
        t1.join(_JOIN_S)
        self.assertFalse(t1.is_alive(), 'the first run did not finish after the release')
        self.assertEqual(len(out_p1), 1, 'the first run thread raised')

        self.assertEqual(len(self.write_cmds), 1)
        self.assertEqual(out_p1[0]['status'], 'done')

    def test_f2_begin_immediate_topology_claim_race_and_acknowledge_cleanup(self):
        # 1. Verify an abandoned bootstrap topology claim is cleared by acknowledge after timeout.
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=300, safe=1)
        self._stop_node('n3', seqno=290, safe=0)
        p1 = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
            self.workspace,
        )
        p2 = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}),
            self.workspace,
        )

        # Simulate two separate processes (no shared _RUNS) racing right into _claim_cluster_attempt.
        barrier = threading.Barrier(2)
        orig_claim = remote_cluster_actions._claim_cluster_attempt

        def racing_claim(*args, **kwargs):
            barrier.wait(_HANDSHAKE_S)
            return orig_claim(*args, **kwargs)

        def fake_bootstrap_write(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            info = self.nodes[self.host_to_pid[host]]
            self.host_show[host] = _show_block(unit='mariadb.service', pid=705, started='@1700000200')
            self.host_sql[host] = _galera_sql_state(
                host, 705, info['gcomm'], state_uuid=STATE_UUID, cluster_size=1, cluster_weight=1,
                now='1700000205', uptime='5')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = b'705\n'
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = fake_bootstrap_write
        # Give each thread an isolated _RUNS dict to simulate two independent OS processes
        # sharing the same SQLite workspace database.
        tl = threading.local()

        class _ProcessIsolatedRuns(dict):
            def _mine(self):
                d = getattr(tl, 'runs', None)
                if d is None:
                    d = {}
                    tl.runs = d
                return d
            def __contains__(self, k): return k in self._mine()
            def __getitem__(self, k): return self._mine()[k]
            def __setitem__(self, k, v): self._mine()[k] = v
            def pop(self, k, *a): return self._mine().pop(k, *a)
            def get(self, k, default=None): return self._mine().get(k, default)
            def clear(self): self._mine().clear()

        results = {}
        with mock.patch.object(cluster_recovery, '_RUNS', _ProcessIsolatedRuns()), \
                mock.patch.object(remote_cluster_actions, '_claim_cluster_attempt', side_effect=racing_claim):
            t1 = threading.Thread(
                target=lambda: results.__setitem__('n1', remote_cluster_actions.run(
                    self._run_payload(p1, typed='galera-1', options={'ack': True}), self.workspace)),
                daemon=True,
            )
            t2 = threading.Thread(
                target=lambda: results.__setitem__('n2', remote_cluster_actions.run(
                    self._run_payload(p2, typed='galera-2', options={'ack': True}), self.workspace)),
                daemon=True,
            )
            t1.start()
            t2.start()
            t1.join(_JOIN_S)
            t2.join(_JOIN_S)
            self.assertFalse(t1.is_alive() or t2.is_alive(), 'a racing run did not finish')
        self.assertEqual(len(results), 2, 'a racing run thread raised')

        self.assertEqual(len(self.write_cmds), 1)
        self.assertEqual(sorted(r['status'] for r in results.values()), ['done', 'refused'])
        loser = next(r for r in results.values() if r['status'] == 'refused')
        self._assert_audited_refusal(loser, 'pending_audit')

        # 2. Abandoned bootstrap topology claim clears cleanly via acknowledge() after timeout.
        self._stop_node('n1', seqno=310, safe=1)
        self._stop_node('n2', seqno=300, safe=0)
        self._stop_node('n3', seqno=290, safe=0)
        stale = dbops.AuditTrail(
            self.store, remote_cluster_actions.OPERATION, 'ui',
            connection=self._conn_dict('n1'), safety={'type': 'production', 'read_only': False},
        )
        old_ts = (datetime.datetime.now(datetime.timezone.utc)
                  - datetime.timedelta(seconds=3000)).isoformat()
        stale.attempt(
            ['sudo -n -- galera_new_cluster'],
            target={
                'action': 'galera_bootstrap',
                'profile_id': 'n1',
                'unit': 'mariadb.service',
                'ssh_id': self.nodes['n1']['ssh']['id'],
                'topology_claim': remote_cluster_actions._topology_claim_id(self.workspace, self.GROUP_NAME),
                'group_name': self.GROUP_NAME,
                'member_profile_ids': ['n1', 'n2', 'n3'],
                'spawned_at': old_ts,
            },
        )
        conn = self.store._transaction()
        try:
            conn.execute('UPDATE audit SET attempted_at = ? WHERE id = ?', (old_ts, stale.id))
            conn.execute('COMMIT')
        finally:
            conn.close()
        ack = remote_cluster_actions.acknowledge(
            {'connection': self._conn_dict('n1'), 'profile_id': 'n1'}, self.workspace)
        self.assertTrue(ack['acknowledged'])
        self.assertEqual(ack['audit_id'], stale.id)
        # After acknowledgement, bootstrap plan succeeds again.
        p_after = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
            self.workspace,
        )
        self.assertEqual(p_after['action'], 'galera_bootstrap')


class RMBR_A_F7_RejoinPreflightAndBindingTests(BootstrapRejoinHarness):
    """Tests for RMBR-A F7: rejoin state_dir/UUID proof, token binding, and peer UUID."""

    def _setup_rejoin_ready(self, target_seqno=90, target_safe=0, target_uuid=STATE_UUID, gvwstate=None):
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2, cluster_weight=2)
        self._stop_node('n3', seqno=target_seqno, safe=target_safe, state_uuid=target_uuid, gvwstate=gvwstate)

    def test_f7_rejoin_requires_state_dir_and_grastate_or_gvwstate_uuid_proof(self):
        self._setup_rejoin_ready()

        # 1. Missing galera_node record -> incomplete_inventory.
        self.store.galera_node_delete('n3')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'incomplete_inventory')

        # 2. galera_node present without state_dir -> incomplete_inventory.
        self._save_galera_node('n3', state_dir=None)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'incomplete_inventory')

        # 3. state_dir present, grastate.dat missing -> galera_state_unreadable.
        self._save_galera_node('n3', state_dir='/var/lib/mysql')
        self.host_sftp['db3.example'].pop('/var/lib/mysql/grastate.dat', None)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_state_unreadable')

        # 4. No gvwstate.dat AND grastate.dat has nil UUID -> galera_uuid_mismatch.
        self._setup_rejoin_ready(target_seqno=-1, target_uuid=NIL_UUID, gvwstate=None)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_uuid_mismatch')

        # 5. No gvwstate.dat AND grastate.dat has another cluster's UUID -> galera_uuid_mismatch.
        self._setup_rejoin_ready(target_seqno=90, target_uuid=OTHER_STATE_UUID, gvwstate=None)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_uuid_mismatch')

        # 6. gvwstate.dat present while saved gcomm_uuid is None -> galera_uuid_mismatch.
        self.store.galera_node_save('n3', {
            'ssh_connection_id': self.nodes['n3']['ssh']['id'],
            'sftp_state_dir': '/var/lib/mysql',
            'sudo': True,
            'install': {
                'kind': 'systemd', 'engine': 'mariadb', 'product': 'galera',
                'unit': 'mariadb.service', 'datadir': '/var/lib/mysql',
                'state_dir': '/var/lib/mysql', 'os_user': 'mysql',
                'config': {'wsrep_cluster_address': 'gcomm://db1.example,db2.example,db3.example'},
            },
            'install_provenance': {'at': '2026-12-08T10:00:00+00:00'},
        })
        self._setup_rejoin_ready(target_seqno=-1, target_uuid=NIL_UUID, gvwstate=_gvwstate_bytes(GCOMM_3))
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_uuid_mismatch')

        # 7. gvwstate.dat matches saved gcomm_uuid, but grastate.dat has conflicting non-nil UUID -> galera_uuid_mismatch.
        self._save_galera_node('n3', gcomm=GCOMM_3)
        self._setup_rejoin_ready(target_seqno=90, target_uuid=OTHER_STATE_UUID, gvwstate=_gvwstate_bytes(GCOMM_3))
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_uuid_mismatch')

        # 8. Crashed node with matching gvwstate.dat and nil grastate.dat -> allowed with SST warning.
        self._setup_rejoin_ready(target_seqno=-1, target_uuid=NIL_UUID, gvwstate=_gvwstate_bytes(GCOMM_3))
        planned = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertTrue(any('SST' in w for w in planned['warnings']))

    def test_f7_rejoin_requires_peer_cluster_state_uuid(self):
        self._stop_node('n3', seqno=90, safe=0)
        self.host_sql['db1.example'] = _galera_sql_state(
            'db1.example', 101, GCOMM_1, state_uuid=None, cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state(
            'db2.example', 102, GCOMM_2, state_uuid=NIL_UUID, cluster_size=2, cluster_weight=2)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_no_primary_peer')

    def test_f7_rejoin_binds_safe_to_bootstrap_gvwstate_view_and_active_state_in_token(self):
        # 1. safe_to_bootstrap drift (0 -> 1) between plan and run invalidates token.
        self._setup_rejoin_ready(target_seqno=90, target_safe=0, gvwstate=_gvwstate_bytes(GCOMM_3, view_seq=5, bootstrap=0))
        p_safe = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.host_sftp['db3.example']['/var/lib/mysql/grastate.dat'] = _grastate_bytes(STATE_UUID, 90, safe=1)
        r_safe = remote_cluster_actions.run(self._run_payload(p_safe, typed='galera-3'), self.workspace)
        self._assert_audited_refusal(r_safe, 'review')
        self.assertEqual(self.write_cmds, [])

        # 2. gvwstate view drift (view_seq 5 -> 6, bootstrap 0 -> 1, or removal) between plan and run invalidates token.
        self._setup_rejoin_ready(target_seqno=90, target_safe=0, gvwstate=_gvwstate_bytes(GCOMM_3, view_seq=5, bootstrap=0))
        p_view = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.host_sftp['db3.example']['/var/lib/mysql/gvwstate.dat'] = _gvwstate_bytes(GCOMM_3, view_seq=6, bootstrap=0)
        r_view = remote_cluster_actions.run(self._run_payload(p_view, typed='galera-3'), self.workspace)
        self._assert_audited_refusal(r_view, 'review')
        self.assertEqual(self.write_cmds, [])

        self._setup_rejoin_ready(target_seqno=90, target_safe=0, gvwstate=_gvwstate_bytes(GCOMM_3, view_seq=5, bootstrap=0))
        p_boot_flag = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.host_sftp['db3.example']['/var/lib/mysql/gvwstate.dat'] = _gvwstate_bytes(GCOMM_3, view_seq=5, bootstrap=1)
        r_boot_flag = remote_cluster_actions.run(self._run_payload(p_boot_flag, typed='galera-3'), self.workspace)
        self._assert_audited_refusal(r_boot_flag, 'review')
        self.assertEqual(self.write_cmds, [])

        self._setup_rejoin_ready(target_seqno=90, target_safe=0, gvwstate=_gvwstate_bytes(GCOMM_3, view_seq=5, bootstrap=0))
        p_removed = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.host_sftp['db3.example'].pop('/var/lib/mysql/gvwstate.dat', None)
        r_removed = remote_cluster_actions.run(self._run_payload(p_removed, typed='galera-3'), self.workspace)
        self._assert_audited_refusal(r_removed, 'review')
        self.assertEqual(self.write_cmds, [])

        # 3. systemd active_state drift (inactive -> failed) between plan and run invalidates token.
        self._setup_rejoin_ready(target_seqno=90, target_safe=0, gvwstate=_gvwstate_bytes(GCOMM_3, view_seq=5, bootstrap=0))
        p_state = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.host_show['db3.example'] = _show_block(
            unit='mariadb.service', active='failed', sub='failed', pid=0, started='')
        r_state = remote_cluster_actions.run(self._run_payload(p_state, typed='galera-3'), self.workspace)
        self._assert_audited_refusal(r_state, 'review')
        self.assertEqual(self.write_cmds, [])


class RMBR_A_F8_AuditTypedGuardAndSudoGapTests(BootstrapRejoinHarness):
    """Tests for RMBR-A F8 gaps belonging to bootstrap and rejoin."""

    def test_f8_t3_production_typed_guard_single_node_and_audit_records(self):
        # 1. galera_bootstrap Production: typed=None and wrong typed both refused and audited.
        self._stop_node('n1', seqno=250, safe=1)
        self._stop_node('n2', seqno=240, safe=0)
        self._stop_node('n3', seqno=230, safe=0)
        p_boot = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}), self.workspace)
        self.assertEqual(p_boot['typed_guard'], 'galera-1')
        for bad_typed in (None, '', self.GROUP_NAME, 'galera-2'):
            with self.subTest(action='galera_bootstrap', bad_typed=bad_typed):
                res = remote_cluster_actions.run(
                    self._run_payload(p_boot, typed=bad_typed, options={'ack': True}), self.workspace)
                self._assert_audited_refusal(res, 'typed_guard')
        self.assertEqual(self.write_cmds, [])

        # 2. galera_rejoin Production: typed=None and wrong typed both refused and audited.
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2, cluster_weight=2)
        self._stop_node('n3', seqno=230, safe=0)
        p_rejoin = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(p_rejoin['typed_guard'], 'galera-3')
        for bad_typed in (None, '', self.GROUP_NAME, 'galera-1'):
            with self.subTest(action='galera_rejoin', bad_typed=bad_typed):
                res = remote_cluster_actions.run(self._run_payload(p_rejoin, typed=bad_typed), self.workspace)
                self._assert_audited_refusal(res, 'typed_guard')
        self.assertEqual(self.write_cmds, [])

        # 3. Development connection requires no typed guard (typed_guard is None) and succeeds with typed=None.
        for pid in ('n1', 'n2', 'n3'):
            info = self.nodes[pid]
            self.store.save('profile', {
                'name': info['name'], 'host': info['host'], 'port': 3306, 'user': 'ops',
                'type': 'development', 'group': self.GROUP_NAME,
                'group_generation': info['profile']['group_generation'],
            }, pid, password=info['db_pw'], remember=True)
        p_dev = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertIsNone(p_dev['typed_guard'])
        r_dev = remote_cluster_actions.run(self._run_payload(p_dev, typed=None), self.workspace)
        self.assertEqual(r_dev['status'], 'done')

    def test_f8_t5_pxc_bootstrap_normal_unit_only_sudo_and_non_all_sudo_unknown(self):
        self._configure_pxc_cluster()
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=290, safe=0)
        self._stop_node('n3', seqno=295, safe=0)

        # Normal-unit-only sudoers (restart/start/stop mysql.service, NOT mysql@bootstrap.service) -> sudo_denied.
        self.host_sudo_ok['db1.example'] = {'restart', 'start', 'stop'}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
                self.workspace,
            )
        self.assertEqual(ctx.exception.code, 'sudo_denied')
        self.assertIn('mysql@bootstrap.service', ctx.exception.sudoers_line or '')

        # Non-ALL SSH user with unexpected/unparseable sudo output -> sudo_unknown.
        self.host_sudo_override[('db1.example', 'start', 'mysql@bootstrap.service')] = {
            'exit_code': 0, 'output': 'unexpected sudo format without matched entry\n',
            'truncated': False, 'outcome': 'ok', 'reason': None,
        }
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_unk:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
                self.workspace,
            )
        self.assertEqual(ctx_unk.exception.code, 'sudo_unknown')
        self.assertEqual(self.write_cmds, [])


class RMFA3_BootstrapAckAtRunTests(BootstrapRejoinHarness):
    """Tests for RMF-A3: Galera bootstrap acknowledgement at run, not plan."""

    def _setup_stopped_cluster(self):
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=290, safe=0)
        self._stop_node('n3', seqno=280, safe=0)

    def test_plan_without_ack_succeeds_with_requires_ack_and_matches_schema(self):
        self._setup_stopped_cluster()
        schema = json.loads(
            (Path(__file__).resolve().parent.parent / 'docs' / 'schemas' / 'remote-action-1.0.json')
            .read_text(encoding='utf-8')
        )
        from test_chart_data import validate
        self.assertIn('requires_ack', (schema['$defs']['plan']['properties']['cluster_impact'].get('properties') or {}))

        for plan_opts in ({}, {'ack': False}, {'ack': None}):
            with self.subTest(plan_opts=plan_opts):
                planned = remote_cluster_actions.plan(
                    self._plan_payload('galera_bootstrap', pid='n1', options=plan_opts),
                    self.workspace,
                )
                self.assertEqual(planned['action'], 'galera_bootstrap')
                self.assertEqual(planned['cluster_impact']['requires_ack'], 'no_separate_bootstrap')
                self.assertEqual(planned['cluster_impact']['acknowledgement'], galera_recovery._ACKNOWLEDGEMENT)
                validate(planned, schema)
        bad_impact = json.loads(json.dumps(planned))
        bad_impact['cluster_impact']['requires_ack'] = 'bogus'
        with self.assertRaises(AssertionError):
            validate(bad_impact, schema)
        self.assertEqual(self.write_cmds, [])

    def test_run_without_ack_refuses_missing_ack_without_consuming_token_then_corrected_run_succeeds(self):
        self._setup_stopped_cluster()
        schema = json.loads(
            (Path(__file__).resolve().parent.parent / 'docs' / 'schemas' / 'remote-action-1.0.json')
            .read_text(encoding='utf-8')
        )
        from test_chart_data import validate
        planned = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={}),
            self.workspace,
        )
        self.assertEqual(planned['cluster_impact']['requires_ack'], 'no_separate_bootstrap')
        self.ro_cmds.clear()

        for missing_opts in ({}, {'ack': False}, {'ack': None}):
            with self.subTest(missing_opts=missing_opts):
                res = remote_cluster_actions.run(
                    self._run_payload(planned, typed='galera-1', options=missing_opts),
                    self.workspace,
                )
                self._assert_audited_refusal(res, 'missing_ack')
                self.assertEqual(res['steps'][0]['outcome'], 'not_sent')
                validate(res, schema)
                self.assertEqual(self.write_cmds, [])
                self.assertEqual(self.ro_cmds, [])

        # The review token and progress_id were NOT consumed, so the corrected run succeeds within window.
        ok_res = remote_cluster_actions.run(
            self._run_payload(planned, typed='galera-1', options={'ack': 'no_separate_bootstrap'}),
            self.workspace,
        )
        self.assertEqual(ok_res['status'], 'done')
        self.assertEqual(ok_res['outcome'], 'ok')
        self.assertEqual(ok_res['steps'][0]['verification']['state'], 'verified')
        validate(ok_res, schema)
        self.assertEqual(len(self.write_cmds), 1)

        # Once executed, the token is single-use and replay is refused even after stopping n1 again.
        self._stop_node('n1', seqno=300, safe=1)
        replay = remote_cluster_actions.run(
            self._run_payload(planned, typed='galera-1', options={'ack': 'no_separate_bootstrap'}),
            self.workspace,
        )
        self._assert_audited_refusal(replay, 'review')
        self.assertEqual(len(self.write_cmds), 1)

    def test_pxc_plan_without_ack_and_legacy_plan_with_ack_stay_valid(self):
        self._configure_pxc_cluster()
        self._setup_stopped_cluster()

        # PXC plan without ack -> run without ack refused -> corrected run with ack='no_separate_bootstrap' succeeds.
        pxc_plan = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={}),
            self.workspace,
        )
        self.assertEqual(pxc_plan['cluster_impact']['requires_ack'], 'no_separate_bootstrap')
        refused = remote_cluster_actions.run(
            self._run_payload(pxc_plan, typed='galera-1', options={}),
            self.workspace,
        )
        self._assert_audited_refusal(refused, 'missing_ack')
        self.assertEqual(self.write_cmds, [])
        done = remote_cluster_actions.run(
            self._run_payload(pxc_plan, typed='galera-1', options={'ack': 'no_separate_bootstrap'}),
            self.workspace,
        )
        self.assertEqual(done['status'], 'done')
        self.assertEqual(len(self.write_cmds), 1)

        # A plan that already carries ack=True or ack='no_separate_bootstrap' remains valid for run.
        self._setup_stopped_cluster()
        self.host_boot_show['db1.example'] = _show_block(
            unit='mysql@bootstrap.service', active='inactive', sub='dead', pid=0, started='')
        legacy_plan = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}),
            self.workspace,
        )
        self.assertEqual(legacy_plan['cluster_impact']['requires_ack'], 'no_separate_bootstrap')
        legacy_done = remote_cluster_actions.run(
            self._run_payload(legacy_plan, typed='galera-1', options={'ack': 'no_separate_bootstrap'}),
            self.workspace,
        )
        self.assertEqual(legacy_done['status'], 'done')
        self.assertEqual(len(self.write_cmds), 2)

    def test_token_cannot_drop_ack_or_tamper_options_and_expires_after_missing_ack(self):
        from myflames import review_tokens
        self._setup_stopped_cluster()

        # 1. Tampered / unexpected options refused before store or SSH at both plan and run.
        planned = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={}),
            self.workspace,
        )
        bad_bootstrap_opts = (
            {'ack': 'wrong'},
            {'ack': 1},
            {'ack': ''},
            {'ack': []},
            {'order': ['n1']},
            {'requires_ack': False},
            {'ack': 'no_separate_bootstrap', 'extra': 1},
            ['no_separate_bootstrap'],
            'no_separate_bootstrap',
            None,
        )
        for bad_opts in bad_bootstrap_opts:
            with self.subTest(bad_opts=bad_opts):
                plan_req = dict(self._plan_payload('galera_bootstrap', pid='n1'), options=bad_opts)
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_p:
                    remote_cluster_actions.plan(plan_req, self.workspace)
                self.assertEqual(ctx_p.exception.code, 'invalid_request')
                run_req = dict(self._run_payload(planned, typed='galera-1'), options=bad_opts)
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_r:
                    remote_cluster_actions.run(run_req, self.workspace)
                self.assertEqual(ctx_r.exception.code, 'invalid_request')

        # Other cluster actions refuse options={'ack': ...} too.
        for other_action in ('galera_rejoin', 'galera_rolling_restart', 'ic_restart_member'):
            with self.subTest(other_action=other_action):
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_o:
                    remote_cluster_actions.plan(
                        self._plan_payload(other_action, pid='n1', options={'ack': 'no_separate_bootstrap'}),
                        self.workspace,
                    )
                self.assertEqual(ctx_o.exception.code, 'invalid_request')

        # 2. Cannot drop requires_ack by replaying a galera_bootstrap token as galera_rejoin (or vice versa).
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=1, cluster_weight=1)
        self.host_show['db2.example'] = _show_block(unit='mariadb.service', pid=102, started='@1700000000')
        rejoin_attempt = self._run_payload(planned, typed='galera-1', options={})
        rejoin_attempt['action'] = 'galera_rejoin'
        drop_res = remote_cluster_actions.run(rejoin_attempt, self.workspace)
        self._assert_audited_refusal(drop_res, 'review')

        rejoin_plan = remote_cluster_actions.plan(
            self._plan_payload('galera_rejoin', pid='n1'),
            self.workspace,
        )
        self._stop_node('n2', seqno=290, safe=0)
        boot_attempt = self._run_payload(rejoin_plan, typed='galera-1', options={'ack': 'no_separate_bootstrap'})
        boot_attempt['action'] = 'galera_bootstrap'
        escalate_res = remote_cluster_actions.run(boot_attempt, self.workspace)
        self._assert_audited_refusal(escalate_res, 'review')
        self.assertEqual(self.write_cmds, [])

        # 3. After missing_ack refusal, a corrected run past the 300s token window is refused.
        mono = [1000.0]
        wall = [1700000000.0]
        self.workspace.review_tokens = review_tokens.ReviewTokens(
            ttl=300, clock=lambda: mono[0], wall_clock=lambda: wall[0],
        )
        try:
            exp_plan = remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n1', options={}),
                self.workspace,
            )
            r_miss = remote_cluster_actions.run(
                self._run_payload(exp_plan, typed='galera-1', options={}),
                self.workspace,
            )
            self._assert_audited_refusal(r_miss, 'missing_ack')
            mono[0] += 301.0
            r_exp = remote_cluster_actions.run(
                self._run_payload(exp_plan, typed='galera-1', options={'ack': 'no_separate_bootstrap'}),
                self.workspace,
            )
            self._assert_audited_refusal(r_exp, 'review')
            self.assertEqual(self.write_cmds, [])
        finally:
            self.workspace.review_tokens = review_tokens.ReviewTokens()


if __name__ == '__main__':
    unittest.main()
