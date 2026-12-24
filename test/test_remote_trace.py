"""Recording authorization with real tokens, saved links, host-key files and audit.

Only lane E1/E2/E3 and SQL/SSH transports are doubles. No server is opened.
"""
import contextlib
import copy
import hashlib
import json
import os
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import myflames
from myflames import galera_host, host_metrics as real_host_metrics, remote_actions, remote_service, remote_trace, sftp, sftp_api, ssh_connections
from test_remote_service_actions import RemoteActionsHarness, _FakeSqlConn, _fake_ssh_pubkey_line, _show_block

_REAL_SFTP_SESSION = sftp.SftpSession


class _PassiveHostSession:
    def __init__(self, label):
        self.label = label
        self.closed = False
        self._password = None

    def alive(self):
        return not self.closed

    def close(self):
        self.closed = True


class TraceHarness(RemoteActionsHarness):
    def setUp(self):
        super().setUp()
        original_query_rows = _FakeSqlConn.query_rows

        def query_rows(conn, sql):
            # Optional thread context uses the same SQL transport as proof.
            # Older fixtures have no P_S rows; exercise the explicit fallback.
            if sql == ('SELECT THREAD_OS_ID, NAME, TYPE, PROCESSLIST_ID FROM performance_schema.threads '
                       'WHERE THREAD_OS_ID IS NOT NULL LIMIT 4096'):
                return []
            if sql == 'SELECT @@performance_schema':
                return [['0']]
            return original_query_rows(conn, sql)

        patch = mock.patch.object(_FakeSqlConn, 'query_rows', query_rows)
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop('MYFLAMES_VAULT_PASSPHRASE', None)
        self.proc_pid, self.proc_start = 104, 333
        self.remote = types.SimpleNamespace(read_pseudo=self.read_pseudo, read_small=self.read_small)
        self.modules = {}
        for name in ('host_metrics', 'host_rules', 'ebpf_catalog'):
            module = types.ModuleType('myflames.' + name)
            self.modules[name] = module
            patch = mock.patch.dict(sys.modules, {'myflames.' + name: module})
            patch.start()
            self.addCleanup(patch.stop)
            patch = mock.patch.object(myflames, name, module, create=True)
            patch.start()
            self.addCleanup(patch.stop)
        self.metrics = self.modules['host_metrics']
        # cached_session: the session an earlier click left open (None: none).
        self.metrics.cached_session = mock.Mock(return_value=self.remote)

        @contextlib.contextmanager
        def session_for(store, profile_id, open_new=False, **kwargs):
            # host_metrics.session_for: a look-only lease unless open_new.
            remote = self.metrics.cached_session(store, profile_id)
            if remote is None and open_new:
                ssh_id = store.remote_access_effective(profile_id)['ssh_connection_id']
                with sftp_api._session(store, ssh_id) as opened:
                    # The cache keeps what a click opened, as sftp_api does.
                    self.metrics.cached_session.return_value = opened
                    yield opened
                return
            yield remote
        self.metrics.session_for = mock.Mock(side_effect=session_for)
        self.ebpf = {'bpftrace': {'path': '/usr/bin/bpftrace', 'version': '0.20.2'}, 'btf': True,
                     'sudo': {'status': 'allowed'}, 'root_login': False}
        self.metrics.readiness = mock.Mock(side_effect=lambda *args, **kwargs: copy.deepcopy(self.ebpf))
        self.metrics.host_report = mock.Mock(return_value={'schema': 'host-1.0'})
        self.metrics.take_sample = mock.Mock(side_effect=[{'t': 10}, {'t': 15}])
        self.metrics.compare = mock.Mock(return_value={'schema': 'host-1.0'})
        self.rules = self.modules['host_rules']
        self.rules.SQL_VARIABLES = ('max_connections', 'back_log')
        self.rules.host_family = mock.Mock(return_value={'family': 'host', 'status': 'ok'})
        self.catalog = self.modules['ebpf_catalog']
        self.catalog.CATALOG = (types.SimpleNamespace(id='cpu_profile'), types.SimpleNamespace(id='syscalls'))
        self.entries = [{'id': 'cpu_profile', 'enabled': True, 'why_not': None, 'overhead': 'low',
                         'options': {'seconds': {'min': 5, 'max': 120, 'default': 30}}},
                        {'id': 'syscalls', 'enabled': True, 'why_not': None, 'overhead': 'high',
                         'options': {'seconds': {'min': 5, 'max': 30, 'default': 10},
                                     'acknowledge_overhead': {'type': 'bool', 'required': True}}}]
        self.catalog.entries = mock.Mock(side_effect=lambda *args: copy.deepcopy(self.entries))
        self.catalog.program = mock.Mock(side_effect=lambda ident, opts, version, pid:
                                         'profile:hz:49 /pid == %d/ { @x = count(); }\n'
                                         'interval:s:%d { exit(); }\n' % (pid, opts['seconds']))
        self.catalog.kill_budget = mock.Mock(side_effect=lambda ident, opts, version: opts['seconds'] + 15)
        self.catalog.parse = mock.Mock(return_value={'kind': 'stacks', 'total': 5, 'stacks': [], 'truncated': False})
        self.trace_commands = []
        self.trace_handler = None
        self.spawn_change = None
        self.spawned = threading.Event()
        patch = mock.patch.object(galera_host, 'run', side_effect=self.transport)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(sftp_api, '_session', side_effect=self.session)
        self.session_opener = patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(remote_trace, '_context_sample', side_effect=ValueError('unavailable'))
        self.context_reader = patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(sftp, 'SftpSession', side_effect=self.pinned_session)
        self.pinned_opener = patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.cleanup_traces)

    def _seed_passive_host_sessions(self):
        """Cache already-open pinned sessions for A and B without logging in."""
        ssh_b = ssh_connections.save(self.store, {'connection': {
            'name': 'DB2 SSH', 'host': 'db2.example', 'user': 'ops', 'auth': 'password'},
            'secret': 'ssh-secret-value-b'})['connection']
        sessions = {}
        for record, label in ((self.ssh, 'HOST-A'), (ssh_b, 'HOST-B')):
            checked = ssh_connections.get(self.store, record['id'])
            alias = remote_service._host_key_alias(checked)
            key = sftp_api.SessionCacheKey(sftp_api._cache_key(checked), True, alias)
            session = _PassiveHostSession(label)
            sessions[checked['id']] = session
            with sftp_api._CACHE_LOCK:
                sftp_api._SESSIONS[key] = {
                    'session': session, 'idle': 1e18, 'timer': None, 'lock': threading.Lock(),
                }
        self.addCleanup(sftp_api.close_sessions)
        return ssh_b, sessions

    def _seed_passive_host_proof(self, connection=None):
        target = remote_trace._target(self.workspace, connection or self._conn_dict())
        with remote_trace._LOCK:
            remote_trace._registry(self.workspace)['proofs'][target['profile_id']] = {
                'link_core': copy.deepcopy(target['link_core']),
                'trust': copy.deepcopy(target['trust']),
                'identity': copy.deepcopy(target['identity']),
                'proof': {'status': 'proved', 'pid': 104, 'start_time': '333'},
                'ebpf': copy.deepcopy(self.ebpf),
                'checked_at': '2026-12-24T17:00:00Z',
            }
        return target

    def cleanup_traces(self):
        remote_trace.shutdown(self.workspace)
        registry = getattr(self.workspace, 'remote_traces', {})
        for job in registry.get('jobs', {}).values():
            worker = job.get('worker')
            if worker:
                worker.join(5)
                self.assertFalse(worker.is_alive())
        with remote_trace._LOCK:
            remote_trace._BUSY.clear()

    @contextlib.contextmanager
    def session(self, store, key):
        yield self.remote

    @contextlib.contextmanager
    def pinned_session(self, **kwargs):
        self.assertTrue(kwargs['pin_known_hosts'])
        self.assertEqual(kwargs['host_key_alias'], kwargs['spec']['ssh_host'])
        kwargs['before_login']()
        yield self.remote

    def read_small(self, path, limit=65536):
        return self.sftp_files[path]

    def read_pseudo(self, path, limit=65536):
        self.sftp_reads.append((path, limit))
        # 22nd field, including a comm that cannot be split on whitespace.
        return ('%d (mysql worker ) x) S ' % self.proc_pid + ' '.join(['0'] * 18 + [str(self.proc_start)])).encode()

    def transport(self, argv, ssh, secret, timeout, **kwargs):
        galera_host._command(argv, trace=kwargs.get('trace', False), read_only=kwargs.get('read_only', False))
        if not kwargs.get('trace'):
            return self._fake_host_run(argv, ssh, secret, timeout, **kwargs)
        if self.spawn_change:
            self.spawn_change()
        kwargs['before_login']()
        self.trace_commands.append((copy.deepcopy(argv), kwargs))
        kwargs['on_spawn']()
        self.spawned.set()
        if self.trace_handler:
            return self.trace_handler(kwargs)
        return {'exit_code': 0, 'outcome': 'ok', 'output': '{}', 'truncated': False, 'reason': None}

    def planned(self, **extra):
        payload = dict(connection=self._conn_dict(), catalog_id='cpu_profile', options={'seconds': 5})
        payload.update(extra)
        return remote_trace.plan(payload, self.workspace)

    def start(self, planned=None):
        return remote_trace.run({'token': (planned or self.planned())['token']}, self.workspace)

    def finish(self, started):
        job = self.workspace.remote_traces['jobs'][started['recording_id']]
        job['worker'].join(5)
        self.assertFalse(job['worker'].is_alive(), 'the recording worker must finish')
        return remote_trace.get({'recording_id': started['recording_id']}, self.workspace)


class CheckedSessionTests(TraceHarness):
    """Real lease/opener/guard path, stopping before any SSH authentication."""

    def setUp(self):
        super().setUp()
        # Agent authentication lets the real pre-spawn path run on Windows too.
        ssh_connections.save(self.store, {'connection': {
            'id': self.ssh['id'], 'name': self.ssh['name'], 'host': self.ssh['host'],
            'port': self.ssh['port'], 'user': self.ssh['user'], 'auth': 'agent'}})
        self.ssh = ssh_connections.get(self.store, self.ssh['id'])
        patch = mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for)
        patch.start()
        self.addCleanup(patch.stop)
        sftp_api.close_sessions()
        self.addCleanup(sftp_api.close_sessions)

    def call(self, operation, **extra_connection):
        connection = dict(self._conn_dict(), **extra_connection)
        if operation == 'host':
            return remote_trace.host(dict(connection=connection, interval=5, open=True), self.workspace)
        if operation == 'plan':
            return remote_trace.plan(dict(connection=connection, catalog_id='cpu_profile',
                                          options={'seconds': 5}), self.workspace)
        return remote_trace.readiness(dict(connection=connection, open=True), self.workspace)

    def assert_refused_at_spawn(self, operation, change, code):
        def options(record, **kwargs):
            self.assertEqual(record['host'], self.ssh['host'])
            self.assertTrue(kwargs['pin_known_hosts'])
            self.assertEqual(kwargs['host_key_alias'], 'db1.example')
            # The lease has fetched the record and checked consent already.
            # Mutate at the final transport setup step, before its login guard.
            change()
            return []

        with mock.patch.object(sftp, 'SftpSession', _REAL_SFTP_SESSION), \
                mock.patch.object(sftp, 'ssh_options', side_effect=options) as prepared, \
                mock.patch.object(sftp, '_ssh_environment', return_value=({}, None)), \
                mock.patch.object(sftp.subprocess, 'Popen') as authenticate:
            if operation == 'readiness':
                result = self.call(operation)
                self.assertEqual(result['state'], code, result)
            else:
                with self.assertRaises(remote_actions.RemoteActionRefusal) as caught:
                    self.call(operation)
                self.assertEqual(caught.exception.code, code)
            prepared.assert_called_once()
            authenticate.assert_not_called()
        self.assertFalse(sftp._SESSIONS, 'a refused opener must leave no cached session')

    def test_every_explicit_opener_refuses_relink_before_authentication(self):
        replacement = ssh_connections.save(self.store, {'connection': {
            'name': 'DB2 SSH', 'host': 'db2.example', 'user': 'other', 'auth': 'password'},
            'secret': 'other-host-secret'})['connection']

        def relink():
            self.store.remote_access_save('p1', {'ssh_connection_id': replacement['id'],
                                               'unit': 'mysql.service'},
                                          self.store.remote_access_get('p1')['revision'])

        for operation in ('host', 'plan', 'readiness'):
            with self.subTest(operation=operation):
                self.store.remote_access_save('p1', {'ssh_connection_id': self.ssh['id'],
                                                   'unit': 'mysql.service'},
                                              self.store.remote_access_get('p1')['revision'])
                self.assert_refused_at_spawn(operation, relink, 'link_changed')

    def test_every_explicit_opener_refuses_host_key_change_before_authentication(self):
        def change_key():
            self.kh_path.write_text(_fake_ssh_pubkey_line('db1.example', b'replacement')[0])

        for operation in ('host', 'plan', 'readiness'):
            with self.subTest(operation=operation):
                self.kh_path.write_text(self.kh_line)
                self.assert_refused_at_spawn(operation, change_key, 'host_key_changed')

    def test_every_explicit_opener_refuses_record_revision_change_before_authentication(self):
        def change_record():
            record = {key: self.ssh[key] for key in (
                'name', 'host', 'port', 'user', 'auth', 'key_path', 'remote_dir', 'local_dir')}
            record['name'] += ' edited'
            self.store._write(ssh_connections.KIND, record, self.ssh['id'])

        for operation in ('host', 'plan', 'readiness'):
            with self.subTest(operation=operation):
                self.ssh = ssh_connections.get(self.store, self.ssh['id'])
                self.assert_refused_at_spawn(operation, change_record, 'ssh_changed')

    def test_trust_failure_message_is_preserved_and_redacted_by_every_explicit_opener(self):
        for operation in ('host', 'plan', 'readiness'):
            with self.subTest(operation=operation), \
                    mock.patch.object(sftp, 'SftpSession', side_effect=ValueError(
                        'SSH trust check failed: session-password')):
                with self.assertRaises(ValueError) as caught:
                    self.call(operation, password='session-password')
                self.assertIn('SSH trust check failed:', str(caught.exception))
                self.assertNotIn('session-password', str(caught.exception))
                self.assertIn('[redacted]', str(caught.exception))
                self.assertFalse(sftp._SESSIONS)

    def _live_remote(self):
        self.remote.alive = lambda: True
        self.remote.close = mock.Mock()
        self.remote._password = None
        return self.remote

    def test_guarded_open_and_files_keep_separate_cached_sessions(self):
        pinned = self._live_remote()
        files = types.SimpleNamespace(alive=lambda: True, close=mock.Mock(), _password=None)
        with mock.patch.object(sftp, 'SftpSession', side_effect=[pinned, files]) as constructor:
            self.assertEqual(self.call('readiness')['state'], 'ready')
            options = constructor.call_args[1]
            self.assertTrue(options['pin_known_hosts'])
            self.assertEqual(options['host_key_alias'], 'db1.example')
            self.assertEqual(options['known_hosts'], str(self.kh_path))
            with sftp_api._lease(self.store, self.ssh['id'], True) as remote:
                self.assertIs(remote, files)
            self.assertFalse(constructor.call_args[1]['pin_known_hosts'])
            with real_host_metrics.session_for(self.store, 'p1') as remote:
                self.assertIs(remote, pinned)
            self.assertEqual(constructor.call_count, 2)
            pinned.close.assert_not_called()
            files.close.assert_not_called()

    def test_every_explicit_opener_ignores_existing_unpinned_files_session(self):
        from myflames import health
        for operation in ('host', 'plan', 'readiness'):
            sftp_api.close_sessions()
            pinned = self._live_remote()
            files = types.SimpleNamespace(alive=lambda: True, close=mock.Mock(), _password=None)
            with self.subTest(operation=operation), \
                    mock.patch.object(sftp, 'SftpSession', side_effect=[files, pinned]) as constructor, \
                    mock.patch.object(remote_trace.read_cancel, 'wait'), \
                    mock.patch.object(remote_trace, '_paths', return_value={}), \
                    mock.patch.object(remote_trace, '_sql_variables', return_value={}), \
                    mock.patch.object(health, 'take_sample', side_effect=[
                        {'t': 10, 'status': {}}, {'t': 15, 'status': {}}]):
                with sftp_api._lease(self.store, self.ssh['id'], True) as remote:
                    self.assertIs(remote, files)
                self.assertFalse(constructor.call_args[1]['pin_known_hosts'])
                with real_host_metrics.session_for(self.store, 'p1') as remote:
                    self.assertIsNone(remote)
                result = self.call(operation)
                if operation == 'readiness':
                    self.assertEqual(result['state'], 'ready')
                elif operation == 'plan':
                    self.assertIn('token', result)
                else:
                    self.assertIn('host', result)
                self.assertTrue(constructor.call_args[1]['pin_known_hosts'])
                self.assertEqual(constructor.call_args[1]['host_key_alias'], 'db1.example')
                with sftp_api._lease(self.store, self.ssh['id'], True) as remote:
                    self.assertIs(remote, files)
                self.assertEqual(constructor.call_count, 2)
                files.close.assert_not_called()
                pinned.close.assert_not_called()

    def test_passive_readiness_checks_proof_before_sql_or_session(self):
        files = types.SimpleNamespace(alive=lambda: True, close=mock.Mock(), _password=None)
        with mock.patch.object(sftp, 'SftpSession', return_value=files) as constructor:
            with sftp_api._lease(self.store, self.ssh['id'], True):
                pass
            with mock.patch.object(remote_trace, '_sql', side_effect=AssertionError('SQL or tunnel opened')) as sql, \
                    mock.patch.object(remote_service, '_secret', side_effect=AssertionError('secret read')):
                for extra in ({}, {'open': False}):
                    result = remote_trace.readiness(dict(connection=self._conn_dict(), **extra), self.workspace)
                    self.assertEqual(result['state'], 'no_session')
                sql.assert_not_called()
            with sftp_api._lease(self.store, self.ssh['id'], True) as remote:
                self.assertIs(remote, files)
            constructor.assert_called_once()
            files.close.assert_not_called()
        self.assertFalse(self.sql_opens)

    def test_passive_readiness_refusal_keeps_both_live_sessions(self):
        pinned = self._live_remote()
        files = types.SimpleNamespace(alive=lambda: True, close=mock.Mock(), _password=None)
        with mock.patch.object(sftp, 'SftpSession', side_effect=[files, pinned]) as constructor:
            with sftp_api._lease(self.store, self.ssh['id'], True):
                pass
            self.assertEqual(self.call('readiness')['state'], 'ready')
            self.proc_start += 1  # The process no longer matches the cached proof.
            result = remote_trace.readiness({'connection': self._conn_dict()}, self.workspace)
            self.assertEqual(result['state'], 'no_session')
            with real_host_metrics.session_for(self.store, 'p1') as remote:
                self.assertIs(remote, pinned)
            with sftp_api._lease(self.store, self.ssh['id'], True) as remote:
                self.assertIs(remote, files)
            self.assertEqual(constructor.call_count, 2)
            files.close.assert_not_called()
            pinned.close.assert_not_called()

    def test_saved_secret_disappearing_during_open_keeps_its_message(self):
        ssh_connections.save(self.store, {'connection': {
            'id': self.ssh['id'], 'name': self.ssh['name'], 'host': self.ssh['host'],
            'port': self.ssh['port'], 'user': self.ssh['user'], 'auth': 'password'},
            'secret': 'ssh-secret-value-99'})
        self.ssh = ssh_connections.get(self.store, self.ssh['id'])
        get_secret = ssh_connections.secret_store.get_secret
        for operation in ('host', 'plan', 'readiness'):
            reads = []

            def disappearing(ref, backend=None):
                if ref == self.ssh['secret_ref']:
                    reads.append(ref)
                    if len(reads) > 1:
                        return None
                return get_secret(ref, backend)

            with self.subTest(operation=operation), \
                    mock.patch.object(ssh_connections.secret_store, 'get_secret', side_effect=disappearing), \
                    mock.patch.object(sftp, 'SftpSession') as authenticate:
                with self.assertRaisesRegex(ValueError, 'saved SSH secret is missing'):
                    self.call(operation)
                self.assertEqual(len(reads), 2)
                authenticate.assert_not_called()
                self.assertFalse(sftp._SESSIONS)


class TraceTests(TraceHarness):
    def test_review_binds_exact_program_and_run_never_replans_and_replay_is_audited(self):
        plan = self.planned()
        stored = self.workspace.remote_traces['plans'][plan['token']]
        details = stored['details']
        self.assertEqual(details['pid'], 104)
        self.assertEqual(details['pid_start_time'], 333)
        self.assertEqual(details['host_key_fingerprint'], self.host_fp)
        self.assertEqual(details['link_revision'], self.link['revision'])
        self.assertEqual(details['program_sha256'], hashlib.sha256(plan['program'].encode()).hexdigest())
        self.catalog.program.side_effect = AssertionError('run must not regenerate the program')
        result = self.finish(self.start(plan))
        self.assertEqual(result['state'], 'done', result)
        args, kwargs = self.trace_commands[0]
        self.assertEqual(args, ['sudo', '-n', '--', '/usr/bin/bpftrace', '-f', 'json', '-'])
        self.assertEqual(kwargs['stdin_bytes'], plan['program'].encode())
        self.assertEqual(kwargs['cap'], 32 << 20)
        self.assertNotIn('output', result)
        with self.assertRaisesRegex(ValueError, 'already used'):
            self.start(plan)
        audits = self.store.audit_records()
        self.assertEqual(len(audits), 2)
        self.assertEqual({a['status'] for a in audits}, {'ok', 'refused'})
        self.assertEqual({a['operation'] for a in audits}, {'remote_trace'})

    def test_pid_and_start_time_drift_at_last_spawn_boundary(self):
        for change in ('pid', 'start'):
            with self.subTest(change=change):
                plan = self.planned()
                if change == 'pid':
                    def change_pid():
                        self.proc_pid = 105
                        self.default_sql['main_pid'] = [['105']]
                        self.show_text = _show_block(pid=105)
                    self.spawn_change = change_pid
                else:
                    self.spawn_change = lambda: setattr(self, 'proc_start', 999)
                result = self.finish(self.start(plan))
                self.assertEqual(result['state'], 'failed')
                self.assertIn('PID', result['message'])
                self.assertEqual(self.trace_commands, [])
                self.proc_pid, self.proc_start = 104, 333
                self.default_sql['main_pid'] = [['104']]
                self.show_text = _show_block(pid=104)
                self.spawn_change = None
        self.assertEqual({a['status'] for a in self.store.audit_records()}, {'refused'})

    def test_host_key_and_link_drift_at_last_boundary(self):
        plan = self.planned()
        self.spawn_change = lambda: self.kh_path.write_text(_fake_ssh_pubkey_line('db1.example', b'changed')[0])
        result = self.finish(self.start(plan))
        self.assertEqual(result['state'], 'failed')
        self.assertIn('host key changed', result['message'])
        self.assertFalse(self.trace_commands)
        self.kh_path.write_text(self.kh_line)
        plan = self.planned()
        self.spawn_change = lambda: self.store.remote_access_save('p1',
            {'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service'}, self.link['revision'])
        result = self.finish(self.start(plan))
        self.assertEqual(result['state'], 'failed')
        self.assertIn('link changed', result['message'])
        self.assertFalse(self.trace_commands)

    def test_unproved_link_refused_at_plan_and_again_at_spawn(self):
        self.show_text = _show_block(pid=200)
        with self.assertRaisesRegex(ValueError, 'must prove'):
            self.planned()
        self.show_text = _show_block(pid=104)
        plan = self.planned()
        self.spawn_change = lambda: setattr(self, 'show_text', _show_block(pid=200))
        result = self.finish(self.start(plan))
        self.assertEqual(result['state'], 'failed')
        self.assertFalse(self.trace_commands)

    def test_unknown_id_options_and_high_overhead_acknowledgement(self):
        with self.assertRaisesRegex(ValueError, 'catalog id'):
            self.planned(catalog_id='shell')
        self.assertFalse(self.sql_opens)
        for options in ({'seconds': 5, 'program': 'bad'}, {'seconds': True}, {'seconds': 4},
                        {'seconds': 121}, {'seconds': '5'}, {'seconds': 5.0}, []):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.planned(options=options)
        for options in ({'seconds': 5}, {'seconds': 5, 'acknowledge_overhead': 1},
                        {'seconds': 5, 'acknowledge_overhead': False}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.planned(catalog_id='syscalls', options=options)
        self.assertEqual(self.planned(catalog_id='syscalls', options={'seconds': 5, 'acknowledge_overhead': True})['overhead'], 'high')

    def test_root_and_sudo_gate_and_readiness_never_opens_session(self):
        self.metrics.cached_session.return_value = None
        result = remote_trace.readiness({'connection': self._conn_dict()}, self.workspace)
        self.assertEqual(result['state'], 'no_session')
        self.session_opener.assert_not_called()
        self.metrics.cached_session.return_value = self.remote
        self.ebpf['sudo']['status'] = 'denied'
        with self.assertRaises(ValueError):
            self.planned()
        self.ebpf['sudo']['status'] = 'allowed'
        self.assertEqual(remote_trace.readiness({'connection': self._conn_dict(), 'open': True}, self.workspace)['state'], 'ready')
        self.session_opener.assert_not_called()

    def test_readiness_optional_open_is_strict_and_defaults_to_no_sign_in(self):
        self.assertEqual(remote_trace.FIELDS['/api/remote/trace/readiness'], {'connection', 'open'})
        self.metrics.cached_session.return_value = None
        for extra in ({}, {'open': False}):
            with self.subTest(extra=extra):
                result = remote_trace.readiness(dict(connection=self._conn_dict(), **extra), self.workspace)
                self.assertEqual(result['state'], 'no_session')
                self.metrics.session_for.assert_not_called()
        self.metrics.session_for.reset_mock()
        for value in (None, 0, 1, 1.0, '', 'true', 'false', [], {}):
            with self.subTest(value=value), self.assertRaises(remote_actions.RemoteActionRefusal) as raised:
                remote_trace.readiness({'connection': self._conn_dict(), 'open': value}, self.workspace)
            self.assertEqual(raised.exception.code, 'invalid_request')
        for payload in ({'open': True}, {'connection': self._conn_dict(), 'open': True, 'extra': True}):
            with self.assertRaises(remote_actions.RemoteActionRefusal) as raised:
                remote_trace.readiness(payload, self.workspace)
            self.assertEqual(raised.exception.code, 'invalid_request')
        self.metrics.session_for.assert_not_called()
        self.session_opener.assert_not_called()
        self.assertFalse(self.sql_opens)

    def test_readiness_explicit_open_rechecks_before_opening_once(self):
        self.metrics.cached_session.return_value = None
        current = remote_trace._current
        checks = []

        def checked(workspace, target):
            current(workspace, target)
            checks.append(self.metrics.session_for.call_count)

        with mock.patch.object(remote_trace, '_current', side_effect=checked):
            result = remote_trace.readiness({'connection': self._conn_dict(), 'open': True}, self.workspace)
        self.assertEqual(result['state'], 'ready', result)
        self.assertEqual(checks[0], 0, 'consent, link and key must be checked before the session lease')
        self.metrics.session_for.assert_called_once_with(
            self.store, 'p1', open_new=True, expected_ssh=self.ssh,
            before_login=mock.ANY, host_key_alias='db1.example')
        self.assertTrue(callable(self.metrics.session_for.call_args[1]['before_login']))
        self.session_opener.assert_called_once_with(self.store, self.ssh['id'])
        self.assertFalse(self.trace_commands, 'checking readiness cannot start a recording')

    def _passive_readiness(self, expected_state, checked_at=None):
        """Use an alive cached transport; any secret read or SSH exec is a bug."""
        self.metrics.readiness.reset_mock()
        self.session_opener.reset_mock()
        self.metrics.session_for.reset_mock()
        with mock.patch.object(remote_service, '_secret', side_effect=AssertionError('SSH secret read')) as secret, \
                mock.patch.object(galera_host, 'run', side_effect=AssertionError('host command')) as run, \
                mock.patch.object(ssh_connections, 'open_session', side_effect=AssertionError('SSH login')) as login:
            for extra in ({}, {'open': False}):
                with self.subTest(extra=extra):
                    result = remote_trace.readiness(dict(connection=self._conn_dict(), **extra), self.workspace)
                    self.assertEqual(result['state'], expected_state, result)
                    if checked_at is not None:
                        self.assertEqual(result['checked_at'], checked_at)
                    if self.metrics.session_for.call_args is not None:
                        self.assertFalse(self.metrics.session_for.call_args[1].get('open_new', False))
            secret.assert_not_called()
            run.assert_not_called()
            login.assert_not_called()
        self.session_opener.assert_not_called()
        self.metrics.readiness.assert_not_called()
        self.assertFalse(self.trace_commands)

    def test_passive_readiness_with_files_only_session_never_reads_secret_or_runs_commands(self):
        self._passive_readiness('no_session')

    def test_passive_readiness_reuses_proof_without_secret_or_commands(self):
        ready = remote_trace.readiness({'connection': self._conn_dict(), 'open': True}, self.workspace)
        self.assertEqual(ready['state'], 'ready', ready)
        self._passive_readiness('ready', ready['checked_at'])

    def test_passive_readiness_refuses_stale_process_proof_without_secret_or_commands(self):
        ready = remote_trace.readiness({'connection': self._conn_dict(), 'open': True}, self.workspace)
        self.assertEqual(ready['state'], 'ready', ready)
        self.proc_start += 1
        self._passive_readiness('no_session')

    def test_passive_host_rejects_link_swap_before_using_another_open_ssh_session(self):
        ssh_b, sessions = self._seed_passive_host_sessions()
        self._seed_passive_host_proof()
        sampled, started = [], []

        @contextlib.contextmanager
        def swap_during_sql(*_args, **_kwargs):
            link = self.store.remote_access_get('p1')
            self.store.remote_access_save('p1', {'ssh_connection_id': ssh_b['id'],
                                                  'unit': 'mysql.service'}, link['revision'])
            yield mock.Mock()

        def start_time(remote, _pid):
            started.append(remote.label)
            return '333'

        def take_sample(remote, _pid, paths=None):
            sampled.append(remote.label)
            return {'t': 10}

        with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                mock.patch.object(remote_trace, '_sql', side_effect=swap_during_sql), \
                mock.patch.object(remote_trace, '_refresh_pid', return_value=104), \
                mock.patch.object(remote_trace, '_start_time', side_effect=start_time), \
                mock.patch.object(remote_trace, '_paths', return_value={}), \
                mock.patch.object(remote_trace, '_sql_variables', return_value={}), \
                mock.patch.object(remote_trace, '_thread_snapshot', return_value={'threads': [], 'note': None}), \
                mock.patch.object(self.metrics, 'take_sample', side_effect=take_sample), \
                mock.patch.object(ssh_connections, 'open_session', side_effect=AssertionError('opened')) as opener:
            with self.assertRaises(remote_actions.RemoteActionRefusal) as raised:
                remote_trace.host({'connection': self._conn_dict(), 'interval': 1, 'open': False}, self.workspace)

        self.assertEqual(raised.exception.code, 'link_changed')
        self.assertEqual(started, [])
        self.assertEqual(sampled, [])
        self.assertIs(sessions[self.ssh['id']].alive(), True)
        self.assertIs(sessions[ssh_b['id']].alive(), True)
        opener.assert_not_called()

    def test_passive_host_without_link_swap_reads_the_bound_open_session_only(self):
        ssh_b, sessions = self._seed_passive_host_sessions()
        self._seed_passive_host_proof()
        sampled, started = [], []

        @contextlib.contextmanager
        def sql(*_args, **_kwargs):
            yield mock.Mock()

        def start_time(remote, _pid):
            started.append(remote.label)
            return '333'

        def take_sample(remote, _pid, paths=None):
            sampled.append(remote.label)
            return {'t': 10}

        with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                mock.patch.object(remote_trace, '_sql', side_effect=sql), \
                mock.patch.object(remote_trace, '_refresh_pid', return_value=104), \
                mock.patch.object(remote_trace, '_start_time', side_effect=start_time), \
                mock.patch.object(remote_trace, '_paths', return_value={}), \
                mock.patch.object(remote_trace, '_sql_variables', return_value={}), \
                mock.patch.object(remote_trace, '_thread_snapshot', return_value={'threads': [], 'note': None}), \
                mock.patch.object(self.metrics, 'take_sample', side_effect=take_sample), \
                mock.patch.object(ssh_connections, 'open_session', side_effect=AssertionError('opened')) as opener, \
                mock.patch('myflames.health.take_sample', side_effect=[{'t': 10, 'status': {}},
                                                                        {'t': 11, 'status': {}}]):
            result = remote_trace.host({'connection': self._conn_dict(), 'interval': 1, 'open': False}, self.workspace)

        self.assertEqual(result['host']['schema'], 'host-1.0')
        self.assertEqual(started, ['HOST-A', 'HOST-A'])
        self.assertEqual(sampled, ['HOST-A', 'HOST-A'])
        self.assertTrue(sessions[self.ssh['id']].alive())
        self.assertTrue(sessions[ssh_b['id']].alive())
        opener.assert_not_called()

    def _reset_passive_target(self, ssh_b):
        self.profile = self.store.save('profile', {
            'name': 'db1-prod', 'host': 'db1.example', 'port': 3306, 'user': 'ops',
            'type': 'production', 'read_only': False,
        }, 'p1', password='db-secret-value-42', remember=True)
        current_link = self.store.remote_access_get('p1')
        rev = current_link['revision'] if current_link else None
        self.link = self.store.remote_access_save('p1', {
            'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service',
        }, rev)
        sessions = {}
        with sftp_api._CACHE_LOCK:
            sftp_api._SESSIONS.clear()
            for record, label in ((self.ssh, 'HOST-A'), (ssh_b, 'HOST-B')):
                checked = ssh_connections.get(self.store, record['id'])
                alias = remote_service._host_key_alias(checked)
                key = sftp_api.SessionCacheKey(sftp_api._cache_key(checked), True, alias)
                session = _PassiveHostSession(label)
                sessions[checked['id']] = session
                sftp_api._SESSIONS[key] = {
                    'session': session, 'idle': 1e18, 'timer': None, 'lock': threading.Lock(),
                }
        self._seed_passive_host_proof()
        return sessions

    def test_passive_readiness_refuses_link_and_consent_drift_during_refresh_pid(self):
        ssh_b, _sessions = self._seed_passive_host_sessions()
        self._seed_passive_host_proof()

        @contextlib.contextmanager
        def sql(*_args, **_kwargs):
            yield mock.Mock()

        def apply_drift(mode):
            if mode == 'relink':
                link = self.store.remote_access_get('p1')
                self.store.remote_access_save('p1', {'ssh_connection_id': ssh_b['id'],
                                                      'unit': 'mysql.service'}, link['revision'])
                return 'link_changed'
            if mode == 'withdraw_link':
                link = self.store.remote_access_get('p1')
                self.store.remote_access_delete('p1', link['revision'])
                return 'link_changed'
            self.store.save('profile', dict(self.profile, read_only=True), 'p1')
            return 'policy_changed'

        for mode, expected_code in (('relink', 'link_changed'),
                                    ('withdraw_link', 'link_changed'),
                                    ('withdraw_consent', 'policy_changed')):
            for caller in ('readiness', 'host'):
                with self.subTest(mode=mode, caller=caller):
                    sessions = self._reset_passive_target(ssh_b)
                    started, sampled = [], []

                    def refresh_pid(_conn, _proof, m=mode):
                        apply_drift(m)
                        return 104

                    def start_time(remote, _pid):
                        started.append(remote.label)
                        return '333'

                    def take_sample(remote, _pid, paths=None):
                        sampled.append(remote.label)
                        return {'t': 10}

                    with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                            mock.patch.object(remote_trace, '_sql', side_effect=sql), \
                            mock.patch.object(remote_trace, '_refresh_pid', side_effect=refresh_pid), \
                            mock.patch.object(remote_trace, '_start_time', side_effect=start_time), \
                            mock.patch.object(remote_trace, '_paths', return_value={}), \
                            mock.patch.object(remote_trace, '_sql_variables', return_value={}), \
                            mock.patch.object(remote_trace, '_thread_snapshot',
                                              return_value={'threads': [], 'note': None}), \
                            mock.patch.object(self.metrics, 'take_sample', side_effect=take_sample), \
                            mock.patch.object(ssh_connections, 'open_session',
                                              side_effect=AssertionError('opened')) as opener, \
                            mock.patch('myflames.health.take_sample',
                                       side_effect=[{'t': 10, 'status': {}}, {'t': 11, 'status': {}}]):
                        if caller == 'readiness':
                            result = remote_trace.readiness({'connection': self._conn_dict(), 'open': False},
                                                            self.workspace)
                            self.assertEqual(result['state'], expected_code, result)
                            self.assertTrue(sessions[self.ssh['id']].alive())
                        else:
                            with self.assertRaises(remote_actions.RemoteActionRefusal) as raised:
                                remote_trace.host({'connection': self._conn_dict(), 'interval': 1, 'open': False},
                                                  self.workspace)
                            self.assertEqual(raised.exception.code, expected_code)
                    self.assertEqual(started, [], '_start_time must not run after drift during _refresh_pid')
                    self.assertEqual(sampled, [])
                    self.assertTrue(sessions[ssh_b['id']].alive())
                    opener.assert_not_called()

    def test_passive_readiness_refuses_drift_during_start_time_and_keeps_unchanged_ready(self):
        ssh_b, _sessions = self._seed_passive_host_sessions()
        sessions = self._reset_passive_target(ssh_b)

        @contextlib.contextmanager
        def sql(*_args, **_kwargs):
            yield mock.Mock()

        started = []

        def start_time_swapping(remote, _pid):
            started.append(remote.label)
            link = self.store.remote_access_get('p1')
            self.store.remote_access_save('p1', {'ssh_connection_id': ssh_b['id'],
                                                  'unit': 'mysql.service'}, link['revision'])
            return '333'

        with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                mock.patch.object(remote_trace, '_sql', side_effect=sql), \
                mock.patch.object(remote_trace, '_refresh_pid', return_value=104), \
                mock.patch.object(remote_trace, '_start_time', side_effect=start_time_swapping), \
                mock.patch.object(ssh_connections, 'open_session', side_effect=AssertionError('opened')) as opener:
            drifted = remote_trace.readiness({'connection': self._conn_dict(), 'open': False}, self.workspace)
        self.assertEqual(drifted['state'], 'link_changed', drifted)
        self.assertEqual(started, ['HOST-A'])
        self.assertTrue(sessions[self.ssh['id']].alive())
        opener.assert_not_called()

        sessions = self._reset_passive_target(ssh_b)
        started.clear()
        with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                mock.patch.object(remote_trace, '_sql', side_effect=sql), \
                mock.patch.object(remote_trace, '_refresh_pid', return_value=104), \
                mock.patch.object(remote_trace, '_start_time',
                                  side_effect=lambda remote, _pid: (started.append(remote.label), '333')[1]), \
                mock.patch.object(ssh_connections, 'open_session', side_effect=AssertionError('opened')) as opener:
            ready = remote_trace.readiness({'connection': self._conn_dict(), 'open': False}, self.workspace)
        self.assertEqual(ready['state'], 'ready', ready)
        self.assertEqual(ready['ssh']['connection_id'], self.ssh['id'])
        self.assertEqual(started, ['HOST-A'])
        self.assertTrue(sessions[self.ssh['id']].alive())
        opener.assert_not_called()

    def test_readiness_explicit_open_refuses_link_and_key_changes_before_session(self):
        target = remote_trace._target(self.workspace, self._conn_dict())
        self.kh_path.write_text(_fake_ssh_pubkey_line('db1.example', b'changed')[0])
        with mock.patch.object(remote_trace, '_target', return_value=target):
            result = remote_trace.readiness({'connection': self._conn_dict(), 'open': True}, self.workspace)
        self.assertEqual(result['state'], 'host_key_changed')
        self.kh_path.write_text(self.kh_line)
        self.store.remote_access_save('p1',
            {'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service'}, self.link['revision'])
        with mock.patch.object(remote_trace, '_target', return_value=target):
            result = remote_trace.readiness({'connection': self._conn_dict(), 'open': True}, self.workspace)
        self.assertEqual(result['state'], 'link_changed')
        self.metrics.session_for.assert_not_called()
        self.session_opener.assert_not_called()

    def test_readiness_explicit_open_without_session_refuses_no_link(self):
        @contextlib.contextmanager
        def missing(*args, **kwargs):
            yield None
        self.metrics.session_for.side_effect = missing
        result = remote_trace.readiness({'connection': self._conn_dict(), 'open': True}, self.workspace)
        self.assertEqual(result['state'], 'no_link')
        self.assertFalse(self.sql_opens)

    def test_readiness_sign_in_failure_redacts_known_secrets(self):
        self.metrics.cached_session.return_value = None
        self.session_opener.side_effect = ValueError('SSH failed: ssh-secret-value-99 session-password')
        connection = dict(self._conn_dict(), password='session-password')
        with self.assertRaises(ValueError) as raised:
            remote_trace.readiness({'connection': connection, 'open': True}, self.workspace)
        self.assertNotIn('ssh-secret-value-99', str(raised.exception))
        self.assertNotIn('session-password', str(raised.exception))
        self.assertIn('[redacted]', str(raised.exception))

    def test_bpftrace_error_text_explains_a_failed_recording(self):
        self.catalog.parse = mock.Mock(return_value={
            'error': 'bpftrace stopped: ERROR: tracepoint not found ssh-secret-value-99', 'retryable': False})
        self.trace_handler = lambda kw: {'exit_code': 1, 'outcome': 'error', 'truncated': False,
                                         'output': 'ERROR: tracepoint not found',
                                         'reason': 'The host command exited with status 1.'}
        ended = self.finish(self.start())
        self.assertEqual(ended['state'], 'failed')
        self.assertIn('tracepoint not found', ended['message'])
        self.assertNotIn('ssh-secret-value-99', ended['message'])
        self.assertIsNone(ended['result'])
        # Without output the transport's reason stays.
        with remote_trace._LOCK:
            remote_trace._BUSY.clear()
        self.trace_handler = lambda kw: {'exit_code': 1, 'outcome': 'error', 'truncated': False, 'output': '',
                                         'reason': 'The host command exited with status 1.'}
        ended = self.finish(self.start())
        self.assertEqual(ended['message'], 'The host command exited with status 1.')

    def test_output_cap_never_parses_or_saves_truncated_output(self):
        for result in ({'outcome': 'unknown', 'truncated': True, 'output': 'x'},
                       {'outcome': 'ok', 'truncated': False, 'output': 'x' * ((32 << 20) + 1)}):
            with self.subTest(truncated=result['truncated']):
                self.trace_handler = lambda kw: result
                ended = self.finish(self.start())
                self.assertEqual(ended['state'], 'failed')
                self.assertIn('32 MiB', ended['message'])
                self.assertIn('fewer seconds', ended['message'])
                self.catalog.parse.assert_not_called()
                with self.assertRaises(ValueError):
                    remote_trace.save({'recording_id': ended['recording_id']}, self.workspace)
                with remote_trace._LOCK:
                    remote_trace._BUSY.clear()
                # Advance the durable spawned lease too before the next case.
                row = self.store.audit_records(record_id=ended['audit_id'])[0]
                conn = self.store._transaction()
                try:
                    target = row['target']
                    target['spawned_at'] = '2000-01-01T00:00:00+00:00'
                    conn.execute('UPDATE audit SET attempted_at = ?, target = ? WHERE id = ?',
                                 (target['spawned_at'], json.dumps(target), ended['audit_id']))
                    conn.execute('COMMIT')
                finally:
                    conn.close()

    def test_cancel_truth_and_host_stays_busy_after_local_exit(self):
        first, second = self.planned(), self.planned()
        def block(kwargs):
            kwargs['cancel'].wait(5)
            return {'outcome': 'unknown', 'reason': 'cancelled', 'output': '', 'truncated': False}
        self.trace_handler = block
        started = self.start(first)
        self.assertTrue(self.spawned.wait(2))
        with self.assertRaisesRegex(ValueError, 'already active'):
            self.start(second)
        result = remote_trace.cancel({'recording_id': started['recording_id']}, self.workspace)
        self.assertEqual(result['state'], 'cancelled')
        self.assertEqual(result['message'], remote_trace.CANCEL_MESSAGE)
        with self.assertRaisesRegex(ValueError, 'already active'):
            self.start(second)
        host = ('db1.example', 22)
        self.assertIn(host, remote_trace._BUSY)
        with mock.patch.object(remote_trace.time, 'monotonic', return_value=remote_trace._BUSY[host]['until'] + 1):
            self.assertIsNone(remote_trace._busy_until(host))
        # Clearing process memory cannot bypass the durable cancellation lease.
        with self.assertRaisesRegex(ValueError, 'recording still holds'):
            self.start(second)
        target = self.store.audit_records(record_id=result['audit_id'])[0]['target']
        conn = self.store._transaction()
        try:
            target['spawned_at'] = '2000-01-01T00:00:00+00:00'
            conn.execute('UPDATE audit SET attempted_at = ?, target = ? WHERE id = ?',
                         (target['spawned_at'], json.dumps(target), result['audit_id']))
            conn.execute('COMMIT')
        finally:
            conn.close()
        self.trace_handler = None
        self.assertEqual(self.finish(self.start())['state'], 'done')

    def test_save_parsed_only_private_file_and_delete(self):
        result = self.finish(self.start())
        payload = {'recording_id': result['recording_id']}
        saved = remote_trace.save(payload, self.workspace)
        self.assertTrue(saved['saved'])
        path = self.store.path.parent / 'recordings' / (result['recording_id'] + '.json')
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        value = json.loads(path.read_text())
        self.assertEqual(set(value), {'recording_id', 'catalog_id', 'created_at', 'result', 'profile_id',
                                           'connection_identity', 'host_key_fingerprint'})
        self.assertEqual(value['result'], self.catalog.parse.return_value)
        self.assertNotIn('secret', path.read_text())
        self.assertEqual(len(remote_trace.list_recordings({'connection': self._conn_dict()}, self.workspace)['recordings']), 1)
        self.assertTrue(remote_trace.delete(payload, self.workspace)['deleted'])
        self.assertFalse(path.exists())
        with self.assertRaises(ValueError):
            remote_trace.get(payload, self.workspace)

    def test_save_refuses_existing_path_and_symlink(self):
        result = self.finish(self.start())
        path = remote_trace._save_path(self.workspace, result['recording_id'])
        victim = self.store.path.parent / 'kept.txt'
        victim.write_text('kept')
        path.symlink_to(victim)
        with self.assertRaises(FileExistsError):
            remote_trace.save({'recording_id': result['recording_id']}, self.workspace)
        self.assertEqual(victim.read_text(), 'kept')

    def test_failed_audit_prevents_worker_and_spawn(self):
        plan = self.planned()
        with mock.patch.object(type(self.store), 'audit_insert', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.start(plan)
        self.assertFalse(self.trace_commands)
        self.assertFalse(remote_trace._BUSY)

    def test_expired_review_and_connection_policy_drift(self):
        plan = self.planned()
        tokens = self.workspace.remote_traces['tokens']
        with mock.patch.object(tokens, 'clock', return_value=tokens.clock() + tokens.ttl + 1):
            with self.assertRaisesRegex(ValueError, 'expired'):
                self.start(plan)
        plan = self.planned()
        profile = dict(self.profile, read_only=True)
        self.store.save('profile', profile, 'p1')
        with self.assertRaisesRegex(ValueError, 'policy changed'):
            self.start(plan)
        self.assertFalse(self.trace_commands)

    def test_proc_stat_rejects_wrong_pid_or_missing_start_time(self):
        self.assertEqual(remote_trace._start_time(self.remote, 104), 333)
        for raw in (b'105 (mysql) S ' + b'0 ' * 20, b'104 (mysql) S', b'104 (mysql) S ' + b'x ' * 20):
            with self.subTest(raw=raw), mock.patch.object(self.remote, 'read_pseudo', return_value=raw):
                with self.assertRaises(ValueError):
                    remote_trace._start_time(self.remote, 104)

    def test_two_recordings_total_across_distinct_ssh_hosts(self):
        profiles = [self.profile]
        key_lines = self.kh_line
        for n in (2, 3):
            hostname = 'db%d.example' % n
            profile = self.store.save('profile', {'name': 'db%d' % n, 'host': hostname, 'port': 3306,
                                                  'user': 'ops', 'type': 'production'}, 'p%d' % n)
            ssh = ssh_connections.save(self.store, {'connection': {'name': hostname, 'host': hostname,
                                                                    'user': 'ops', 'auth': 'agent'}})['connection']
            self.store.remote_access_save(profile['id'], {'ssh_connection_id': ssh['id'], 'unit': 'mysql.service'})
            key_lines += _fake_ssh_pubkey_line(hostname, hostname.encode())[0]
            profiles.append(profile)
        self.kh_path.write_text(key_lines)
        plans = [self.planned(connection=self._conn_dict(p)) for p in profiles]
        def block(kwargs):
            kwargs['cancel'].wait(5)
            return {'outcome': 'unknown', 'output': '', 'truncated': False}
        self.trace_handler = block
        first = self.start(plans[0])
        self.assertTrue(self.spawned.wait(2))
        self.spawned.clear()
        second = self.start(plans[1])
        self.assertTrue(self.spawned.wait(2))
        with self.assertRaisesRegex(ValueError, 'two recordings'):
            self.start(plans[2])
        self.assertEqual(len(self.trace_commands), 2)
        for started in (first, second):
            remote_trace.cancel({'recording_id': started['recording_id']}, self.workspace)
            self.assertEqual(self.finish(started)['state'], 'cancelled')

    def test_same_ssh_host_blocks_another_profile(self):
        profile = self.store.save('profile', dict(self.profile, name='another database', port=3307), 'p2')
        self.store.remote_access_save('p2', {'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service'})
        first, second = self.planned(), self.planned(connection=self._conn_dict(profile))
        self.trace_handler = lambda kw: (kw['cancel'].wait(5) and None) or {'outcome': 'unknown', 'output': ''}
        started = self.start(first)
        self.assertTrue(self.spawned.wait(2))
        with self.assertRaisesRegex(ValueError, 'already active'):
            self.start(second)
        remote_trace.cancel({'recording_id': started['recording_id']}, self.workspace)
        self.finish(started)

    def test_resolving_is_visible_before_result_and_timer_is_joined(self):
        timer_calls, release = [], threading.Event()
        class Timer:
            def __init__(self, seconds, callback):
                self.callback = callback
                timer_calls.append(self)
            def start(self):
                pass
            def cancel(self):
                pass
            def join(self):
                pass
        def block(kwargs):
            release.wait(3)
            return {'outcome': 'ok', 'output': '{}', 'truncated': False}
        self.trace_handler = block
        with mock.patch.object(remote_trace.threading, 'Timer', Timer):
            started = self.start()
            self.assertTrue(self.spawned.wait(2))
            payload = {'recording_id': started['recording_id']}
            self.assertEqual(remote_trace.get(payload, self.workspace)['state'], 'running')
            timer_calls[0].callback()
            self.assertEqual(remote_trace.get(payload, self.workspace)['state'], 'resolving')
            release.set()
            self.assertEqual(self.finish(started)['state'], 'done')

    def test_parser_error_retryable_and_typed_values_survive_short_secret_redaction(self):
        self.catalog.parse.return_value = {'error': 'stack lookup failed', 'retryable': True}
        result = self.finish(self.start())
        self.assertEqual(result['state'], 'failed')
        self.assertTrue(result['result']['retryable'])
        self.assertEqual(self.store.audit_records()[0]['status'], 'error')
        parsed = remote_trace._safe_result({'kind': 'stacks', 'count': 42, 'frames': ['frame42\x1b']}, '42')
        self.assertEqual(parsed['count'], 42)
        self.assertNotIn('42', parsed['frames'][0])
        self.assertNotIn('\x1b', parsed['frames'][0])

    def test_top_context_deltas_ignore_missing_baselines_and_counter_resets(self):
        from myflames import waits
        identity = {'verified': True, 'server_key': 'mysql:uuid'}
        first = {'top': {'reading_server': identity, 'coverage': {'uptime_s': 100}, 'statements': [
            {'schema': 'app', 'digest': 'a', 'count': 10, 'total_ms': 20}]}, 'waits': {}, 'server': object()}
        second = {'top': {'reading_server': identity, 'coverage': {'uptime_s': 110}, 'statements': [
            {'schema': 'app', 'digest': 'a', 'count': 13, 'total_ms': 26},
            {'schema': 'app', 'digest': 'b', 'count': 900, 'total_ms': 1000}]}, 'waits': {}, 'server': object()}
        with mock.patch.object(waits, 'compute_waits', return_value={'window': {'events': []}}):
            result = remote_trace._context_compare(first, second, 10)
            self.assertEqual(result['top']['statements'], [{'schema': 'app', 'digest': 'a', 'count': 3, 'total_ms': 6}])
            second['top']['statements'][0]['count'] = 1
            result = remote_trace._context_compare(first, second, 10)
            self.assertEqual(result['top']['state'], 'reset')
            self.assertEqual(result['top']['statements'], [])
            second['top']['coverage']['uptime_s'] = 1
            self.assertEqual(remote_trace._context_compare(first, second, 10)['top']['state'], 'unknown')

    def test_saved_recording_survives_workspace_restart_without_opening_ssh(self):
        result = self.finish(self.start())
        payload = {'recording_id': result['recording_id']}
        remote_trace.save(payload, self.workspace)
        del self.workspace.remote_traces
        self.session_opener.reset_mock()
        self.pinned_opener.reset_mock()
        restored = remote_trace.get(payload, self.workspace)
        self.assertEqual(restored['result'], result['result'])
        self.assertTrue(restored['saved'])
        listed = remote_trace.list_recordings({'connection': self._conn_dict()}, self.workspace)
        self.assertEqual([r['recording_id'] for r in listed['recordings']], [result['recording_id']])
        self.assertNotIn('result', listed['recordings'][0])
        self.assertEqual(remote_trace.save(payload, self.workspace), restored)
        self.assertTrue(remote_trace.delete(payload, self.workspace)['deleted'])
        self.session_opener.assert_not_called()
        self.pinned_opener.assert_not_called()

    def test_saved_recording_read_refuses_symlink_and_path_traversal(self):
        path = remote_trace._save_path(self.workspace, 'a' * 32)
        path.symlink_to(self.kh_path)
        with self.assertRaises((OSError, ValueError)):
            remote_trace.get({'recording_id': 'a' * 32}, self.workspace)
        for key in ('../key', '/tmp/data', 'x' * 33, None, []):
            with self.subTest(key=key), self.assertRaises(ValueError):
                remote_trace.get({'recording_id': key}, self.workspace)

    def test_context_end_snapshot_precedes_symbol_resolution(self):
        from myflames import waits
        sample = {'top': {'reading_server': {'verified': True, 'server_key': 'x'},
                         'coverage': {'uptime_s': 100}, 'statements': []}, 'waits': {}, 'server': object()}
        timers = []
        class Timer:
            def __init__(self, seconds, callback):
                self.callback = callback
                timers.append(self)
            def start(self): pass
            def cancel(self): pass
            def join(self): pass
        self.context_reader.side_effect = [sample, sample]
        def finish_after_resolution(kwargs):
            self.assertEqual(self.context_reader.call_count, 1)
            timers[0].callback()
            self.assertEqual(self.context_reader.call_count, 2)
            return {'outcome': 'ok', 'output': '{}', 'truncated': False}
        self.trace_handler = finish_after_resolution
        with mock.patch.object(remote_trace.threading, 'Timer', Timer), \
                mock.patch.object(waits, 'compute_waits', return_value={'window': {}}):
            result = self.finish(self.start())
        self.assertEqual(result['state'], 'done')
        self.assertEqual(self.context_reader.call_count, 2)
        self.assertEqual(result['context']['top']['state'], 'partial')

    def test_explicit_record_review_may_open_session_but_readiness_does_not(self):
        self.metrics.cached_session.return_value = None
        self.assertEqual(remote_trace.readiness({'connection': self._conn_dict()}, self.workspace)['state'], 'no_session')
        self.session_opener.assert_not_called()
        plan = self.planned()
        self.assertIn('token', plan)
        self.session_opener.assert_called_once_with(self.store, self.ssh['id'])
        self.assertFalse(self.trace_commands)

    def test_every_review_detail_is_bound_and_program_tampering_refuses(self):
        plan = self.planned()
        pre = self.workspace.remote_traces['plans'][plan['token']]
        tokens = self.workspace.remote_traces['tokens']
        for field in pre['details']:
            modified = copy.deepcopy(pre['details'])
            modified[field] = 'changed'
            with self.subTest(field=field), self.assertRaises(ValueError):
                tokens.check(plan['token'], remote_trace.OPERATION, pre['target']['identity'], modified)
        with self.assertRaises(ValueError):
            tokens.check(plan['token'], remote_trace.OPERATION, 'changed identity', pre['details'])
        pre['program'] += 'changed'
        result = self.finish(self.start(plan))
        self.assertEqual(result['state'], 'failed')
        self.assertIn('reviewed program changed', result['message'])
        self.assertFalse(self.trace_commands)

    def test_mariadb_pid_file_fallback_uses_same_proof_and_start_binding(self):
        from myflames.connector import ConnectorError
        self.default_sql['identity'][0][3] = '11.4.5-MariaDB'
        self.default_sql['main_pid'] = ConnectorError('performance_schema unavailable')
        result = self.finish(self.start())
        self.assertEqual(result['state'], 'done', result)
        self.assertEqual(len(self.trace_commands), 1)
