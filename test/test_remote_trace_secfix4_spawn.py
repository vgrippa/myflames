"""SECFIX4-A tests: keep on_spawn local/fast and guard post-spawn cancel/deadline before stdin."""
import io
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from myflames import galera_host, remote_service, remote_trace, sftp, ssh_connections, ssh_tunnel, waits
from test_remote_trace import TraceHarness

_ORIG_GALERA_HOST_RUN = galera_host.run
_ORIG_POPEN = subprocess.Popen
_ORIG_THREAD = threading.Thread
_KILLPG = getattr(os, 'killpg', None)


class _StdinSpy(object):
    """Wrap process.stdin (C FileIO or BytesIO) to record write attempts."""

    def __init__(self, stream, on_write):
        self._stream = stream
        self._on_write = on_write
        self.bytes_written = 0

    def write(self, data):
        chunk = bytes(data)
        self._on_write(chunk)
        self.bytes_written += len(chunk)
        return self._stream.write(data)

    def close(self):
        return self._stream.close()

    def __getattr__(self, name):
        return getattr(self._stream, name)


class _SuspendedWindowsProcess(object):
    """Fake suspended Windows child process with an inspectable stdin stream."""

    def __init__(self, on_write):
        self.pid = 2 ** 22 + 41
        self.returncode = None
        self.stdin = _StdinSpy(io.BytesIO(), on_write)
        self.stdout = io.BytesIO(b'')
        self.stderr = None
        self.killed = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = -1
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -1


def _sftp_local_patches():
    return (
        mock.patch.object(sftp, 'find_ssh', return_value='/test/ssh'),
        mock.patch.object(sftp, 'known_hosts_config', return_value=([], [])),
        mock.patch.object(sftp, '_session_option_keys',
                          return_value=frozenset(('forkafterauthentication', 'sessiontype', 'stdinnull'))),
        mock.patch.object(sftp, '_knows_transport_option', return_value=False),
        mock.patch.object(sftp, '_knows_use_keychain', return_value=True),
    )


class GaleraHostSpawnBoundaryTests(unittest.TestCase):
    ALIAS = '[galera.test]:2222'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myflames-secfix4-host-')
        self.addCleanup(self.temp.cleanup)
        self.root = os.path.realpath(self.temp.name)
        self.processes = []
        self.addCleanup(self.reap_processes)
        patches = [
            mock.patch.dict(os.environ, HOME=self.root, USERPROFILE=self.root,
                            MYFLAMES_SSH_HOME=self.root, MYFLAMES_SECRET_BACKEND='vault'),
            mock.patch.object(tempfile, 'tempdir', self.root),
            *_sftp_local_patches(),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.record = dict(id='a' * 32, name='Galera host', host='galera.test', user='operator',
                           port=2222, auth='agent', key_path='',
                           _known_hosts=os.path.join(self.root, 'trusted hosts'))

    def reap_processes(self):
        for process in self.processes:
            if _KILLPG is not None:
                try:
                    _KILLPG(process.pid, signal.SIGKILL)
                except OSError:
                    pass
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass

    def _spawn_local(self, code, stdin_writes, writer_threads, **extra_kwargs):
        def spawn(_args, **kwargs):
            proc = _ORIG_POPEN([sys.executable, '-u', '-c', code], **kwargs)
            if proc.stdin is not None:
                proc.stdin = _StdinSpy(proc.stdin, lambda chunk: stdin_writes.append(bytes(chunk)))
            self.processes.append(proc)
            return proc

        def make_thread(*args, **kwargs):
            if kwargs.get('name') == 'trace-ssh-input':
                writer_threads.append(kwargs.get('name'))
            return _ORIG_THREAD(*args, **kwargs)

        return spawn, make_thread

    @unittest.skipUnless(os.name == 'posix', 'real local child process requires POSIX')
    def test_on_spawn_past_deadline_sends_no_stdin_posix_and_nt(self):
        program = b'interval:s:1 { exit(); }\n'

        # POSIX: real local child process.
        with self.subTest(platform='posix'):
            stdin_writes = []
            writer_threads = []
            spawn, make_thread = self._spawn_local(
                'import sys; data = sys.stdin.buffer.read(); sys.stdout.write(str(len(data)))',
                stdin_writes, writer_threads,
            )

            def slow_on_spawn_posix():
                end = time.monotonic() + 0.08
                while time.monotonic() < end:
                    time.sleep(0.01)

            with mock.patch.object(subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(galera_host.threading, 'Thread', side_effect=make_thread):
                res_posix = galera_host.run(
                    ['sudo', '-n', '--', '/usr/bin/bpftrace', '-f', 'json', '-'],
                    self.record, None, 0.05,
                    host_key_alias=self.ALIAS, on_spawn=slow_on_spawn_posix,
                    trace=True, stdin_bytes=program,
                )
            self.assertEqual(res_posix['outcome'], 'unknown')
            self.assertEqual(res_posix['reason'], 'SSH timed out; it may have run.')
            self.assertEqual(stdin_writes, [])
            self.assertEqual(writer_threads, [])
            self.assertIsNotNone(self.processes[-1].poll())

        # Windows ('nt'): child starts suspended; _join_job must not be called and no stdin written.
        with self.subTest(platform='nt'):
            from myflames import win_job  # Load ctypes before selecting Windows.
            nt_writes = []
            nt_writers = []
            nt_proc = _SuspendedWindowsProcess(lambda chunk: nt_writes.append(bytes(chunk)))

            def make_nt_thread(*args, **kwargs):
                if kwargs.get('name') == 'trace-ssh-input':
                    nt_writers.append(kwargs.get('name'))
                return _ORIG_THREAD(*args, **kwargs)

            def slow_on_spawn_nt():
                end = time.monotonic() + 0.08
                while time.monotonic() < end:
                    time.sleep(0.01)

            with mock.patch.object(os, 'name', 'nt'), \
                    mock.patch.object(ssh_tunnel, 'ssh_environment', return_value={}), \
                    mock.patch.object(ssh_tunnel, '_join_job') as join_job, \
                    mock.patch.object(subprocess, 'run', return_value=mock.Mock(returncode=0)), \
                    mock.patch.object(subprocess, 'Popen', return_value=nt_proc) as popen, \
                    mock.patch.object(galera_host.threading, 'Thread', side_effect=make_nt_thread):
                res_nt = galera_host.run(
                    ['sudo', '-n', '--', '/usr/bin/bpftrace', '-f', 'json', '-'],
                    self.record, None, 0.05,
                    host_key_alias=self.ALIAS, on_spawn=slow_on_spawn_nt,
                    trace=True, stdin_bytes=program,
                )
            self.assertTrue(popen.call_args[1]['creationflags'] & win_job.CREATE_SUSPENDED)
            join_job.assert_not_called()
            self.assertEqual(res_nt['outcome'], 'unknown')
            self.assertEqual(res_nt['reason'], 'SSH timed out; it may have run.')
            self.assertEqual(nt_writes, [])
            self.assertEqual(nt_writers, [])
            self.assertTrue(nt_proc.killed)

    @unittest.skipUnless(os.name == 'posix', 'real local child process requires POSIX')
    def test_cancel_during_on_spawn_sends_no_stdin_posix_and_nt(self):
        program = b'interval:s:1 { exit(); }\n'

        # POSIX: cancel set inside on_spawn must skip starting stdin writer and return unknown.
        with self.subTest(platform='posix'):
            cancel_posix = threading.Event()
            stdin_writes = []
            writer_threads = []
            spawn, make_thread = self._spawn_local(
                'import sys, time; time.sleep(60)',
                stdin_writes, writer_threads,
            )

            with mock.patch.object(subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(galera_host.threading, 'Thread', side_effect=make_thread):
                res_posix = galera_host.run(
                    ['sudo', '-n', '--', '/usr/bin/bpftrace', '-f', 'json', '-'],
                    self.record, None, 3, cancel=cancel_posix,
                    host_key_alias=self.ALIAS, on_spawn=cancel_posix.set,
                    trace=True, stdin_bytes=program,
                )
            self.assertEqual(res_posix['outcome'], 'unknown')
            self.assertEqual(res_posix['reason'], 'SSH was cancelled; it may have run.')
            self.assertEqual(stdin_writes, [])
            self.assertEqual(writer_threads, [])
            self.assertIsNotNone(self.processes[-1].poll())

        # Windows ('nt'): cancel set inside on_spawn must not call _join_job and must not send stdin.
        with self.subTest(platform='nt'):
            from myflames import win_job
            cancel_nt = threading.Event()
            nt_writes = []
            nt_writers = []
            nt_proc = _SuspendedWindowsProcess(lambda chunk: nt_writes.append(bytes(chunk)))

            def make_nt_thread(*args, **kwargs):
                if kwargs.get('name') == 'trace-ssh-input':
                    nt_writers.append(kwargs.get('name'))
                return _ORIG_THREAD(*args, **kwargs)

            with mock.patch.object(os, 'name', 'nt'), \
                    mock.patch.object(ssh_tunnel, 'ssh_environment', return_value={}), \
                    mock.patch.object(ssh_tunnel, '_join_job') as join_job, \
                    mock.patch.object(subprocess, 'run', return_value=mock.Mock(returncode=0)), \
                    mock.patch.object(subprocess, 'Popen', return_value=nt_proc) as popen, \
                    mock.patch.object(galera_host.threading, 'Thread', side_effect=make_nt_thread):
                res_nt = galera_host.run(
                    ['sudo', '-n', '--', '/usr/bin/bpftrace', '-f', 'json', '-'],
                    self.record, None, 3, cancel=cancel_nt,
                    host_key_alias=self.ALIAS, on_spawn=cancel_nt.set,
                    trace=True, stdin_bytes=program,
                )
            self.assertTrue(popen.call_args[1]['creationflags'] & win_job.CREATE_SUSPENDED)
            join_job.assert_not_called()
            self.assertEqual(res_nt['outcome'], 'unknown')
            self.assertEqual(res_nt['reason'], 'SSH was cancelled; it may have run.')
            self.assertEqual(nt_writes, [])
            self.assertEqual(nt_writers, [])
            self.assertTrue(nt_proc.killed)


class RemoteTraceSpawnOrderTests(TraceHarness):
    def setUp(self):
        super().setUp()
        self.processes = []
        self.addCleanup(self.reap_processes)
        for patch in _sftp_local_patches():
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.cleanup_traces)

    def reap_processes(self):
        for process in self.processes:
            if _KILLPG is not None:
                try:
                    _KILLPG(process.pid, signal.SIGKILL)
                except OSError:
                    pass
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass

    def _run_recording_with_real_galera_host(self, events, child_code, slow_sql_s=0.0, slow_proof_s=0.0,
                                             trace_timeout_s=None):
        orig_read_pseudo = self.read_pseudo
        orig_read_small = self.read_small
        orig_bind = sftp._Askpass.bind
        sample = {
            'top': {'reading_server': {'verified': True, 'server_key': 'mysql:uuid'},
                    'coverage': {'uptime_s': 100}, 'statements': []},
            'waits': {}, 'server': object(), 't': 1,
        }
        sql_calls = [0]
        run_phase = [False]
        def track(name):
            events.append((name, threading.get_ident()))

        def slow_context(_conn):
            sql_calls[0] += 1
            track('sql_sample')
            if sql_calls[0] == 1 and slow_sql_s > 0:
                time.sleep(slow_sql_s)
            return sample

        def tracked_read_pseudo(path, limit=65536):
            track('proof_read')
            if run_phase[0] and slow_proof_s > 0:
                time.sleep(slow_proof_s)
            return orig_read_pseudo(path, limit)

        def tracked_read_small(path, limit=65536):
            track('ssh_read')
            return orig_read_small(path, limit)

        def tracked_bind(helper_self, pid):
            track('bind')
            return orig_bind(helper_self, pid)

        def host_router(argv, ssh, secret, timeout, **kwargs):
            if not kwargs.get('trace'):
                track('ssh_read')
                return self._fake_host_run(argv, ssh, secret, timeout, **kwargs)
            return _ORIG_GALERA_HOST_RUN(argv, ssh, secret, timeout, **kwargs)

        def spawn_trace(_args, **kwargs):
            track('popen')
            proc = _ORIG_POPEN([sys.executable, '-u', '-c', child_code], **kwargs)
            if proc.stdin is not None:
                proc.stdin = _StdinSpy(proc.stdin, lambda _chunk: track('stdin_write'))
            self.processes.append(proc)
            return proc

        if trace_timeout_s is not None:
            self.catalog.kill_budget = mock.Mock(return_value=trace_timeout_s)
            plan_opts = {'seconds': 10}
        else:
            plan_opts = {'seconds': 5}

        self.context_reader.side_effect = slow_context
        with mock.patch.object(self.remote, 'read_pseudo', side_effect=tracked_read_pseudo), \
                mock.patch.object(self.remote, 'read_small', side_effect=tracked_read_small), \
                mock.patch.object(waits, 'compute_waits', return_value={'window': {}}):
            plan = self.planned(options=plan_opts)
            events.clear()
            run_phase[0] = True
            with mock.patch.object(galera_host, 'run', side_effect=host_router), \
                    mock.patch.object(subprocess, 'Popen', side_effect=spawn_trace), \
                    mock.patch.object(sftp._Askpass, 'bind', tracked_bind):
                started_at = time.monotonic()
                started = self.start(plan)
                if trace_timeout_s is not None:
                    self.workspace.remote_traces['jobs'][started['collection_id']]['worker'].join(20)
                result = self.finish(started)
                if trace_timeout_s is not None:
                    self.assertGreater(time.monotonic() - started_at, trace_timeout_s)
                return result

    @unittest.skipUnless(os.name == 'posix', 'real local child process requires POSIX')
    def test_slow_context_and_proof_run_before_popen_with_no_io_before_stdin(self):
        # The warm-up and full proof each take 5.2 s, exceeding the minimum
        # 10 s recording budget before Popen. Context runs independently.
        events = []
        child_code = 'import sys; sys.stdin.buffer.read(); print("{}")'
        result = self._run_recording_with_real_galera_host(
            events, child_code, slow_sql_s=0.7, slow_proof_s=5.2, trace_timeout_s=10,
        )
        self.assertEqual(result['state'], 'done', result)
        names = [name for name, _ in events]
        self.assertIn('popen', names)
        self.assertIn('stdin_write', names)
        popen_idx = names.index('popen')
        stdin_idx = names.index('stdin_write')
        self.assertLess(popen_idx, stdin_idx)
        first_sql_idx = names.index('sql_sample')
        self.assertLess(first_sql_idx, popen_idx)
        # The concurrent SQL baseline and the full proof both finish before Popen here.
        self.assertTrue(any(first_sql_idx < idx < popen_idx
                            for idx, name in enumerate(names) if name == 'proof_read'))
        spawn_thread = events[popen_idx][1]
        between = [name for name, thread in events[popen_idx + 1:stdin_idx] if thread == spawn_thread]
        self.assertNotIn('sql_sample', between)
        self.assertNotIn('proof_read', between)
        self.assertNotIn('ssh_read', between)

    @unittest.skipUnless(os.name == 'posix', 'askpass helper is POSIX only')
    def test_helper_bind_runs_before_any_stdin_byte_is_written(self):
        # 1. Direct galera_host.run with password auth: helper.bind runs before stdin bytes
        #    so the askpass helper succeeds and stdin arrives intact.
        direct_events = []
        orig_bind = sftp._Askpass.bind
        program = b'interval:s:1 { exit(); }\n'
        secret = 'ssh-secret-value-99'
        child_code = (
            'import os, subprocess, sys\n'
            'pw = subprocess.check_output([os.environ["SSH_ASKPASS"]], stderr=subprocess.DEVNULL)\n'
            'data = sys.stdin.buffer.read()\n'
            'print(pw.decode("utf-8").strip() + ":" + str(len(data)))\n'
        )

        def tracked_bind(helper_self, pid):
            direct_events.append(('bind', pid))
            return orig_bind(helper_self, pid)

        def spawn_direct(_args, **kwargs):
            direct_events.append(('popen', None))
            proc = _ORIG_POPEN([sys.executable, '-u', '-c', child_code], **kwargs)
            proc.stdin = _StdinSpy(proc.stdin, lambda chunk: direct_events.append(('stdin_write', len(chunk))))
            self.processes.append(proc)
            return proc

        with mock.patch.object(subprocess, 'Popen', side_effect=spawn_direct), \
                mock.patch.object(sftp._Askpass, 'bind', tracked_bind):
            direct_res = _ORIG_GALERA_HOST_RUN(
                ['sudo', '-n', '--', '/usr/bin/bpftrace', '-f', 'json', '-'],
                dict(self.ssh, auth='password'), secret, 3,
                host_key_alias=remote_service._host_key_alias(self.ssh),
                on_spawn=lambda: direct_events.append(('on_spawn', None)),
                trace=True, stdin_bytes=program,
            )
        self.assertEqual(direct_res['outcome'], 'ok', direct_res)
        self.assertEqual(direct_res['output'], '[redacted]:%d\n' % len(program))
        names = [item[0] for item in direct_events]
        self.assertLess(names.index('on_spawn'), names.index('bind'))
        self.assertLess(names.index('bind'), names.index('stdin_write'))

        # 2. Integrated password-auth recording with slow SQL/proof reads: no slow SQL or SSH
        #    work runs between Popen and helper.bind (nor before stdin_write).
        saved = ssh_connections.save(self.store, {
            'connection': {'id': self.ssh['id'], 'name': 'DB1 PW',
                           'host': 'db1.example', 'port': 22, 'user': 'ops',
                           'auth': 'password'},
            'secret': secret,
        })['connection']
        self.ssh = ssh_connections.get(self.store, saved['id'])
        rec_events = []
        rec_result = self._run_recording_with_real_galera_host(
            rec_events, child_code, slow_sql_s=0.25, slow_proof_s=0.2,
        )
        self.assertEqual(rec_result['state'], 'done', rec_result)
        rec_names = [name for name, _ in rec_events]
        popen_idx = rec_names.index('popen')
        bind_idx = rec_names.index('bind')
        stdin_idx = rec_names.index('stdin_write')
        self.assertLess(popen_idx, bind_idx)
        self.assertLess(bind_idx, stdin_idx)
        spawn_thread = rec_events[popen_idx][1]
        between_popen_and_bind = [name for name, thread in rec_events[popen_idx + 1:bind_idx]
                                  if thread == spawn_thread]
        self.assertNotIn('sql_sample', between_popen_and_bind)
        self.assertNotIn('proof_read', between_popen_and_bind)
        self.assertNotIn('ssh_read', between_popen_and_bind)


if __name__ == '__main__':
    unittest.main()
