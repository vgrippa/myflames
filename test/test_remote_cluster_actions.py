"""Unit and abuse tests for Remote management Phase 3 cluster actions (RM-P3).

Covers galera_bootstrap (MariaDB and PXC), galera_rejoin, galera_rolling_restart,
and ic_restart_member:
- Preflight reads (read-only grastate.dat/gvwstate.dat, wsrep status, GR members),
  all refusal guards, single-use review token binding, typed guard (profile name
  or topology name on Production; review sheet only on Development), sequential
  one-node-at-a-time execution with _SpawnGuard re-checks, 300 s Galera and 120 s
  IC verification (including SST joining state), cancel/timeout/crash semantics,
  and remote_cluster_action audit records.
- Mandatory abuse tests T1-T8 from RMD-design.md section 5.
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
    galera_recovery,
    read_cancel,
    remote_actions,
    remote_cluster_actions,
    remote_service,
    review_tokens,
    secret_store,
    sftp,
    ssh_connections,
)
from myflames.connector import ConnectorError
from myflames.workspace_store import ENDPOINT_FIELDS, WorkspaceStore, _endpoint_fingerprint


# Thread handshakes in the cancel tests: an Event wait returns as soon as the
# other side sets it, so a long limit costs nothing when the machine is fast
# and keeps a loaded CI runner from failing the handshake itself.
_HANDSHAKE_S = 30.0
_JOIN_S = 60.0


STATE_UUID = '11111111-1111-1111-1111-111111111111'
OTHER_STATE_UUID = '22222222-2222-2222-2222-222222222222'
GCOMM_1 = 'aaaaaaa1-1111-1111-0001-111111111111'
GCOMM_2 = 'aaaaaaa2-2222-2222-0001-222222222222'
GCOMM_3 = 'aaaaaaa3-3333-3333-0001-333333333333'
GR_UUID_1 = 'bbbbbbb1-1111-1111-1111-111111111111'
GR_UUID_2 = 'bbbbbbb2-2222-2222-2222-222222222222'
GR_UUID_3 = 'bbbbbbb3-3333-3333-3333-333333333333'


def _fake_ssh_pubkey_line(host, seed):
    key_type = b'ssh-ed25519'
    raw_key = hashlib.sha256(seed).digest()
    blob = struct.pack('>I', len(key_type)) + key_type + struct.pack('>I', len(raw_key)) + raw_key
    b64 = base64.b64encode(blob).decode('ascii')
    fp = 'SHA256:' + base64.b64encode(hashlib.sha256(blob).digest()).decode('ascii').rstrip('=')
    return '%s ssh-ed25519 %s\n' % (host, b64), fp


def _show_block(unit='mariadb.service', load='loaded', active='active', sub='running',
                pid=104, started='@1700000000', frag=None,
                tstop='90s', tstart='90s', restarts=0, active_at=''):
    frag = frag or ('/usr/lib/systemd/system/' + unit)
    return (
        'Id=%s\nLoadState=%s\nActiveState=%s\nSubState=%s\nMainPID=%d\n'
        'ExecMainStartTimestamp=%s\nFragmentPath=%s\nNRestarts=%d\n'
        'TimeoutStopUSec=%s\nTimeoutStartUSec=%s\nActiveEnterTimestamp=%s\n'
        % (unit, load, active, sub, pid, started, frag, restarts, tstop, tstart, active_at)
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


def _ssh_g_output(host, port=22, user='ops', known_hosts='/tmp/kh', global_kh='/dev/null', extra=None):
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
        'galera_status': [
            ['wsrep_cluster_status', comp],
            ['wsrep_cluster_size', str(cluster_size)],
            ['wsrep_cluster_weight', str(cluster_weight)],
            ['wsrep_cluster_state_uuid', state_uuid],
            ['wsrep_local_state', str(local_state)],
            ['wsrep_local_state_comment', comment],
            ['wsrep_local_state_uuid', state_uuid],
            ['wsrep_last_committed', '100'],
            ['wsrep_ready', ready],
            ['wsrep_connected', 'ON'],
            ['wsrep_gcomm_uuid', gcomm_uuid],
            ['wsrep_local_recv_queue', '0'],
        ],
        'gr_vars': None,
        'gr_vars_fallback': [],
        'gr_members': [],
    }


def _ic_sql_state(hostname, pid, server_uuid, members, start_on_boot=1, bootstrap_group=0,
                  single_primary=1, super_read_only=0, version='8.4.7', now='1700000100', uptime='100',
                  group_name=None, persisted_bootstrap=None):
    # The real 7-column SQL_GR_VARS answer (OPUS N9): group name, then the persisted
    # group_replication_bootstrap_group (NULL when nothing is persisted). The group name
    # stays NULL by default so these fixtures take no cluster-wide claim.
    return {
        'down': False,
        'identity': [['/run/mysqld/mysqld.pid', hostname, now, version]],
        'uptime': [['Uptime', uptime]],
        'main_pid': [[str(pid)]],
        'galera_vars': [],
        'galera_status': [],
        'gr_vars': [[server_uuid, start_on_boot, bootstrap_group, single_primary, super_read_only, group_name,
                     persisted_bootstrap]],
        'gr_vars_fallback': [],
        'gr_members': list(members),
    }


class _FakeSqlConn(object):
    def __init__(self, owner, options):
        self.owner = owner
        self.options = dict(options)
        owner.sql_opens.append(self.options)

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
        self.owner.sql_queries.append((host, sql))
        state = self.owner.host_sql[host]
        if callable(state):
            return state(sql)
        if state.get('down'):
            err = state.get('down_error')
            if err is not None:
                raise err
            raise ConnectorError("ERROR 2003 (HY000): Can't connect to MySQL server on '%s'" % host)
        if sql == remote_actions.SQL_PING:
            if state.get('ping_error'):
                raise state['ping_error']
            return [['1']]
        if sql == remote_service.SQL_IDENTITY:
            return state.get('identity', [['/run/mysqld/mysqld.pid', host, '1700000100', '11.4.4-MariaDB']])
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
        if sql == remote_actions.SQL_GR_VIEW_ID:
            # A Group Replication member reports its group view; other servers have no row.
            val = state.get('gr_view_id', [['17000000001234567:3']] if state.get('gr_members') else [])
            if isinstance(val, Exception):
                raise val
            return val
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
        self.owner.sftp_reads.append((self.host, path, limit))
        files = self.owner.host_sftp.get(self.host, {})
        if path in files:
            val = files[path]
            if isinstance(val, Exception):
                raise val
            return val
        raise sftp.SftpError('No such file', reason='missing')


class ClusterActionsHarness(unittest.TestCase):
    """3-node isolated topology harness with mocked SSH/SFTP/SQL and real store/tokens/allowlists."""

    GROUP_NAME = 'galera-prod'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myflames-rmp3-')
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(os.environ, HOME=self.temp.name, USERPROFILE=self.temp.name,
                              MYFLAMES_SECRET_BACKEND='vault')
        env.start()
        self.addCleanup(env.stop)
        self.store = WorkspaceStore(Path(self.temp.name) / 'private' / 'workspace.sqlite3')
        self.workspace = types.SimpleNamespace(
            store=self.store,
            origin='http://127.0.0.1:12345',
            token='rmp3-token',
            cookie_name='session',
            session_secret='rmp3-session',
        )

        self.nodes = {}
        self.host_to_pid = {}
        self.host_sql = {}
        self.host_sftp = {}
        self.host_show = {}
        self.host_boot_show = {}
        self.host_sudo_ok = {}
        self.host_sudo_override = {}
        self.host_ssh_g_extra = {}
        self.host_keygen_override = {}
        self.sql_opens = []
        self.sql_queries = []
        self.sftp_reads = []
        self.ro_cmds = []
        self.write_cmds = []
        self.write_handler = None
        self.next_pid = 500

        specs = (
            ('n1', 'galera-1', 'db1.example', 'db1', 101, GCOMM_1, 'db-pass-n1-secret', 'ssh-pass-n1-secret'),
            ('n2', 'galera-2', 'db2.example', 'db2', 102, GCOMM_2, 'db-pass-n2-secret', 'ssh-pass-n2-secret'),
            ('n3', 'galera-3', 'db3.example', 'db3', 103, GCOMM_3, 'db-pass-n3-secret', 'ssh-pass-n3-secret'),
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
            self.host_sudo_ok[host] = {'restart', 'start', 'stop', 'restart_all', 'galera_new_cluster'}

        self.store.save_connection_group(self.GROUP_NAME, ['n1', 'n2', 'n3'], previous_name=self.GROUP_NAME)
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
                          config_overrides=None, gcomm=None):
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
        self.store.galera_node_save(pid, {
            'ssh_connection_id': info['ssh']['id'],
            'sftp_state_dir': '/var/lib/mysql',
            'sudo': True,
            'install': {
                'kind': 'systemd',
                'engine': engine,
                'product': product,
                'unit': unit,
                'datadir': '/var/lib/mysql',
                'state_dir': '/var/lib/mysql',
                'os_user': 'mysql',
                'config': cfg,
            },
            'install_provenance': {
                'at': '2026-12-08T10:00:00+00:00',
                'sql_at': '2026-12-08T10:00:00+00:00',
                'gcomm_uuid': gcomm if gcomm is not None else info['gcomm'],
            },
        })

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

    def _stop_node(self, pid, seqno=100, safe=0, state_uuid=STATE_UUID, gvwstate=None):
        info = self.nodes[pid]
        host = info['host']
        self.host_sql[host] = {'down': True}
        self.host_show[host] = _show_block(unit=info['unit'], active='inactive', sub='dead', pid=0, started='')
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
                known_hosts=kh, global_kh='/dev/null', extra=self.host_ssh_g_extra.get(host),
            )
            return subprocess.CompletedProcess(argv, 0, out, b'')
        if exe == 'ssh-keygen':
            alias = argv[argv.index('-F') + 1]
            kh_file = Path(argv[argv.index('-f') + 1])
            host = alias.strip('[]').split(':')[0]
            if host in self.host_keygen_override:
                return subprocess.CompletedProcess(argv, 0, self.host_keygen_override[host], b'')
            lines = [line for line in kh_file.read_text(encoding='utf-8').splitlines(True) if line.startswith(alias + ' ') or line.startswith('@')]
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
            self.ro_cmds.append((host, list(argv)))
            if argv[0] == 'systemctl':
                if argv[:2] == ['systemctl', 'is-enabled']:
                    # systemctl is-enabled exits 1 for a disabled unit.
                    return {'exit_code': 1, 'output': 'disabled\n', 'truncated': False, 'outcome': 'error', 'reason': None}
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
                key = (verb, unit) if unit == galera_host.BOOTSTRAP_UNIT else verb
                if key in self.host_sudo_ok[host] or verb in self.host_sudo_ok[host]:
                    return {'exit_code': 0, 'output': _sudo_1915(cmd_verb, unit),
                            'truncated': False, 'outcome': 'ok', 'reason': None}
                return {'exit_code': 1, 'output': 'sudo: a password is required\n',
                        'truncated': False, 'outcome': 'error', 'reason': None}
            raise AssertionError('Unexpected read-only command: %r' % (argv,))

        # Write path: mimic _SpawnGuard calls 1 and 2 + on_spawn.
        self.assertIs(remote_action, True)
        if cancel is not None and cancel.is_set():
            return {'exit_code': None, 'output': '', 'truncated': False, 'outcome': 'error',
                    'reason': 'Cancelled before SSH started; nothing was run.'}
        if cancel is not None and cancel.is_set():
            return {'exit_code': None, 'output': '', 'truncated': False, 'outcome': 'error',
                    'reason': 'Cancelled before SSH started; nothing was run.'}
        self.write_cmds.append((host, list(argv), timeout_s, host_key_alias))
        if self.write_handler is not None:
            return self.write_handler(host, argv, record, secret, timeout_s, cancel=cancel, on_spawn=on_spawn)
        if on_spawn is not None:
            on_spawn()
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
        elif argv[:5] == ['sudo', '-n', '--', 'systemctl', 'restart']:
            unit = argv[5]
            self.host_show[host] = _show_block(unit=unit, pid=new_pid, started=new_started)
            cur_sql = self.host_sql[host]
            if cur_sql.get('gr_members'):
                # Simulate GR restart: if this member was PRIMARY, another member took PRIMARY.
                suuid = cur_sql['gr_vars'][0][0]
                new_members = []
                was_primary = any(m[0] == suuid and m[4] == 'PRIMARY' for m in cur_sql['gr_members'])
                promoted = False
                for m in cur_sql['gr_members']:
                    row = list(m)
                    if was_primary:
                        if row[0] == suuid:
                            row[4] = 'SECONDARY'
                        elif not promoted:
                            row[4] = 'PRIMARY'
                            promoted = True
                    new_members.append(row)
                self.host_sql[host] = _ic_sql_state(
                    host, new_pid, suuid, new_members, now='1700000205', uptime='5')
            else:
                self.host_sql[host] = _galera_sql_state(
                    host, new_pid, info['gcomm'], state_uuid=STATE_UUID, cluster_size=3, cluster_weight=3,
                    now='1700000205', uptime='5')
            self.host_sftp[host]['/run/mysqld/mysqld.pid'] = ('%d\n' % new_pid).encode('utf-8')
        return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}


class Phase3HappyPathsTests(ClusterActionsHarness):
    """Happy-path lifecycle tests for all 4 Phase 3 cluster actions."""

    def test_galera_bootstrap_mariadb_and_pxc_never_edits_grastate_and_audits(self):
        # Stop all 3 nodes; n2 has highest seqno (250) and safe_to_bootstrap=1.
        self._stop_node('n1', seqno=240, safe=0)
        self._stop_node('n2', seqno=250, safe=1)
        self._stop_node('n3', seqno=245, safe=0)
        orig_grastate = self.host_sftp['db2.example']['/var/lib/mysql/grastate.dat']

        planned = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}),
            self.workspace,
        )
        self.assertEqual(planned['schema'], 'remote-action-plan-1.0')
        self.assertEqual(planned['action'], 'galera_bootstrap')
        self.assertEqual(planned['typed_guard'], 'galera-2')
        self.assertEqual(planned['commands'][0]['argv'], ['sudo', '-n', '--', 'galera_new_cluster'])
        self.assertEqual(planned['commands'][0]['command'], 'sudo -n -- galera_new_cluster')
        self.assertEqual(planned['cluster_impact']['seqno'], 250)
        self.assertIs(planned['cluster_impact']['safe_to_bootstrap'], True)
        self.assertEqual(planned['cluster_impact']['requires_ack'], 'no_separate_bootstrap')

        res = remote_cluster_actions.run(
            self._run_payload(planned, typed='galera-2', options={'ack': True}),
            self.workspace,
        )
        self.assertEqual(res['schema'], 'remote-action-result-1.0')
        self.assertEqual(res['status'], 'done')
        self.assertEqual(res['outcome'], 'ok')
        self.assertEqual(res['steps'][0]['verification']['state'], 'verified')
        self.assertEqual(res['steps'][0]['verification']['cluster_status'], 'Primary')
        self.assertEqual(res['steps'][0]['verification']['local_state'], 4)
        self.assertEqual(self.host_sftp['db2.example']['/var/lib/mysql/grastate.dat'], orig_grastate)
        audits = self.store.audit_records()
        self.assertEqual(audits[0]['operation'], 'remote_cluster_action')
        self.assertEqual(audits[0]['status'], 'ok')
        self.assertIsNotNone(audits[0]['target']['spawned_at'])

        # PXC bootstrap uses systemctl start mysql@bootstrap.service and emits transition warning.
        for pid in ('n1', 'n2', 'n3'):
            self.nodes[pid]['unit'] = 'mysql.service'
            cur = self.store.remote_access_get(pid)
            self.store.remote_access_save(pid, {'ssh_connection_id': self.nodes[pid]['ssh']['id'], 'unit': 'mysql.service'},
                                          expect_revision=cur['revision'])
            self._record_proof(pid, unit='mysql.service')
            self._save_galera_node(
                pid, engine='mysql', product='pxc', unit='mysql.service',
                config_overrides={'bootstrap_unit': 'mysql@bootstrap.service', 'bootstrap_enabled': False},
            )
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=290, safe=0)
        self._stop_node('n3', seqno=295, safe=0)
        self.host_sudo_ok['db1.example'] = {('start', 'mysql@bootstrap.service')}

        pxc_plan = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': 'no_separate_bootstrap'}),
            self.workspace,
        )
        self.assertEqual(pxc_plan['commands'][0]['argv'], ['sudo', '-n', '--', 'systemctl', 'start', 'mysql@bootstrap.service'])
        self.assertEqual(pxc_plan['unit'], 'mysql@bootstrap.service')
        self.assertTrue(any('mysql@bootstrap.service' in w and 'mysql.service' in w for w in pxc_plan['warnings']))

        pxc_res = remote_cluster_actions.run(
            self._run_payload(pxc_plan, typed='galera-1', options={'ack': 'no_separate_bootstrap'}),
            self.workspace,
        )
        self.assertEqual(pxc_res['status'], 'done')
        self.assertEqual(pxc_res['steps'][0]['verification']['state'], 'verified')
        # Normal last_proved unit must NOT be overwritten with mysql@bootstrap.service.
        self.assertEqual(self.store.remote_access_get('n1')['last_proved']['unit'], 'mysql.service')

    def test_galera_rejoin_happy_path_and_sst_joining_deadline_is_done_not_error(self):
        # n3 is stopped while n1 and n2 are Primary Synced (cluster_size=2).
        self._stop_node('n3', seqno=90, safe=0)
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2, cluster_weight=2)

        planned = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(planned['typed_guard'], 'galera-3')
        self.assertEqual(planned['commands'][0]['argv'], ['sudo', '-n', '--', 'systemctl', 'start', '--no-block', 'mariadb.service'])
        self.assertEqual(planned['cluster_impact']['primary_synced_peers'], 2)

        res = remote_cluster_actions.run(self._run_payload(planned, typed='galera-3'), self.workspace)
        self.assertEqual(res['status'], 'done')
        self.assertEqual(res['outcome'], 'ok')
        self.assertEqual(res['steps'][0]['verification']['state'], 'verified')
        self.assertEqual(res['steps'][0]['verification']['cluster_size'], 3)
        self.assertEqual(self.store.audit_records()[0]['operation'], 'remote_cluster_action')

        # SST still Joining (wsrep_local_state=1, wsrep_ready=OFF) at verify deadline -> status='done', state='joining'.
        self._stop_node('n3', seqno=80, safe=0)

        def sst_handler(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.host_show[host] = _show_block(unit='mariadb.service', pid=777, started='@1700000250')
            self.host_sql[host] = _galera_sql_state(
                host, 777, GCOMM_3, cluster_size=3, cluster_weight=3,
                local_state=1, comment='Joining: receiving State Transfer', ready='OFF',
                now='1700000255', uptime='5',
            )
            self.host_sql[host]['ping_error'] = ConnectorError('ERROR 1047 (08S01): WSREP has not yet prepared node')
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = sst_handler
        p2 = remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        r2 = remote_cluster_actions.run(self._run_payload(p2, typed='galera-3'), self.workspace)
        self.assertEqual(r2['status'], 'done')
        self.assertEqual(r2['outcome'], 'ok')
        self.assertEqual(r2['steps'][0]['verification']['state'], 'joining')

    def test_galera_rolling_restart_sequential_order_and_development_no_typed_guard(self):
        planned = remote_cluster_actions.plan(
            self._plan_payload('galera_rolling_restart', pid='n1', options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        self.assertEqual(planned['typed_guard'], self.GROUP_NAME)
        self.assertEqual([c['profile_id'] for c in planned['commands']], ['n2', 'n3', 'n1'])
        self.assertTrue(all(c['argv'] == ['sudo', '-n', '--', 'systemctl', 'restart', 'mariadb.service']
                            for c in planned['commands']))

        res = remote_cluster_actions.run(
            self._run_payload(planned, typed=self.GROUP_NAME, options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        self.assertEqual(res['status'], 'done')
        self.assertEqual(res['outcome'], 'ok')
        self.assertEqual([s['profile_id'] for s in res['steps']], ['n2', 'n3', 'n1'])
        self.assertTrue(all(s['outcome'] == 'ok' and s['verification']['state'] == 'verified' for s in res['steps']))
        self.assertEqual([c[0] for c in self.write_cmds], ['db2.example', 'db3.example', 'db1.example'])
        audits = [a for a in self.store.audit_records() if a['operation'] == 'remote_cluster_action']
        self.assertEqual(len(audits), 3)

        # Development topology confirms with review sheet only (typed_guard is None).
        for pid in ('n1', 'n2', 'n3'):
            info = self.nodes[pid]
            self.store.save('profile', {
                'name': info['name'], 'host': info['host'], 'port': 3306, 'user': 'ops',
                'type': 'development', 'group': self.GROUP_NAME,
                'group_generation': info['profile']['group_generation'],
            }, pid, password=info['db_pw'], remember=True)
        dev_plan = remote_cluster_actions.plan(
            self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
        self.assertIsNone(dev_plan['typed_guard'])
        # Default order places active profile n1 last.
        self.assertEqual([c['profile_id'] for c in dev_plan['commands']], ['n2', 'n3', 'n1'])
        dev_res = remote_cluster_actions.run(self._run_payload(dev_plan, typed=None), self.workspace)
        self.assertEqual(dev_res['status'], 'done')

    def _slow_recovery(self, host, os_pid, started=1700000000, sql_host=None):
        """A node whose unit ran galera_recovery for 15 s before mariadbd (MDEV-40629)."""
        info = self.nodes[self.host_to_pid[host]]
        self.host_show[host] = _show_block(pid=os_pid, started='@%d' % started, active_at='@%d' % (started + 37))
        self.host_sql[host] = _galera_sql_state(sql_host or info['short_host'], os_pid, info['gcomm'],
                                                now=str(started + 100), uptime='85')
        self.host_sftp[host]['/run/mysqld/mysqld.pid'] = ('%d\n' % os_pid).encode('utf-8')

    def test_galera_rolling_restart_with_recovery_longer_than_ten_seconds(self):
        for info in self.nodes.values():
            self._slow_recovery(info['host'], info['os_pid'])

        def restart(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn is not None:
                on_spawn()
            self.next_pid += 1
            self._slow_recovery(host, self.next_pid, started=1700000200)
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = restart
        planned = remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
        res = remote_cluster_actions.run(self._run_payload(planned, typed=self.GROUP_NAME), self.workspace)
        self.assertEqual((res['status'], res['outcome']), ('done', 'ok'))
        self.assertEqual([s['verification']['state'] for s in res['steps']], ['verified'] * 3)
        self.assertEqual(len(self.write_cmds), 3)

    def test_galera_rolling_restart_refuses_another_host_inside_the_start_window(self):
        for info in self.nodes.values():
            self._slow_recovery(info['host'], info['os_pid'])
        # n1's SQL connection reaches another node that has the same PID and started in the same window.
        for sql_host in ('db3', 'db1.other.example'):
            with self.subTest(sql_host=sql_host):
                self._slow_recovery('db1.example', self.nodes['n1']['os_pid'], sql_host=sql_host)
                with self.assertRaises(remote_actions.RemoteActionRefusal) as caught:
                    remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
                self.assertEqual(caught.exception.code, 'proof_failed')
        self.assertEqual(self.write_cmds, [])

    def test_galera_rolling_restart_stops_at_first_failed_node(self):
        # Node 0 (n2) succeeds, node 1 (n3) exits non-zero -> stops immediately, n1 is not_sent!
        def fail_on_db3(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            if host == 'db3.example':
                return {'exit_code': 1, 'output': 'Job for mariadb.service failed.\n',
                        'truncated': False, 'outcome': 'error', 'reason': 'The host command exited with status 1.'}
            self.next_pid += 1
            info = self.nodes[self.host_to_pid[host]]
            self.host_show[host] = _show_block(unit='mariadb.service', pid=self.next_pid, started='@1700000200')
            self.host_sql[host] = _galera_sql_state(
                host, self.next_pid, info['gcomm'], state_uuid=STATE_UUID, cluster_size=3, cluster_weight=3,
                now='1700000205', uptime='5')
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = fail_on_db3
        planned = remote_cluster_actions.plan(
            self._plan_payload('galera_rolling_restart', pid='n1', options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        res = remote_cluster_actions.run(
            self._run_payload(planned, typed=self.GROUP_NAME, options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        self.assertEqual(res['status'], 'partial')
        self.assertEqual(res['outcome'], 'error')
        self.assertEqual([c[0] for c in self.write_cmds], ['db2.example', 'db3.example'])
        self.assertEqual([s['outcome'] for s in res['steps']], ['ok', 'error', 'not_sent'])
        self.assertEqual(res['steps'][0]['verification']['state'], 'verified')
        self.assertEqual(res['steps'][1]['exit_code'], 1)
        self.assertIsNone(res['steps'][2]['exit_code'])

    def test_galera_rolling_restart_stops_if_first_node_fails_verification(self):
        # Node 0 exits 0 but stays non-Primary (verification timeout) -> stops before node 1.
        def stuck_verify(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.host_show[host] = _show_block(unit='mariadb.service', pid=888, started='@1700000200')
            self.host_sql[host] = _galera_sql_state(
                host, 888, GCOMM_2, comp='non-Primary', local_state=0, comment='Initialized', ready='OFF',
                now='1700000205', uptime='5')
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = stuck_verify
        planned = remote_cluster_actions.plan(
            self._plan_payload('galera_rolling_restart', pid='n1', options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        res = remote_cluster_actions.run(
            self._run_payload(planned, typed=self.GROUP_NAME, options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        self.assertEqual(res['status'], 'partial')
        self.assertEqual(res['outcome'], 'timeout')
        self.assertEqual([c[0] for c in self.write_cmds], ['db2.example'])
        self.assertEqual(res['steps'][0]['verification']['state'], 'timeout')
        self.assertEqual(res['steps'][1]['outcome'], 'not_sent')
        self.assertEqual(res['steps'][2]['outcome'], 'not_sent')

    def test_ic_restart_member_secondary_and_primary_failover_and_standalone_surface(self):
        members = [
            [GR_UUID_1, 'db1.example', 3306, 'ONLINE', 'PRIMARY'],
            [GR_UUID_2, 'db2.example', 3306, 'ONLINE', 'SECONDARY'],
            [GR_UUID_3, 'db3.example', 3306, 'ONLINE', 'SECONDARY'],
        ]
        self.host_sql['db1.example'] = _ic_sql_state('db1.example', 101, GR_UUID_1, members)
        self.host_sql['db2.example'] = _ic_sql_state('db2.example', 102, GR_UUID_2, members)

        # 1. Secondary restart (no failover warning).
        p_sec = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n2'), self.workspace)
        self.assertFalse(p_sec['cluster_impact']['primary_failover'])
        # The 7-column answer read the persisted value: only the option-file note remains.
        self.assertEqual(p_sec['warnings'], [p_sec['cluster_impact']['bootstrap_group_my_cnf_note']])
        r_sec = remote_cluster_actions.run(self._run_payload(p_sec, typed='galera-2'), self.workspace)
        self.assertEqual(r_sec['status'], 'done')
        self.assertEqual(r_sec['steps'][0]['verification']['member_state'], 'ONLINE')
        self.assertFalse(r_sec['steps'][0]['verification']['primary_switched'])

        # 2. Primary restart emits failover warning recommending Make primary, and detects primary switch.
        p_pri = remote_cluster_actions.plan(
            self._plan_payload('ic_restart_member', pid='n1', connection=self._conn_dict('n1', group_name=None)),
            self.workspace,
        )
        self.assertTrue(p_pri['cluster_impact']['primary_failover'])
        self.assertTrue(any('Make primary' in w for w in p_pri['warnings']))
        r_pri = remote_cluster_actions.run(
            self._run_payload(p_pri, typed='galera-1', connection=self._conn_dict('n1', group_name=None)),
            self.workspace,
        )
        self.assertEqual(r_pri['status'], 'done')
        self.assertTrue(r_pri['steps'][0]['verification']['primary_switched'])
        self.assertEqual(r_pri['steps'][0]['verification']['member_role'], 'SECONDARY')
        self.assertEqual(self.store.audit_records()[0]['operation'], 'remote_cluster_action')

    def test_cross_member_topology_targeting_and_timeout_constants(self):
        # Verify unpatched module constants match RMD-design.md section 2.3 (120 s IC, 300 s Galera).
        self.assertEqual(remote_actions.VERIFY_TIMEOUT_S, 0.25)  # patched in harness
        self.assertEqual(remote_cluster_actions.OPERATION, 'remote_cluster_action')
        self.assertEqual(remote_cluster_actions.BOOTSTRAP_ACK_ID, 'no_separate_bootstrap')
        # Active connection is n1 while targeting stopped member n2 in topology.
        self._stop_node('n2', seqno=100, safe=0)
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
        self.host_sql['db3.example'] = _galera_sql_state('db3.example', 103, GCOMM_3, cluster_size=2, cluster_weight=2)
        conn_n1 = self._conn_dict('n1', group_name=self.GROUP_NAME)
        p_rejoin = remote_cluster_actions.plan(
            self._plan_payload('galera_rejoin', pid='n2', connection=conn_n1), self.workspace)
        self.assertEqual(p_rejoin['profile_id'], 'n2')
        self.assertEqual(p_rejoin['typed_guard'], 'galera-2')
        r_rejoin = remote_cluster_actions.run(
            self._run_payload(p_rejoin, typed='galera-2', connection=conn_n1), self.workspace)
        self.assertEqual(r_rejoin['status'], 'done')
        self.assertEqual(r_rejoin['steps'][0]['profile_id'], 'n2')

    def test_rolling_restart_midflight_readonly_flip_cancel_and_post_spawn_unknown(self):
        # 1. Mid-flight Read-only flip on n3 after n2 finishes -> n3 refused pre-spawn, status='partial'.
        def flip_ro_after_n2(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.next_pid += 1
            info = self.nodes[self.host_to_pid[host]]
            self.host_show[host] = _show_block(unit='mariadb.service', pid=self.next_pid, started='@1700000200')
            self.host_sql[host] = _galera_sql_state(
                host, self.next_pid, info['gcomm'], state_uuid=STATE_UUID, cluster_size=3, cluster_weight=3,
                now='1700000205', uptime='5')
            if host == 'db2.example':
                self.store.save('profile', {
                    'name': 'galera-3', 'host': 'db3.example', 'port': 3306, 'user': 'ops',
                    'type': 'production', 'read_only': True, 'group': self.GROUP_NAME,
                    'group_generation': self.nodes['n3']['profile']['group_generation'],
                }, 'n3', password=self.nodes['n3']['db_pw'], remember=True)
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = flip_ro_after_n2
        p1 = remote_cluster_actions.plan(
            self._plan_payload('galera_rolling_restart', pid='n1', options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        r1 = remote_cluster_actions.run(
            self._run_payload(p1, typed=self.GROUP_NAME, options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        self.assertEqual(r1['status'], 'partial')
        self.assertEqual(r1['outcome'], 'read_only')
        self.assertEqual([c[0] for c in self.write_cmds], ['db2.example'])
        self.assertEqual([s['outcome'] for s in r1['steps']], ['ok', 'not_sent', 'not_sent'])

        # Restore n3 writable.
        self.store.save('profile', {
            'name': 'galera-3', 'host': 'db3.example', 'port': 3306, 'user': 'ops',
            'type': 'production', 'read_only': False, 'group': self.GROUP_NAME,
            'group_generation': self.nodes['n3']['profile']['group_generation'],
        }, 'n3', password=self.nodes['n3']['db_pw'], remember=True)

        # 2. Mid-flight cancel via remote_actions.cancel between node 0 and node 1 -> stops before node 1.
        self.write_cmds.clear()
        p2 = remote_cluster_actions.plan(
            self._plan_payload('galera_rolling_restart', pid='n1', options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        node0_done = threading.Event()
        allow_node1 = threading.Event()

        def pause_before_n3(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.next_pid += 1
            info = self.nodes[self.host_to_pid[host]]
            self.host_show[host] = _show_block(unit='mariadb.service', pid=self.next_pid, started='@1700000200')
            self.host_sql[host] = _galera_sql_state(
                host, self.next_pid, info['gcomm'], state_uuid=STATE_UUID, cluster_size=3, cluster_weight=3,
                now='1700000205', uptime='5')
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        orig_recheck = remote_cluster_actions._recheck_rolling_step

        def wait_before_step1(*args, **kwargs):
            node0_done.set()
            allow_node1.wait(_HANDSHAKE_S)
            return orig_recheck(*args, **kwargs)

        self.write_handler = pause_before_n3
        box = []
        with mock.patch.object(remote_cluster_actions, '_recheck_rolling_step', side_effect=wait_before_step1):
            t = threading.Thread(
                target=lambda: box.append(remote_cluster_actions.run(
                    self._run_payload(p2, typed=self.GROUP_NAME, options={'order': ['n2', 'n3', 'n1']}),
                    self.workspace,
                )),
                daemon=True,
            )
            t.start()
            try:
                self.assertTrue(node0_done.wait(_HANDSHAKE_S), 'the rolling restart never reached node 1')
                # Cancel via remote_actions.cancel (verifies Phase 2/3 cancel interop).
                self.assertEqual(
                    remote_actions.cancel(
                        {'connection': self._conn_dict('n1'), 'profile_id': 'n1', 'progress_id': p2['progress_id']},
                        self.workspace,
                    ),
                    {'cancelled': True},
                )
            finally:
                allow_node1.set()
            t.join(_JOIN_S)
            self.assertFalse(t.is_alive(), 'the run did not finish after the release')
        self.assertEqual(len(box), 1, 'the run thread raised')
        self.assertEqual(box[0]['status'], 'partial')
        self.assertEqual(box[0]['outcome'], 'cancelled')
        self.assertEqual([c[0] for c in self.write_cmds], ['db2.example'])
        self.assertEqual([s['outcome'] for s in box[0]['steps']], ['ok', 'not_sent', 'not_sent'])

        # 3. Post-spawn unknown timeout on node 1 after node 0 succeeded -> status='unknown' (never refused).
        self.write_cmds.clear()

        def unknown_on_db3(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            if host == 'db3.example':
                return {'exit_code': None, 'output': '', 'truncated': False, 'outcome': 'unknown',
                        'reason': 'SSH timed out; it may have run.'}
            self.next_pid += 1
            info = self.nodes[self.host_to_pid[host]]
            self.host_show[host] = _show_block(unit='mariadb.service', pid=self.next_pid, started='@1700000200')
            self.host_sql[host] = _galera_sql_state(
                host, self.next_pid, info['gcomm'], state_uuid=STATE_UUID, cluster_size=3, cluster_weight=3,
                now='1700000205', uptime='5')
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = unknown_on_db3
        p3 = remote_cluster_actions.plan(
            self._plan_payload('galera_rolling_restart', pid='n1', options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        r3 = remote_cluster_actions.run(
            self._run_payload(p3, typed=self.GROUP_NAME, options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        self.assertEqual(r3['status'], 'unknown')
        self.assertEqual(r3['outcome'], 'unknown')
        self.assertEqual([s['outcome'] for s in r3['steps']], ['ok', 'unknown', 'not_sent'])


class Phase3AbuseTests(ClusterActionsHarness):
    """Mandatory abuse tests T1-T8 from RMD-design.md section 5 for Phase 3 cluster actions."""

    def test_t1_extra_and_tampered_fields_refused_before_ssh_sql_or_secret_lookup(self):
        with mock.patch.object(secret_store, 'get_secret') as get_secret:
            for action in ('galera_bootstrap', 'galera_rejoin', 'galera_rolling_restart', 'ic_restart_member'):
                for extra in ('argv', 'command', 'unit', 'sudo', 'unexpected'):
                    with self.subTest(fn='plan', action=action, extra=extra):
                        bad = dict(self._plan_payload(action), **{extra: ['id']})
                        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                            remote_cluster_actions.plan(bad, self.workspace)
                        self.assertEqual(ctx.exception.code, 'invalid_request')
                    with self.subTest(fn='options', action=action, extra=extra):
                        bad = self._plan_payload(action, options={extra: 'bad'})
                        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                            remote_cluster_actions.plan(bad, self.workspace)
                        self.assertEqual(ctx.exception.code, 'invalid_request')
                    with self.subTest(fn='run', action=action, extra=extra):
                        bad = {
                            'connection': self._conn_dict('n1'), 'profile_id': 'n1', 'action': action,
                            'options': {}, 'review_token': 'tok', 'typed': 'galera-1',
                            'progress_id': 'a' * 32, extra: 'tampered',
                        }
                        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                            remote_cluster_actions.run(bad, self.workspace)
                        self.assertEqual(ctx.exception.code, 'invalid_request')
            for extra in ('argv', 'command', 'unit'):
                with self.assertRaises(remote_actions.RemoteActionRefusal):
                    remote_cluster_actions.cancel({'connection': self._conn_dict('n1'), 'profile_id': 'n1',
                                                   'progress_id': 'a' * 32, extra: 1}, self.workspace)
                with self.assertRaises(remote_actions.RemoteActionRefusal):
                    remote_cluster_actions.acknowledge({'connection': self._conn_dict('n1'), 'profile_id': 'n1',
                                                        extra: 1}, self.workspace)
            get_secret.assert_not_called()
        self.assertEqual(self.sql_opens, [])
        self.assertEqual(self.ro_cmds, [])
        self.assertEqual(self.write_cmds, [])

    def test_t2_injection_units_and_double_dash_after_verb_refused_before_find_ssh(self):
        bad_units = ('foo;id.service', '-x.service', '=foo.service', 'foo\\x2dbar.service', 'a' * 201 + '.service')
        with mock.patch.object(sftp, 'find_ssh') as find_ssh:
            for unit in bad_units:
                for argv in (
                    ['sudo', '-n', '--', 'systemctl', 'restart', unit],
                    ['sudo', '-n', '--', 'systemctl', 'start', unit],
                    ['sudo', '-n', '--', 'systemctl', 'start', '--no-block', unit],
                ):
                    with self.subTest(argv=argv), self.assertRaises(ValueError):
                        galera_host._command(argv, remote_action=True)
            for bad_argv in (
                ['sudo', '-n', '--', 'systemctl', 'restart', '--', 'mariadb.service'],
                ['sudo', '-n', '--', 'systemctl', 'start', '--', 'mariadb.service'],
                ['sudo', '-n', '--', 'systemctl', 'start', '--no-block', '--', 'mariadb.service'],
                ['sudo', '-n', '--', 'galera_new_cluster', '--extra'],
            ):
                with self.subTest(argv=bad_argv), self.assertRaises(ValueError):
                    galera_host._command(bad_argv, remote_action=True)
            find_ssh.assert_not_called()

        # Verify galera_recovery.commands still emits the 8ff7cc0b forms (no -- after verb, start --no-block).
        inst = {
            'kind': 'systemd', 'unit': 'mariadb.service', 'os_user': 'mysql',
            'datadir': '/var/lib/mysql', 'state_dir': '/var/lib/mysql',
            'config': {
                'wsrep_cluster_address': 'gcomm://db1.example,db2.example',
                'wsrep_new_cluster': False,
                'pc.ignore_sb': False, 'pc.ignore_quorum': False,
                'bootstrap_matches': True, 'defaults_file': None,
            },
        }
        gvw1 = galera_recovery.parse_gvwstate(_gvwstate_bytes(GCOMM_1, (GCOMM_1, GCOMM_2)).decode('utf-8'))
        gvw2 = galera_recovery.parse_gvwstate(_gvwstate_bytes(GCOMM_2, (GCOMM_1, GCOMM_2)).decode('utf-8'))
        gra = galera_recovery.parse_grastate(_grastate_bytes(STATE_UUID, 10, safe=1).decode('utf-8'))
        ranked = galera_recovery.rank([
            {'name': 'n1', 'running': False, 'state_uuid': STATE_UUID, 'seqno': 10, 'safe_to_bootstrap': True,
             'source': 'grastate', 'grastate': gra, 'gvwstate': gvw1, 'pc_recovery': True, 'gcomm_uuid': GCOMM_1, 'install': inst},
            {'name': 'n2', 'running': False, 'state_uuid': STATE_UUID, 'seqno': 10, 'safe_to_bootstrap': False,
             'source': 'grastate', 'grastate': dict(gra, safe_to_bootstrap=False), 'gvwstate': gvw2, 'pc_recovery': True,
             'gcomm_uuid': GCOMM_2, 'install': inst},
        ])
        self.assertEqual(ranked['decision'], 'restart_all')
        cmds = galera_recovery.commands(ranked['nodes'][0], 'mariadb', 'galera', inst, ssh_user='ops', sudo=True)
        start_row = next(r for r in cmds if r['id'] == 'start')
        self.assertEqual(start_row['argv'], ['sudo', '-n', '--', 'systemctl', 'start', '--no-block', 'mariadb.service'])

    def test_t3_token_replay_expiry_clock_typed_ack_order_and_drift_refusals(self):
        # 1. Wrong typed guard on Production rolling restart (profile name instead of topology name) -> audited refused.
        p_roll = remote_cluster_actions.plan(
            self._plan_payload('galera_rolling_restart', pid='n1', options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        bad_typed = remote_cluster_actions.run(
            self._run_payload(p_roll, typed='galera-1', options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        self.assertEqual(bad_typed['status'], 'refused')
        self.assertEqual(bad_typed['outcome'], 'typed_guard')
        self.assertEqual(self.write_cmds, [])

        # 2. Tampered order at run time -> audited refused.
        bad_order = remote_cluster_actions.run(
            self._run_payload(p_roll, typed=self.GROUP_NAME, options={'order': ['n3', 'n2', 'n1']}),
            self.workspace,
        )
        self.assertEqual(bad_order['status'], 'refused')
        self.assertEqual(bad_order['outcome'], 'review')
        self.assertEqual(self.write_cmds, [])

        # 3. Cross-operation replay: Phase 2 token cannot run Phase 3 ic_restart_member.
        members = [
            [GR_UUID_1, 'db1.example', 3306, 'ONLINE', 'PRIMARY'],
            [GR_UUID_2, 'db2.example', 3306, 'ONLINE', 'SECONDARY'],
            [GR_UUID_3, 'db3.example', 3306, 'ONLINE', 'SECONDARY'],
        ]
        self.host_sql['db2.example'] = _ic_sql_state('db2.example', 102, GR_UUID_2, members)
        # n2 now answers as a Group Replication member: drop its saved Galera node access, or
        # Phase 2 refuses cluster_state_unreadable (saved Galera evidence, no live membership).
        self.store.galera_node_delete('n2')
        p2_tok = remote_actions.plan(self._plan_payload('service_restart', pid='n2'), self.workspace)
        cross = remote_cluster_actions.run(
            {
                'connection': self._conn_dict('n2'), 'profile_id': 'n2', 'action': 'ic_restart_member',
                'options': {}, 'review_token': p2_tok['review_token'], 'typed': 'galera-2',
                'progress_id': p2_tok['progress_id'],
            },
            self.workspace,
        )
        self.assertEqual(cross['status'], 'refused')
        self.assertEqual(cross['outcome'], 'review')

        # 4. Single-use replay, monotonic expiry, backwards wall-clock step (> 5 s).
        mono = [2000.0]
        wall = [1700000000.0]
        self.workspace.review_tokens = review_tokens.ReviewTokens(ttl=300, clock=lambda: mono[0], wall_clock=lambda: wall[0])
        p_ic = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n2'), self.workspace)
        mono[0] += 301.0
        exp = remote_cluster_actions.run(self._run_payload(p_ic, typed='galera-2'), self.workspace)
        self.assertEqual(exp['status'], 'refused')
        self.assertEqual(exp['outcome'], 'review')

        p_back = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n2'), self.workspace)
        wall[0] -= 10.0
        back = remote_cluster_actions.run(self._run_payload(p_back, typed='galera-2'), self.workspace)
        self.assertEqual(back['status'], 'refused')
        self.assertEqual(back['outcome'], 'review')
        self.workspace.review_tokens = review_tokens.ReviewTokens()

        p_ok = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n2'), self.workspace)
        ok_res = remote_cluster_actions.run(self._run_payload(p_ok, typed='galera-2'), self.workspace)
        self.assertEqual(ok_res['status'], 'done')
        replay = remote_cluster_actions.run(self._run_payload(p_ok, typed='galera-2'), self.workspace)
        self.assertEqual(replay['status'], 'refused')
        self.assertEqual(replay['outcome'], 'review')
        self.assertEqual(len(self.write_cmds), 1)

        # 5. Bumped remote_access.revision, Read-only flip, recreated topology (group_generation), edited endpoint.
        p_rev = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n2'), self.workspace)
        cur = self.store.remote_access_get('n2')
        self.store.remote_access_save('n2', {'ssh_connection_id': self.nodes['n2']['ssh']['id'], 'unit': 'mariadb.service'},
                                      expect_revision=cur['revision'])
        res_rev = remote_cluster_actions.run(self._run_payload(p_rev, typed='galera-2'), self.workspace)
        self.assertEqual(res_rev['status'], 'refused')
        self.assertEqual(res_rev['outcome'], 'review')

        p_ro = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n2'), self.workspace)
        self.store.save('profile', {
            'name': 'galera-2', 'host': 'db2.example', 'port': 3306, 'user': 'ops',
            'type': 'production', 'read_only': True, 'group': self.GROUP_NAME,
            'group_generation': self.nodes['n2']['profile']['group_generation'],
        }, 'n2', password=self.nodes['n2']['db_pw'], remember=True)
        res_ro = remote_cluster_actions.run(self._run_payload(p_ro, typed='galera-2'), self.workspace)
        self.assertEqual(res_ro['status'], 'refused')
        self.assertEqual(res_ro['outcome'], 'read_only')
        # Restore writable.
        self.store.save('profile', {
            'name': 'galera-2', 'host': 'db2.example', 'port': 3306, 'user': 'ops',
            'type': 'production', 'read_only': False, 'group': self.GROUP_NAME,
            'group_generation': self.nodes['n2']['profile']['group_generation'],
        }, 'n2', password=self.nodes['n2']['db_pw'], remember=True)

        p_gen = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n2'), self.workspace)
        self.store.delete_connection_group(self.GROUP_NAME)
        self.store.save_connection_group(self.GROUP_NAME, ['n1', 'n2', 'n3'], previous_name=self.GROUP_NAME)
        res_gen = remote_cluster_actions.run(self._run_payload(p_gen, typed='galera-2'), self.workspace)
        self.assertEqual(res_gen['status'], 'refused')
        self.assertEqual(res_gen['outcome'], 'review')

        # 6. Bootstrap token run with ack=False -> audited refused, zero SSH spawns.
        for pid in ('n1', 'n2', 'n3'):
            self.nodes[pid]['profile'] = self.store.get('profile', pid)
            self._save_galera_node(pid)
        self._stop_node('n1', seqno=150, safe=1)
        self._stop_node('n2', seqno=140, safe=0)
        self._stop_node('n3', seqno=140, safe=0)
        p_boot = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}), self.workspace)
        no_ack = remote_cluster_actions.run(
            self._run_payload(p_boot, typed='galera-1', options={'ack': False}), self.workspace)
        self.assertEqual(no_ack['status'], 'refused')
        self.assertEqual(no_ack['outcome'], 'missing_ack')
        self.assertEqual(len(self.write_cmds), 1)

        # 7. Edited endpoint -> audited refused.
        self.store.save('profile', {
            'name': 'galera-1', 'host': 'db1-moved.example', 'port': 3306, 'user': 'ops',
            'type': 'production', 'group': self.GROUP_NAME,
            'group_generation': self.store.get('profile', 'n1')['group_generation'],
        }, 'n1', password=self.nodes['n1']['db_pw'], remember=True)
        res_ep = remote_cluster_actions.run(
            self._run_payload(p_boot, typed='galera-1', options={'ack': True}), self.workspace)
        self.assertEqual(res_ep['status'], 'refused')
        self.assertEqual(len(self.write_cmds), 1)

    def test_t4_proof_and_stopped_last_proved_refusals(self):
        # Running server (rolling restart): warning proof on n2 -> refused.
        self.host_sql['db2.example']['main_pid'] = []
        self.host_sftp['db2.example'].pop('/run/mysqld/mysqld.pid', None)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
        self.assertEqual(ctx.exception.code, 'proof_warning')

        # Running server (rolling restart): unknown proof on n2 (PID matches, no start time) -> refused.
        saved_sql, saved_show = dict(self.host_sql['db2.example']), self.host_show['db2.example']
        self.host_sql['db2.example']['main_pid'] = [['102']]
        self.host_show['db2.example'] = _show_block(unit='mariadb.service', pid=102, started='')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
        self.assertEqual(ctx.exception.code, 'proof_unknown')
        self.host_sql['db2.example'], self.host_show['db2.example'] = saved_sql, saved_show

        # Running server (ic_restart_member): failed proof (wrong PID) -> refused.
        members = [
            [GR_UUID_1, 'db1.example', 3306, 'ONLINE', 'PRIMARY'],
            [GR_UUID_2, 'db2.example', 3306, 'ONLINE', 'SECONDARY'],
            [GR_UUID_3, 'db3.example', 3306, 'ONLINE', 'SECONDARY'],
        ]
        self.host_sql['db1.example'] = _ic_sql_state('db1.example', 999, GR_UUID_1, members)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n1'), self.workspace)
        self.assertEqual(ctx.exception.code, 'proof_failed')

        # Stopped server (galera_rejoin): changed /etc/hostname -> proof_mismatch.
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2, cluster_weight=2)
        self._stop_node('n3', seqno=90, safe=0)
        self.host_sftp['db3.example']['/etc/hostname'] = b'wrong-host\n'
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'proof_mismatch')

        # Stopped server (galera_rejoin): gvwstate.dat UUID mismatch -> galera_uuid_mismatch.
        self.host_sftp['db3.example']['/etc/hostname'] = b'db3\n'
        self.host_sftp['db3.example']['/var/lib/mysql/gvwstate.dat'] = _gvwstate_bytes(GCOMM_1)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_uuid_mismatch')

        # Stopped server (galera_bootstrap): missing last_proved -> proof_missing.
        self._stop_node('n1', seqno=200, safe=1)
        self._stop_node('n2', seqno=190, safe=0)
        self._stop_node('n3', seqno=190, safe=0)
        cur = self.store.remote_access_get('n1')
        self.store.remote_access_delete('n1', expect_revision=cur['revision'])
        self.store.remote_access_save('n1', {'ssh_connection_id': self.nodes['n1']['ssh']['id'], 'unit': 'mariadb.service'})
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}), self.workspace)
        self.assertEqual(ctx.exception.code, 'proof_missing')

    def test_t5_per_verb_sudo_and_all_user_refusals(self):
        # 1. restart-only sudoers refuses galera_rejoin (start).
        self._stop_node('n3', seqno=90, safe=0)
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2, cluster_weight=2)
        self.host_sudo_ok['db3.example'] = {'restart'}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'sudo_denied')
        self.assertIn('systemctl start mariadb.service', ctx.exception.sudoers_line)

        # 2. restart-only sudoers refuses MariaDB galera_bootstrap (galera_new_cluster).
        self._stop_node('n1', seqno=200, safe=1)
        self._stop_node('n2', seqno=190, safe=0)
        self.host_sudo_ok['db1.example'] = {'restart', 'start', 'stop'}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}), self.workspace)
        self.assertEqual(ctx.exception.code, 'sudo_denied')
        self.assertIn('/usr/bin/galera_new_cluster', ctx.exception.sudoers_line)

        # 3. Missing sudo on one member blocks galera_rolling_restart.
        for pid, os_pid, gcomm in (('n1', 101, GCOMM_1), ('n2', 102, GCOMM_2), ('n3', 103, GCOMM_3)):
            host = self.nodes[pid]['host']
            self.host_sql[host] = _galera_sql_state(host, os_pid, gcomm)
            self.host_show[host] = _show_block(unit='mariadb.service', pid=os_pid, started='@1700000000')
        self.host_sudo_ok['db1.example'] = {'restart'}
        self.host_sudo_ok['db2.example'] = {'restart'}
        self.host_sudo_override[('db3.example', 'restart')] = {
            'exit_code': 127, 'output': 'sh: 1: sudo: not found\n', 'truncated': False, 'outcome': 'error', 'reason': None,
        }
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
        self.assertEqual(ctx.exception.code, 'sudo_missing')

        # 4. SSH user ALL (any case) refuses with sudoers_line=None (before any remote SSH call).
        self.host_sudo_override.clear()
        saved_all = ssh_connections.save(self.store, {
            'connection': {'name': 'ALL SSH', 'host': 'db1.example', 'port': 22, 'user': 'AlL', 'auth': 'agent'},
        })['connection']
        cur = self.store.remote_access_get('n1')
        self.store.remote_access_save('n1', {'ssh_connection_id': saved_all['id'], 'unit': 'mariadb.service'},
                                      expect_revision=cur['revision'])
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
        self.assertEqual(ctx.exception.code, 'sudo_unknown')
        self.assertIsNone(ctx.exception.sudoers_line)

    def test_t6_ssh_transport_trust_and_known_hosts_tampering_including_in_spawn_guard(self):
        # 1. Dangerous ssh -G options refused pre-spawn.
        for bad_opt in (
            {'proxycommand': 'nc %h %p'},
            {'proxyjump': 'bastion.example'},
            {'remotecommand': 'id'},
            {'controlmaster': 'yes'},
        ):
            self.host_ssh_g_extra['db2.example'] = bad_opt
            with self.subTest(bad_opt=bad_opt), self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
            self.assertEqual(ctx.exception.code, 'transport_untrusted')
        self.host_ssh_g_extra.clear()

        # 2. @cert-authority in known_hosts refused.
        self.host_keygen_override['db1.example'] = b'@cert-authority db1.example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA\n'
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
        self.assertIn(ctx.exception.code, ('host_key_unknown', 'transport_untrusted'))
        self.host_keygen_override.clear()

        # 3. known_hosts tampered AFTER node 0 finishes and BEFORE node 1 spawns -> node 1 refused pre-spawn!
        def tamper_node1_kh_after_node0(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            self.next_pid += 1
            info = self.nodes[self.host_to_pid[host]]
            self.host_show[host] = _show_block(unit='mariadb.service', pid=self.next_pid, started='@1700000200')
            self.host_sql[host] = _galera_sql_state(
                host, self.next_pid, info['gcomm'], state_uuid=STATE_UUID, cluster_size=3, cluster_weight=3,
                now='1700000205', uptime='5')
            if host == 'db2.example':
                # Tamper db3.example host key before node 1 runs.
                new_line, _fp = _fake_ssh_pubkey_line('db3.example', seed=b'evil-mitm-key')
                kh = self.nodes['n3']['kh_path']
                lines = [l for l in kh.read_text(encoding='utf-8').splitlines(True) if not l.startswith('db3.example ')]
                kh.write_text(''.join(lines) + new_line, encoding='utf-8')
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        self.write_handler = tamper_node1_kh_after_node0
        p_roll = remote_cluster_actions.plan(
            self._plan_payload('galera_rolling_restart', pid='n1', options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        res = remote_cluster_actions.run(
            self._run_payload(p_roll, typed=self.GROUP_NAME, options={'order': ['n2', 'n3', 'n1']}),
            self.workspace,
        )
        self.assertEqual(res['status'], 'partial')
        self.assertEqual([c[0] for c in self.write_cmds], ['db2.example'])
        self.assertEqual([s['outcome'] for s in res['steps']], ['ok', 'not_sent', 'not_sent'])

        # 4. Tampering known_hosts RIGHT BEFORE Popen inside _SpawnGuard on single-node action -> refused, zero spawns!
        self.write_handler = None
        self.write_cmds.clear()
        self._stop_node('n1', seqno=300, safe=1)
        self._stop_node('n2', seqno=290, safe=0)
        # Restore n3 key so plan succeeds.
        kh3 = self.nodes['n3']['kh_path']
        lines = [l for l in kh3.read_text(encoding='utf-8').splitlines(True) if not l.startswith('db3.example ')]
        kh3.write_text(''.join(lines) + self.nodes['n3']['kh_line'], encoding='utf-8')
        self._stop_node('n3', seqno=290, safe=0)

        p_boot = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}), self.workspace)

        orig_fake = self._fake_host_run

        def tamper_before_spawn(argv, record, secret, timeout_s, cancel=None, **kwargs):
            if kwargs.get('remote_action'):
                evil_line, _fp = _fake_ssh_pubkey_line('db1.example', seed=b'spawn-guard-mitm')
                kh1 = self.nodes['n1']['kh_path']
                rest = [l for l in kh1.read_text(encoding='utf-8').splitlines(True) if not l.startswith('db1.example ')]
                kh1.write_text(''.join(rest) + evil_line, encoding='utf-8')
            return orig_fake(argv, record, secret, timeout_s, cancel=cancel, **kwargs)

        with mock.patch.object(galera_host, 'run', side_effect=tamper_before_spawn):
            res_sg = remote_cluster_actions.run(
                self._run_payload(p_boot, typed='galera-1', options={'ack': True}), self.workspace)
        self.assertEqual(res_sg['status'], 'refused')
        self.assertEqual(res_sg['outcome'], 'host_key_changed')
        self.assertEqual(self.write_cmds, [])

    def test_t7_galera_bootstrap_refusals(self):
        # 1. Plan succeeds without ack (reporting requires_ack), run without ack refuses missing_ack
        # with zero SSH spawns and token preserved for a corrected run with ack.
        self._stop_node('n1', seqno=200, safe=1)
        self._stop_node('n2', seqno=190, safe=0)
        self._stop_node('n3', seqno=180, safe=0)
        boot_plan = remote_cluster_actions.plan(
            self._plan_payload('galera_bootstrap', pid='n1', options={}), self.workspace)
        self.assertEqual(boot_plan['cluster_impact']['requires_ack'], 'no_separate_bootstrap')
        no_ack = remote_cluster_actions.run(
            self._run_payload(boot_plan, typed='galera-1', options={}), self.workspace)
        self.assertEqual(no_ack['status'], 'refused')
        self.assertEqual(no_ack['outcome'], 'missing_ack')
        self.assertEqual(no_ack['steps'][0]['outcome'], 'not_sent')
        self.assertEqual(self.write_cmds, [])
        ok_after = remote_cluster_actions.run(
            self._run_payload(boot_plan, typed='galera-1', options={'ack': 'no_separate_bootstrap'}),
            self.workspace)
        self.assertEqual(ok_after['status'], 'done')
        self.assertEqual(len(self.write_cmds), 1)
        self.write_cmds.clear()
        self._stop_node('n1', seqno=200, safe=1)

        # 2. Another node has higher seqno -> galera_not_highest_seqno.
        self._stop_node('n1', seqno=200, safe=1)
        self._stop_node('n2', seqno=250, safe=1)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n1', options={'ack': True}), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_not_highest_seqno')

        # 3. Target has highest seqno but safe_to_bootstrap == 0 -> refused, grastate.dat untouched.
        self._stop_node('n2', seqno=250, safe=0)
        before_gra = self.host_sftp['db2.example']['/var/lib/mysql/grastate.dat']
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_safe_to_bootstrap_zero')
        self.assertEqual(self.host_sftp['db2.example']['/var/lib/mysql/grastate.dat'], before_gra)

        # 4. Complete gvwstate.dat Primary view with pc.recovery=ON -> advise restart_all.
        self._stop_node('n1', seqno=240, safe=0, gvwstate=_gvwstate_bytes(GCOMM_1))
        self._stop_node('n2', seqno=250, safe=1, gvwstate=_gvwstate_bytes(GCOMM_2))
        self._stop_node('n3', seqno=245, safe=0, gvwstate=_gvwstate_bytes(GCOMM_3))
        for pid in ('n1', 'n2', 'n3'):
            self._save_galera_node(pid, config_overrides={'pc.recovery': True})
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_use_restart_all')
        for pid in ('n1', 'n2', 'n3'):
            self._save_galera_node(pid, config_overrides={'pc.recovery': False})

        # 5. Unreconciled seqno: -1 on any node -> galera_seqno_unreconciled.
        self._stop_node('n1', seqno=-1, safe=0)
        self._stop_node('n2', seqno=250, safe=1)
        self._stop_node('n3', seqno=245, safe=0)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_seqno_unreconciled')

        # 6. Divergent state_uuid -> galera_divergent_history.
        self._stop_node('n1', seqno=240, safe=0, state_uuid=OTHER_STATE_UUID)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_divergent_history')

        # 7. pc.ignore_sb not confirmed OFF -> galera_quorum_override.
        self._stop_node('n1', seqno=240, safe=0, state_uuid=STATE_UUID)
        self._save_galera_node('n1', config_overrides={'pc.ignore_sb': None})
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_quorum_override')
        self._save_galera_node('n1', config_overrides={'pc.ignore_sb': False})

        # 8. Primary component still alive on any node -> galera_primary_alive.
        self.host_sql['db3.example'] = _galera_sql_state('db3.example', 103, GCOMM_3, cluster_size=1, cluster_weight=1)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_primary_alive')
        self._stop_node('n3', seqno=245, safe=0)

        # 9. MariaDB unit != mariadb.service -> galera_bootstrap_unit.
        self.nodes['n2']['unit'] = 'mysql.service'
        cur = self.store.remote_access_get('n2')
        self.store.remote_access_save('n2', {'ssh_connection_id': self.nodes['n2']['ssh']['id'], 'unit': 'mysql.service'},
                                      expect_revision=cur['revision'])
        self._record_proof('n2', unit='mysql.service')
        self.host_show['db2.example'] = _show_block(unit='mysql.service', active='inactive', sub='dead', pid=0, started='')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_bootstrap_unit')

        # 10. PXC with mysql@bootstrap.service enabled / unverified -> pxc_bootstrap_enabled.
        self._save_galera_node('n2', engine='mysql', product='pxc', unit='mysql.service',
                               config_overrides={'bootstrap_unit': 'mysql@bootstrap.service', 'bootstrap_enabled': True})
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}), self.workspace)
        self.assertEqual(ctx.exception.code, 'pxc_bootstrap_enabled')

        # 11. Unlinked member (incomplete inventory) -> unlinked_member.
        self.store.remote_access_delete('n3', expect_revision=self.store.remote_access_get('n3')['revision'])
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_bootstrap', pid='n2', options={'ack': True}), self.workspace)
        self.assertEqual(ctx.exception.code, 'unlinked_member')

    def test_t7_galera_rejoin_rolling_and_ic_quorum_refusals(self):
        # 1. galera_rejoin: no Primary Synced peer (only Donor/Desynced) -> galera_no_primary_peer.
        self._stop_node('n3', seqno=100, safe=0)
        self.host_sql['db1.example'] = _galera_sql_state(
            'db1.example', 101, GCOMM_1, comp='Primary', local_state=2, comment='Donor/Desynced', ready='ON')
        self.host_sql['db2.example'] = {'down': True}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_no_primary_peer')

        # 1b. galera_rejoin: two one-node Primary components of this node's cluster -> galera_split_brain.
        # (A peer reporting another cluster's UUID is skipped instead: OPUS N8, test_remote_cluster_rmfe3.)
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, state_uuid=STATE_UUID, cluster_size=1, cluster_weight=1)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, state_uuid=STATE_UUID, cluster_size=1, cluster_weight=1)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_split_brain')

        # 2. galera_rejoin: persistent wsrep_new_cluster on target -> galera_bootstrap_config.
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2, cluster_weight=2)
        self._save_galera_node('n3', config_overrides={'wsrep_new_cluster': True})
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rejoin', pid='n3'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_bootstrap_config')
        self._save_galera_node('n3', config_overrides={'wsrep_new_cluster': False})

        # 3. galera_rolling_restart: 2-node equal-weight Galera -> galera_quorum_loss.
        self.store.save_connection_group('galera-two', ['n1', 'n2'])
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=2, cluster_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=2, cluster_weight=2)
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(
                self._plan_payload('galera_rolling_restart', pid='n1', connection=self._conn_dict('n1', group_name='galera-two')),
                self.workspace,
            )
        self.assertEqual(ctx.exception.code, 'galera_quorum_loss')

        # 3b. galera_rolling_restart: 3-node weighted (2, 1, 1) -> stopping weight-2 node loses majority -> galera_quorum_loss.
        self.store.save_connection_group(self.GROUP_NAME, ['n1', 'n2', 'n3'], previous_name=self.GROUP_NAME)
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=3, cluster_weight=4, pc_weight=2)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=3, cluster_weight=4, pc_weight=1)
        self.host_sql['db3.example'] = _galera_sql_state('db3.example', 103, GCOMM_3, cluster_size=3, cluster_weight=4, pc_weight=1)
        self.host_show['db3.example'] = _show_block(unit='mariadb.service', pid=103, started='@1700000000')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
        self.assertEqual(ctx.exception.code, 'galera_quorum_loss')

        # 4. galera_rolling_restart: 3-node with unlinked member -> unlinked_member.
        self.store.save_connection_group(self.GROUP_NAME, ['n1', 'n2', 'n3'], previous_name=self.GROUP_NAME)
        self.host_sql['db1.example'] = _galera_sql_state('db1.example', 101, GCOMM_1, cluster_size=3, cluster_weight=3)
        self.host_sql['db2.example'] = _galera_sql_state('db2.example', 102, GCOMM_2, cluster_size=3, cluster_weight=3)
        self.host_sql['db3.example'] = _galera_sql_state('db3.example', 103, GCOMM_3, cluster_size=3, cluster_weight=3)
        self.host_show['db3.example'] = _show_block(unit='mariadb.service', pid=103, started='@1700000000')
        self.store.remote_access_delete('n3', expect_revision=self.store.remote_access_get('n3')['revision'])
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('galera_rolling_restart', pid='n1'), self.workspace)
        self.assertEqual(ctx.exception.code, 'unlinked_member')
        self.store.remote_access_save('n3', {'ssh_connection_id': self.nodes['n3']['ssh']['id'], 'unit': 'mariadb.service'})

        # 5. ic_restart_member refusals: 2-node IC, 3-node with UNREACHABLE, sole ONLINE PRIMARY, bootstrap_group=ON, start_on_boot=OFF.
        cases = (
            ('two_node_ic', [
                [GR_UUID_1, 'db1.example', 3306, 'ONLINE', 'PRIMARY'],
                [GR_UUID_2, 'db2.example', 3306, 'ONLINE', 'SECONDARY'],
            ], 1, 0, 'gr_quorum_loss'),
            ('three_node_unreachable', [
                [GR_UUID_1, 'db1.example', 3306, 'ONLINE', 'PRIMARY'],
                [GR_UUID_2, 'db2.example', 3306, 'ONLINE', 'SECONDARY'],
                [GR_UUID_3, 'db3.example', 3306, 'UNREACHABLE', 'SECONDARY'],
            ], 1, 0, 'gr_unhealthy_member'),
            ('sole_online_primary', [
                [GR_UUID_1, 'db1.example', 3306, 'ONLINE', 'PRIMARY'],
            ], 1, 0, 'gr_sole_member'),
            ('bootstrap_on', [
                [GR_UUID_1, 'db1.example', 3306, 'ONLINE', 'PRIMARY'],
                [GR_UUID_2, 'db2.example', 3306, 'ONLINE', 'SECONDARY'],
                [GR_UUID_3, 'db3.example', 3306, 'ONLINE', 'SECONDARY'],
            ], 1, 1, 'gr_bootstrap_on'),
            ('start_on_boot_off', [
                [GR_UUID_1, 'db1.example', 3306, 'ONLINE', 'PRIMARY'],
                [GR_UUID_2, 'db2.example', 3306, 'ONLINE', 'SECONDARY'],
                [GR_UUID_3, 'db3.example', 3306, 'ONLINE', 'SECONDARY'],
            ], 0, 0, 'gr_start_on_boot_off'),
        )
        for label, mems, sob, boot, expected_code in cases:
            with self.subTest(case=label):
                self.host_sql['db1.example'] = _ic_sql_state(
                    'db1.example', 101, GR_UUID_1, mems, start_on_boot=sob, bootstrap_group=boot)
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
                    remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n1'), self.workspace)
                self.assertEqual(ctx.exception.code, expected_code)

    def test_t8_concurrency_pending_ack_cancel_timeout_crash_and_secret_redaction(self):
        members = [
            [GR_UUID_1, 'db1.example', 3306, 'ONLINE', 'PRIMARY'],
            [GR_UUID_2, 'db2.example', 3306, 'ONLINE', 'SECONDARY'],
            [GR_UUID_3, 'db3.example', 3306, 'ONLINE', 'SECONDARY'],
        ]
        self.host_sql['db1.example'] = _ic_sql_state('db1.example', 101, GR_UUID_1, members)

        # 1. Cross-process pending claim blocks concurrent runs; acknowledge enforces timeout wait.
        stale_audit = dbops.AuditTrail(
            self.store, remote_cluster_actions.OPERATION, 'ui',
            connection=self._conn_dict('n1'), safety={'type': 'production', 'read_only': False},
        )
        stale_audit.attempt(
            ['sudo -n -- systemctl restart mariadb.service'],
            target={
                'action': 'ic_restart_member', 'profile_id': 'n1', 'unit': 'mariadb.service',
                'ssh_id': self.nodes['n1']['ssh']['id'],
                'spawned_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
            },
        )
        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n1'), self.workspace)
        self.assertEqual(ctx.exception.code, 'pending_audit')

        with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx:
            remote_cluster_actions.acknowledge({'connection': self._conn_dict('n1'), 'profile_id': 'n1'}, self.workspace)
        self.assertEqual(ctx.exception.code, 'too_soon')

        # Backdate spawned_at past SSH + verification + after-report + PENDING_MARGIN -> acknowledge clears claim.
        old_ts = (datetime.datetime.now(datetime.timezone.utc)
                  - datetime.timedelta(seconds=3000)).isoformat()
        conn = self.store._transaction()
        try:
            row = conn.execute('SELECT target FROM audit WHERE id = ?', (stale_audit.id,)).fetchone()
            target = json.loads(row[0])
            target['spawned_at'] = old_ts
            conn.execute('UPDATE audit SET attempted_at = ?, target = ? WHERE id = ?',
                         (old_ts, json.dumps(target), stale_audit.id))
            conn.execute('COMMIT')
        finally:
            conn.close()
        ack_res = remote_cluster_actions.acknowledge(
            {'connection': self._conn_dict('n1'), 'profile_id': 'n1'}, self.workspace)
        self.assertTrue(ack_res['acknowledged'])
        self.assertEqual(ack_res['audit_id'], stale_audit.id)

        # 2. Cancel before spawn -> refused (cancelled), zero spawns; wrong owner cannot cancel.
        p_pre = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n1'), self.workspace)
        entered = threading.Event()
        release = threading.Event()
        orig_secret = cluster_recovery._secret

        def slow_secret(rec):
            entered.set()
            release.wait(_HANDSHAKE_S)
            return orig_secret(rec)

        out_box = []
        with mock.patch.object(cluster_recovery, '_secret', side_effect=slow_secret):
            t = threading.Thread(
                target=lambda: out_box.append(remote_cluster_actions.run(self._run_payload(p_pre, typed='galera-1'), self.workspace)),
                daemon=True,
            )
            t.start()
            try:
                self.assertTrue(entered.wait(_HANDSHAKE_S), 'the run never read its secret')
                with self.assertRaises(remote_actions.RemoteActionRefusal) as ctx_own:
                    remote_cluster_actions.cancel(
                        {'connection': self._conn_dict('n1'), 'profile_id': 'n1', 'progress_id': 'b' * 32}, self.workspace)
                self.assertEqual(ctx_own.exception.code, 'not_owner')
                # Both remote_cluster_actions.cancel and remote_actions.cancel work on cluster ops.
                self.assertEqual(
                    remote_cluster_actions.cancel(
                        {'connection': self._conn_dict('n1'), 'profile_id': 'n1', 'progress_id': p_pre['progress_id']},
                        self.workspace,
                    ),
                    {'cancelled': True},
                )
            finally:
                release.set()
            t.join(_JOIN_S)
            self.assertFalse(t.is_alive(), 'the run did not finish after the release')
        self.assertEqual(len(out_box), 1, 'the run thread raised')
        self.assertEqual(out_box[0]['status'], 'refused')
        self.assertEqual(out_box[0]['outcome'], 'cancelled')
        self.assertEqual(self.write_cmds, [])

        # 3. Post-spawn timeout + secret split across preview cap boundary -> status='unknown' + redacted!
        p_unk = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n1'), self.workspace)
        ssh_sec = self.nodes['n1']['ssh_pw']
        db_sec = self.nodes['n1']['db_pw']

        def timeout_with_split_secrets(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            padding = 'x' * (remote_actions.PREVIEW_CAP - 5)
            return {
                'exit_code': None,
                'output': padding + ssh_sec + ' ' + db_sec[:7],
                'truncated': True,
                'outcome': 'unknown',
                'reason': 'SSH timed out; it may have run. ' + ssh_sec + ' ' + db_sec,
            }

        self.write_handler = timeout_with_split_secrets
        res_unk = remote_cluster_actions.run(self._run_payload(p_unk, typed='galera-1'), self.workspace)
        self.assertEqual(res_unk['status'], 'unknown')
        self.assertEqual(res_unk['outcome'], 'unknown')
        blob = json.dumps(res_unk)
        self.assertNotIn(ssh_sec, blob)
        self.assertNotIn(db_sec, blob)
        self.assertNotIn(db_sec[:7], res_unk['steps'][0]['output'])
        latest_audit = self.store.audit_records()[0]
        self.assertEqual(latest_audit['status'], 'unknown')
        audit_blob = json.dumps(latest_audit)
        self.assertNotIn(ssh_sec, audit_blob)
        self.assertNotIn(db_sec, audit_blob)

        # 4. Post-spawn local exception -> raises RunOutcomeUnknown (never refused) and marks audit unknown.
        p_crash = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n1'), self.workspace)

        def crash_after_spawn(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            raise RuntimeError('local crash carrying ' + ssh_sec)

        self.write_handler = crash_after_spawn
        with self.assertRaises(cluster_recovery.RunOutcomeUnknown) as ctx_crash:
            remote_cluster_actions.run(self._run_payload(p_crash, typed='galera-1'), self.workspace)
        self.assertIsNotNone(ctx_crash.exception.audit_id)
        self.assertEqual(ctx_crash.exception.progress_id, p_crash['progress_id'])
        self.assertNotIn(ssh_sec, str(ctx_crash.exception))
        self.assertEqual(self.store.audit_records()[0]['status'], 'unknown')

        # 5. Cancel during verification after exit 0 -> status='done', verification.state='cancelled'.
        in_verify = threading.Event()
        release_verify = threading.Event()
        p_ver = remote_cluster_actions.plan(self._plan_payload('ic_restart_member', pid='n1'), self.workspace)

        def ok_then_slow_verify(host, argv, record, secret, timeout_s, cancel=None, on_spawn=None):
            if on_spawn:
                on_spawn()
            return {'exit_code': 0, 'output': '', 'truncated': False, 'outcome': 'ok', 'reason': None}

        orig_verify = remote_cluster_actions._verify_cluster_node

        def slow_verify(ws, node_ctx, cancel_event):
            in_verify.set()
            release_verify.wait(_HANDSHAKE_S)
            return orig_verify(ws, node_ctx, cancel_event)

        self.write_handler = ok_then_slow_verify
        ver_box = []
        with mock.patch.object(remote_cluster_actions, '_verify_cluster_node', side_effect=slow_verify):
            t = threading.Thread(
                target=lambda: ver_box.append(remote_cluster_actions.run(
                    self._run_payload(p_ver, typed='galera-1'), self.workspace)),
                daemon=True,
            )
            t.start()
            try:
                self.assertTrue(in_verify.wait(_HANDSHAKE_S), 'the run never reached verification')
                self.assertEqual(
                    remote_cluster_actions.cancel(
                        {'connection': self._conn_dict('n1'), 'profile_id': 'n1', 'progress_id': p_ver['progress_id']},
                        self.workspace,
                    ),
                    {'cancelled': True},
                )
            finally:
                release_verify.set()
            t.join(_JOIN_S)
            self.assertFalse(t.is_alive(), 'the run did not finish after the release')
        self.assertEqual(len(ver_box), 1, 'the run thread raised')
        self.assertEqual(ver_box[0]['status'], 'done')
        self.assertEqual(ver_box[0]['steps'][0]['verification']['state'], 'cancelled')


class DefaultTimeoutConstantsTest(unittest.TestCase):
    def test_unpatched_verify_timeout_constants(self):
        self.assertEqual(remote_cluster_actions.VERIFY_TIMEOUT_S, 120)
        self.assertEqual(remote_cluster_actions.VERIFY_GALERA_TIMEOUT_S, 300)


if __name__ == '__main__':
    unittest.main()
