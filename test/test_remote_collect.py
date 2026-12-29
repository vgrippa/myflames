"""Collections with real reviews, host leases, audit rows and private saved files.

Only transports, optional SQL observations and host counters are doubles. No
database or SSH server is opened. Thread handshakes exercise the Stop races.
"""
import contextlib
import copy
import datetime
import json
import os
import sqlite3
import threading
import time
from unittest import mock

from myflames import ebpf_catalog as real_catalog
from myflames import dbops, galera_host, health, host_metrics as real_metrics
from myflames import read_cancel, remote_actions, remote_trace, ssh_connections
from test_remote_trace import TraceHarness


class CollectHarness(TraceHarness):
    def setUp(self):
        super().setUp()
        self.metrics.SECTIONS = real_metrics.SECTIONS
        self.metrics.parse_meminfo = real_metrics.parse_meminfo
        self.metrics.series_point = real_metrics.series_point
        for name in ('CATALOG', 'STOP_MIN', 'STOP_MAX', 'supports_early_stop', 'program', 'kill_budget', 'entries'):
            setattr(self.catalog, name, getattr(real_catalog, name))
        self.meminfo = b'MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n'
        self.sample_calls = 0
        self.sample_hook = None
        self.samples_ready = threading.Event()
        self.trace_release = threading.Event()
        self.trace_release.set()
        self.stop_arrived = threading.Event()
        self.stop_commands = []
        self.stop_results = []
        self.stop_hook = None
        self.before_trace = None
        self.after_spawn = None
        self.trace_result = None
        self.metrics.take_sample.side_effect = self.sample
        self.metrics.compare.side_effect = self.compare
        self.catalog.parse.return_value = {'kind': 'stacks', 'total': 5, 'stacks': [], 'truncated': False}
        self.patch(mock.patch.object(remote_trace, '_send_stop_signal', side_effect=self.sent(remote_trace._send_stop_signal)))
        self.patch(mock.patch.object(remote_trace, '_sql_variables', return_value={}))
        self.patch(mock.patch.object(remote_trace, '_paths', return_value={}))
        self.patch(mock.patch.object(health, 'take_sample', side_effect=lambda conn: {'t': time.time(), 'status': {}}))
        self.patch(mock.patch.object(remote_trace, '_thread_snapshot', return_value={'threads': {}, 'note': None}))

    def patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def sent(self, send):
        # As on a real host: the recordings end after the signal, and the stop
        # command has answered by then.
        def stop(*args, **kwargs):
            try:
                return send(*args, **kwargs)
            finally:
                if self.stop_arrived.is_set():
                    self.stop_arrived.clear()
                    self.trace_release.set()
        return stop

    def cleanup_traces(self):
        self.trace_release.set()
        super().cleanup_traces()
        with remote_trace._LOCK:
            self.assertFalse(remote_trace._CONNECTION_BUSY)

    def read_pseudo(self, path, limit=65536):
        if path == '/proc/meminfo':
            if isinstance(self.meminfo, Exception):
                raise self.meminfo
            return self.meminfo
        return super().read_pseudo(path, limit)

    def sample(self, remote, pid, paths=None, sections=None, **unused):
        self.sample_calls += 1
        if self.sample_hook:
            self.sample_hook(self.sample_calls)
        sample = {'t': time.time(), 'sections': sections, 'proc': {'starttime': self.proc_start}, 'pid': pid}
        self.samples_ready.set()
        return sample

    def compare(self, first, second, **unused):
        return {'schema': 'host-1.0', 'sections': second['sections'], 'sample_t': second['t'],
                'read_at': remote_trace._iso(second['t']), 'cpu': {'idle_pct': 75, 'loadavg': [1]},
                'memory': {'available_bytes': 123}, 'mysqld': {'rss_anon_bytes': 4, 'rss_file_bytes': 5}}

    @contextlib.contextmanager
    def quick_samples(self):
        sample_os = remote_trace._sample_os
        def sample(*args):
            sample_os(*args)
            return time.monotonic() + .02
        with mock.patch.object(remote_trace, '_sample_os', side_effect=sample):
            yield

    def wait_for(self, predicate, timeout=5):
        end = time.monotonic() + timeout
        while not predicate() and time.monotonic() < end:
            threading.Event().wait(.01)
        self.assertTrue(predicate(), 'collection did not reach the expected state')

    def planned(self, ids=('cpu_profile',), sections=(), **extra):
        recordings = [{'catalog_id': ident, 'options': {'acknowledge_overhead': True} if ident == 'syscalls' else {}}
                      for ident in ids]
        payload = dict(connection=self._conn_dict(), os=list(sections), recordings=recordings, limit_s=10, interval_s=2)
        payload.update(extra)
        return remote_trace.plan(payload, self.workspace)

    def job(self, started):
        return self.workspace.remote_traces['jobs'][started['collection_id']]

    def get(self, started, after=0):
        return remote_trace.get(dict(started, after=after) if 'state' not in started else
                                {'collection_id': started['collection_id'], 'after': after}, self.workspace)

    def stop(self, started):
        return remote_trace.stop({'collection_id': started['collection_id']}, self.workspace)

    def finish(self, started):
        worker = self.job(started)['worker']
        worker.join(5)
        self.assertFalse(worker.is_alive(), 'collection worker must finish')
        job = self.job(started)
        helpers = [job.get('starter'), job.get('context_worker'), job.get('timer')]
        helpers.extend(r.get('worker') for r in job['runners'])
        self.assertTrue(all(t is None or not t.is_alive() for t in helpers), 'collection helpers must finish')
        self.assertFalse(job['pre']['programs'])
        return self.get(started)

    def transport(self, argv, ssh, secret, timeout, **kwargs):
        galera_host._command(argv, trace=kwargs.get('trace', False), read_only=kwargs.get('read_only', False),
                            trace_stop=kwargs.get('trace_stop', False))
        if kwargs.get('trace_stop'):
            kwargs['before_login']()
            self.stop_commands.append((tuple(argv), kwargs, timeout))
            if self.stop_hook:
                return self.stop_hook(len(self.stop_commands), tuple(argv), kwargs, timeout)
            result = self.stop_results.pop(0) if self.stop_results else {'exit_code': 1, 'outcome': 'error', 'reason': None}
            if isinstance(result, Exception):
                raise result
            if (result.get('exit_code') in (0, 1) and result.get('outcome') in ('ok', 'error')
                    and not result.get('truncated')):
                self.stop_arrived.set()
            return result
        if not kwargs.get('trace'):
            return self._fake_host_run(argv, ssh, secret, timeout, **kwargs)
        index = len(self.trace_commands)
        if self.before_trace:
            self.before_trace(index, kwargs)
        kwargs['before_login']()
        self.trace_commands.append((copy.deepcopy(argv), kwargs))
        kwargs['on_spawn']()
        self.spawned.set()
        if self.after_spawn:
            self.after_spawn(index)
        while not self.trace_release.wait(.02):
            if kwargs['cancel'].is_set():
                return {'exit_code': None, 'outcome': 'unknown', 'output': '', 'reason': 'Local cleanup.'}
        if self.trace_result:
            return self.trace_result(index)
        return {'exit_code': 0, 'outcome': 'ok', 'output': '{}', 'truncated': False, 'reason': None}


class CollectionTests(CollectHarness):
    def test_os_only_needs_no_review_audit_or_host_claim(self):
        self.ebpf['bpftrace'] = {'path': None, 'version': None}
        review = self.planned(ids=(), sections=('cpu', 'memory'))
        self.assertFalse(review['needs_review'])
        self.assertIsNone(review['memory'])
        self.assertIsNone(review['stop_command'])
        opens = len(self.sql_opens)
        with self.quick_samples():
            started = self.start(review)
            self.wait_for(lambda: self.get(started)['os']['next'] >= 2)
            self.stop(started)
            view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual(view['ended_by'], 'user')
        self.assertEqual(view['os']['state'], 'done')
        self.assertEqual(view['os']['sections'], ['cpu', 'memory'])
        self.assertEqual(len(self.sql_opens) - opens, 1)
        self.pinned_opener.assert_called_once()
        self.assertIsNone(view['audit_id'])
        self.assertFalse(list(self.store.audit_records()))
        self.assertFalse(remote_trace._BUSY)
        self.assertFalse(self.trace_commands)
        self.assertEqual(view['stop']['signal'], 'not_needed')
        tail = self.get(started, after=1)['os']
        self.assertEqual(tail['points'], view['os']['points'][1:])
        self.assertEqual(tail['next'], view['os']['next'])

    def test_password_that_is_also_a_word_of_the_program_does_not_block_recording(self):
        # The review shows the exact program. Its words are this module's own.
        with mock.patch.object(remote_trace, '_collection_secrets', return_value=['mysql', 'comm', 'kill']):
            review = self.planned()
            program = review['recordings'][0]['program']
            self.assertIn('comm', program)
            self.assertEqual(self.workspace.remote_traces['plans'][review['token']]['programs'],
                             {'cpu_profile': program})
            view = self.finish(self.start(review))
        self.assertEqual(view['state'], 'done', view)
        self.assertEqual(self.trace_commands[0][1]['stdin_bytes'], program.encode('utf-8'))

    def test_done_is_shown_only_when_keep_delete_and_start_are_possible(self):
        in_audit, release = threading.Event(), threading.Event()
        complete = dbops.AuditTrail.complete
        def slow(audit, *args, **kwargs):
            in_audit.set()
            self.assertTrue(release.wait(5))
            return complete(audit, *args, **kwargs)
        with mock.patch.object(dbops.AuditTrail, 'complete', slow):
            started = self.start(self.planned())
            self.assertTrue(in_audit.wait(5))
            self.assertNotIn(self.get(started)['state'], remote_trace.TERMINAL)
            release.set()
            self.wait_for(lambda: self.get(started)['state'] in remote_trace.TERMINAL)
        # No join: the state alone promises that these three work.
        self.assertTrue(remote_trace.save({'collection_id': started['collection_id']}, self.workspace)['saved'])
        second = self.start(self.planned())
        self.assertEqual(self.finish(second)['state'], 'done')
        remote_trace.delete({'collection_id': started['collection_id']}, self.workspace)

    def test_failed_claim_cleanup_still_ends_the_collection(self):
        class BrokenClaim(object):
            in_transaction = True

            def __init__(self, claim):
                self.claim = claim

            def execute(self, sql, *args):
                if sql == 'ROLLBACK':
                    raise sqlite3.OperationalError('disk I/O error')
                return self.claim.execute(sql, *args)

            def close(self):
                self.claim.close()
                raise sqlite3.OperationalError('disk I/O error')

        prepare = remote_trace._prepare_collection_spawn

        def login_fails(argv, ssh, secret, timeout, **kwargs):
            if not kwargs.get('trace'):
                return self._fake_host_run(argv, ssh, secret, timeout, **kwargs)
            kwargs['before_login']()
            raise RuntimeError('login failed')

        review = self.planned(ids=('cpu_profile', 'fsync_by_file'))
        with mock.patch.object(remote_trace, '_prepare_collection_spawn',
                               side_effect=lambda *args: BrokenClaim(prepare(*args))), \
                mock.patch.object(galera_host, 'run', side_effect=login_fails):
            view = self.finish(self.start(review))
        # A kept spawn gate would block the second recording and every later Stop.
        self.assertEqual([item['state'] for item in view['items']], ['failed', 'failed'])
        self.assertTrue(all('login failed' in item['message'] for item in view['items']), view['items'])
        self.assertFalse(remote_trace._CONNECTION_BUSY)
        self.assertFalse(remote_trace._BUSY)

    def test_three_recordings_and_os_share_connections_token_and_audit(self):
        self.trace_release.clear()
        review = self.planned(ids=('cpu_profile', 'off_cpu', 'fsync_by_file'), sections=('cpu',))
        opens = len(self.sql_opens)
        with self.quick_samples():
            started = self.start(review)
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1 and len(self.trace_commands) == 3)
            self.assertEqual(len(self.trace_commands), 3)
            self.stop(started)
            view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual([v['state'] for v in view['items']], ['done'] * 3)
        self.assertEqual(len(self.sql_opens) - opens, 1)
        self.pinned_opener.assert_called_once()
        rows = list(self.store.audit_records())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['id'], view['audit_id'])
        self.assertEqual(rows[0]['target']['kill_budget_s'], max(v['kill_budget_s'] for v in review['recordings']) + 30)
        for expected, (argv, args) in zip(review['recordings'], self.trace_commands):
            self.assertEqual(args['stdin_bytes'], expected['program'].encode())
            self.assertEqual(galera_host._command(argv, trace=True), expected['command'])
            self.assertNotIn('result', view['items'][0])
            parsed = remote_trace.result({'collection_id': started['collection_id'], 'catalog_id': expected['catalog_id']}, self.workspace)
            self.assertEqual(parsed['result']['total'], 5)
        self.assertEqual(len(self.stop_commands), 1)
        self.assertEqual(galera_host._command(self.stop_commands[0][0], trace_stop=True), review['stop_command'])
        self.assertEqual(self.context_reader.call_count, 1)  # Unavailable baseline is not retried per recording.

    def test_audit_row_exists_before_first_program_starts(self):
        before_spawn = []
        def observe(index, args):
            rows = list(self.store.audit_records())
            before_spawn.append(rows)
        self.before_trace = observe
        view = self.finish(self.start())
        self.assertEqual(view['state'], 'done')
        self.assertEqual(len(before_spawn), 1)
        self.assertEqual(len(before_spawn[0]), 1)
        self.assertEqual(before_spawn[0][0]['status'], 'pending')
        self.assertIsNone(before_spawn[0][0]['target']['spawned_at'])

    def test_natural_completion_and_compile_failure_keep_other_results(self):
        self.trace_result = lambda index: ({'exit_code': 2, 'outcome': 'error', 'output': 'compile error', 'reason': 'compile failed'}
                                          if index == 1 else {'exit_code': 0, 'outcome': 'ok', 'output': '{}'})
        self.catalog.parse.side_effect = lambda ident, *a, **kw: {'error': 'Cannot compile this program.'} if ident == 'off_cpu' else {'kind': 'table', 'rows': []}
        view = self.finish(self.start(self.planned(ids=('cpu_profile', 'off_cpu', 'fsync_by_file'))))
        self.assertEqual(view['state'], 'done')
        self.assertEqual(view['ended_by'], 'finished')
        self.assertEqual([i['state'] for i in view['items']], ['done', 'failed', 'done'])
        self.assertIn('compile', view['items'][1]['message'])
        self.assertFalse(remote_trace._BUSY)

    def test_stop_before_worker_starts_has_no_spawn(self):
        entered, release = threading.Event(), threading.Event()
        execute = remote_trace._execute
        def delayed(*args):
            entered.set()
            release.wait(5)
            execute(*args)
        with mock.patch.object(remote_trace, '_execute', side_effect=delayed):
            started = self.start()
            self.assertTrue(entered.wait(5))
            view = self.stop(started)
            release.set()
            view = self.finish(started)
        self.assertEqual(view['items'][0]['state'], 'cancelled')
        self.assertEqual(view['state'], 'failed')
        self.assertFalse(self.trace_commands)
        self.assertFalse(self.stop_commands)
        self.assertFalse(remote_trace._BUSY)

    def test_stop_between_spawns_refuses_next_program(self):
        self.trace_release.clear()
        entered, release = threading.Event(), threading.Event()
        def before(index, args):
            if index == 1:
                entered.set()
                release.wait(5)
        self.before_trace = before
        started = self.start(self.planned(ids=('cpu_profile', 'off_cpu', 'fsync_by_file')))
        self.assertTrue(entered.wait(5))
        self.stop(started)
        release.set()
        view = self.finish(started)
        self.assertEqual([i['state'] for i in view['items']], ['done', 'cancelled', 'cancelled'])
        self.assertEqual(len(self.trace_commands), 1)

    @mock.patch.object(remote_trace, 'STOP_REPEAT_DELAYS_S', (60,))
    def test_stop_while_running_twice_preserves_partial_results(self):
        self.trace_release.clear()
        review = self.planned()
        started = self.start(review)
        self.assertTrue(self.spawned.wait(5))
        self.stop(started)
        # Until the recording has ended, a second click may send the signal again.
        self.assertTrue(self.job(started)['runners'][0]['exited'].wait(5))
        self.stop(started)
        view = self.finish(started)
        self.assertEqual(view['stop']['signal'], 'sent')
        self.assertEqual(view['state'], 'done')
        self.assertEqual(len(self.stop_commands), 1)
        self.assertFalse(self.job(started)['event'].is_set(), 'ordinary Stop must not cancel local SSH')

    def test_failed_stop_retries_without_killing_local_readers(self):
        self.trace_release.clear()
        self.stop_results = [{'exit_code': 255, 'outcome': 'unknown', 'reason': 'SSH lost.'}]
        started = self.start()
        self.assertTrue(self.spawned.wait(5))
        view = self.stop(started)
        self.assertEqual(view['stop']['signal'], 'failed')
        self.assertIsNotNone(view['stop']['ends_by'])
        self.assertFalse(self.job(started)['event'].is_set())
        self.assertTrue(self.job(started)['worker'].is_alive())
        self.stop(started)
        view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual(view['stop']['signal'], 'sent')
        self.assertEqual(len(self.stop_commands), 2)

    def test_stop_error_statuses_are_not_success(self):
        for result in ({'exit_code': -15, 'outcome': 'unknown'}, {'exit_code': None, 'outcome': 'unknown'},
                       {'exit_code': None, 'outcome': 'error'}, {'exit_code': 1, 'outcome': 'unknown'},
                       {'exit_code': 1, 'outcome': 'error', 'truncated': True}):
            with self.subTest(result=result):
                self.spawned.clear()
                self.trace_release.clear()
                self.stop_results = [result]
                started = self.start()
                self.assertTrue(self.spawned.wait(5))
                self.assertEqual(self.stop(started)['stop']['signal'], 'failed')
                self.trace_release.set()
                self.finish(started)

    def test_limit_stops_from_timer(self):
        self.trace_release.clear()
        started = self.start(self.planned(sections=('cpu',)))
        self.assertTrue(self.spawned.wait(5))
        timer = self.job(started)['timer']
        self.assertEqual(timer.interval, 10)
        timer.function(*timer.args, **timer.kwargs)
        view = self.finish(started)
        self.assertEqual(view['ended_by'], 'limit')
        self.assertEqual(view['stop']['signal'], 'sent')
        self.assertEqual(len(self.stop_commands), 1)

    def test_pid_change_between_spawns_refuses_later_items(self):
        def change(index, args):
            if index == 1:
                self.proc_start += 1
        self.before_trace = change
        view = self.finish(self.start(self.planned(ids=('cpu_profile', 'off_cpu', 'fsync_by_file'))))
        self.assertEqual(len(self.trace_commands), 1)
        self.assertEqual([i['state'] for i in view['items']], ['done', 'failed', 'failed'])
        self.assertIn('identity', view['items'][1]['message'])

    def test_late_spawn_is_refused(self):
        first = []
        def change(index, args):
            if index == 1:
                first[0]['first_spawn'] -= 31
        self.before_trace = change
        original = remote_trace._execute
        def execute(workspace, job, audit):
            first.append(job)
            original(workspace, job, audit)
        with mock.patch.object(remote_trace, '_execute', side_effect=execute):
            view = self.finish(self.start(self.planned(ids=('cpu_profile', 'off_cpu'))))
        self.assertEqual(view['items'][1]['state'], 'failed')
        self.assertIn('30-second', view['items'][1]['message'])

    def test_memory_threshold_and_unreadable_fallback(self):
        self.meminfo = b'MemTotal: 1048576 kB\nMemAvailable: 300000 kB\n'
        with self.assertRaises(remote_actions.RemoteActionRefusal) as caught:
            self.planned()
        self.assertEqual(caught.exception.code, 'memory')
        self.assertIn('64 MiB', str(caught.exception))
        self.assertIn('293.0 MiB', str(caught.exception))
        self.assertIn('Untick', str(caught.exception))
        self.meminfo = OSError('unreadable')
        self.assertIsNone(self.planned(ids=('cpu_profile', 'off_cpu', 'fsync_by_file'))['memory']['available_bytes'])
        with self.assertRaises(remote_actions.RemoteActionRefusal) as caught:
            self.planned(ids=('cpu_profile', 'off_cpu', 'fsync_by_file', 'slow_fs_ops'))
        self.assertEqual(caught.exception.code, 'memory')
        self.assertFalse(self.trace_commands)

    def test_busy_connection_includes_os_only(self):
        a = self.planned(ids=(), sections=('cpu',))
        b = self.planned(ids=(), sections=('memory',))
        started = self.start(a)
        self.wait_for(lambda: self.get(started)['os']['state'] == 'sampling')
        with self.assertRaises(remote_actions.RemoteActionRefusal) as caught:
            self.start(b)
        self.assertEqual(caught.exception.code, 'busy')
        self.stop(started)
        self.finish(started)

    def test_busy_host_across_connection_identities(self):
        other = self.store.save('profile', {'name': 'other', 'host': 'db1.example', 'port': 3306, 'user': 'different'}, 'p2')
        self.store.remote_access_save('p2', {'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service'})
        a, b = self.planned(), self.planned(connection=self._conn_dict(other))
        self.trace_release.clear()
        started = self.start(a)
        self.assertTrue(self.spawned.wait(5))
        with self.assertRaises(remote_actions.RemoteActionRefusal) as caught:
            self.start(b)
        self.assertEqual(caught.exception.code, 'busy')
        self.stop(started)
        self.finish(started)

    def test_token_is_one_use_and_every_collection_field_is_bound(self):
        review = self.planned()
        self.finish(self.start(review))
        with self.assertRaises(remote_actions.RemoteActionRefusal):
            self.start(review)
        changes = (lambda d: d['recordings'][0]['options'].update(hz=99),
                   lambda d: d.update(os=['cpu']), lambda d: d.update(limit_s=11),
                   lambda d: d.update(interval_s=5), lambda d: d.update(stop_number=d['stop_number'] + 1),
                   lambda d: d.update(stop_command='kill -0 123'),
                   lambda d: d['recordings'][0].update(argv=['sh', '-c', 'id']))
        for change in changes:
            with self.subTest(change=change):
                review = self.planned()
                pre = self.workspace.remote_traces['plans'][review['token']]
                change(pre['details'])
                before = len(self.trace_commands)
                with self.assertRaises(remote_actions.RemoteActionRefusal):
                    self.start(review)
                self.assertEqual(len(self.trace_commands), before)

    def test_changed_program_never_reaches_transport(self):
        review = self.planned()
        self.workspace.remote_traces['plans'][review['token']]['programs']['cpu_profile'] += 'system("id");'
        with self.assertRaises(remote_actions.RemoteActionRefusal):
            self.start(review)
        self.assertFalse(self.trace_commands)

    def test_slow_sample_does_not_delay_stop(self):
        entered, release = threading.Event(), threading.Event()
        def slow(number):
            if number >= 2 and self.spawned.is_set() and not entered.is_set():
                entered.set()
                release.wait(5)
        self.sample_hook = slow
        self.trace_release.clear()
        with self.quick_samples():
            started = self.start(self.planned(sections=('cpu',)))
            self.assertTrue(entered.wait(5))
            before = time.monotonic()
            view = self.stop(started)
            elapsed = time.monotonic() - before
            release.set()
            view = self.finish(started)
        self.assertLess(elapsed, 1)
        self.assertEqual(view['stop']['signal'], 'sent')
        self.assertEqual(view['os']['state'], 'done')
        self.assertEqual(view['state'], 'done')

    def test_server_restart_keeps_previous_points(self):
        def restart(number):
            if number == 3:
                self.proc_start += 1
        self.sample_hook = restart
        with self.quick_samples():
            started = self.start(self.planned(ids=(), sections=('cpu',)))
            view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual(view['os']['state'], 'failed')
        self.assertIn('restarted', view['os']['message'])
        self.assertEqual(len(view['os']['points']), 1)
        self.assertIsNotNone(view['os']['report'])
        self.assertIsNone(self.rules.host_family.call_args[0][1], 'a restarted SQL server must not supply old-window cross-checks')

    def test_lost_sampling_ssh_does_not_cancel_recordings(self):
        def fail(number):
            if number == 3:
                raise OSError('SFTP lost')
        self.sample_hook = fail
        self.trace_release.clear()
        with self.quick_samples():
            started = self.start(self.planned(sections=('cpu',)))
            self.wait_for(lambda: self.get(started)['os']['state'] == 'failed')
            self.assertFalse(self.job(started)['event'].is_set())
            self.assertTrue(self.job(started)['worker'].is_alive())
            self.trace_release.set()
            view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual(view['os']['state'], 'failed')
        self.assertEqual(view['items'][0]['state'], 'done')
        self.assertEqual(len(view['os']['points']), 1)

    def test_unconfirmed_exit_retains_host_claim_until_last_budget(self):
        self.trace_result = lambda index: {'exit_code': 255, 'outcome': 'unknown', 'output': '', 'reason': 'Connection lost.'}
        started = self.start(self.planned(ids=('cpu_profile', 'fsync_by_file')))
        view = self.finish(started)
        target = self.job(started)['pre']['target']
        self.assertEqual(view['state'], 'failed')
        self.assertIsNotNone(remote_trace._busy_until(target['host_key'], target['trust']['fingerprint']))
        claim = remote_trace._BUSY[target['host_key']]
        self.assertGreaterEqual(claim['wall_until'], max(r['ends_at'] for r in self.job(started)['runners']))
        rows = list(remote_actions._host_claim_rows(self.workspace))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['status'], 'unknown')
        started_at = datetime.datetime.fromisoformat(rows[0]['target']['spawned_at'])
        self.assertFalse(remote_actions._trace_claim_expired(rows[0], started_at + datetime.timedelta(seconds=30)))

    def test_maximum_claim_budget_accepts_660(self):
        self.assertEqual(remote_actions._MAX_TRACE_KILL_BUDGET_S, 660)
        row = {'operation': remote_trace.OPERATION, 'attempted_at': remote_trace._iso(),
               'target': {'spawned_at': remote_trace._iso(), 'kill_budget_s': 660}}
        self.assertEqual(remote_actions._trace_claim_wait(row), 660 + remote_actions.cluster_recovery.PENDING_MARGIN)
        review = self.planned(ids=('fsync_by_file',), limit_s=3600)
        self.assertEqual(review['recordings'][0]['seconds'], 600)
        view = self.finish(self.start(review))
        self.assertEqual(view['state'], 'done')

    def test_wrong_stale_and_cross_workspace_ids_never_signal(self):
        self.trace_release.clear()
        started = self.start()
        self.assertTrue(self.spawned.wait(5))
        other_workspace = type(self.workspace)(store=self.store)
        for key, workspace in (('0' * 32, self.workspace), ('../host', self.workspace),
                               (started['collection_id'], other_workspace)):
            with self.subTest(key=key), self.assertRaises(remote_actions.RemoteActionRefusal):
                remote_trace.stop({'collection_id': key}, workspace)
        self.assertFalse(self.stop_commands)
        self.assertTrue(self.job(started)['worker'].is_alive())
        self.stop(started)
        self.finish(started)
        remote_trace.delete({'collection_id': started['collection_id']}, self.workspace)
        with self.assertRaises(remote_actions.RemoteActionRefusal):
            self.stop(started)
        self.assertEqual(len(self.stop_commands), 1)

    def test_list_save_load_delete_and_legacy_format(self):
        started = self.start(self.planned(ids=('cpu_profile', 'off_cpu')))
        self.finish(started)
        payload = {'collection_id': started['collection_id']}
        saved = remote_trace.save(payload, self.workspace)
        self.assertTrue(saved['saved'])
        path = remote_trace._save_path(self.workspace, started['collection_id'])
        raw = path.read_text()
        self.assertEqual(json.loads(raw)['format'], 'collection-1.0')
        self.assertNotIn('program', raw)
        self.assertNotIn('profile:hz', raw)
        self.assertNotIn('ssh-secret', raw)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.workspace.remote_traces['jobs'].pop(started['collection_id'])
        loaded = self.get(started)
        self.assertEqual(len(loaded['items']), 2)
        self.assertTrue(loaded['saved'])
        with mock.patch.object(galera_host, 'run') as ssh:
            listing = remote_trace.list_collections({'connection': self._conn_dict()}, self.workspace)
            ssh.assert_not_called()
        self.assertEqual(len(listing['collections']), 1)
        self.assertTrue(all(e['enabled'] is None for e in listing['catalog']))
        self.assertNotIn('result', listing['collections'][0]['items'][0])
        self.assertTrue(remote_trace.delete(payload, self.workspace)['deleted'])
        old_id = '1' * 32
        target = remote_trace._target(self.workspace, self._conn_dict())
        old = {'recording_id': old_id, 'catalog_id': 'cpu_profile', 'created_at': remote_trace._iso(),
               'result': {'kind': 'stacks', 'total': 9}, 'profile_id': 'p1',
               'connection_identity': target['identity'], 'host_key_fingerprint': self.host_fp}
        old_path = remote_trace._save_path(self.workspace, old_id)
        old_path.write_text(json.dumps(old))
        os.chmod(old_path, 0o600)
        loaded = remote_trace.get({'collection_id': old_id, 'after': 0}, self.workspace)
        self.assertEqual(loaded['items'][0]['catalog_id'], 'cpu_profile')
        self.assertIsNone(loaded['os'])
        parsed = remote_trace.result({'collection_id': old_id, 'catalog_id': 'cpu_profile'}, self.workspace)
        self.assertEqual(parsed['result']['total'], 9)

    def test_shutdown_signals_once_then_cleans_up_and_releases_connection(self):
        self.trace_release.clear()
        self.stop_results = [{'exit_code': 255, 'outcome': 'unknown'}]
        started = self.start()
        self.assertTrue(self.spawned.wait(5))
        remote_trace.shutdown(self.workspace)
        view = self.finish(started)
        self.assertEqual(view['ended_by'], 'closed')
        self.assertTrue(self.job(started)['event'].is_set())
        self.assertEqual(len(self.stop_commands), 1)
        self.assertLessEqual(self.stop_commands[0][2], 3)
        self.assertFalse(remote_trace._CONNECTION_BUSY)
        self.assertTrue(remote_trace._BUSY, 'uncertain shutdown must keep the host claim')

    def test_new_text_fields_redact_ssh_saved_sql_and_session_secrets(self):
        secrets = ('ssh-secret-value-99', 'db-secret-value-42', 'session-secret-88')
        message = ' '.join(secrets)
        self.rules.host_family.return_value = {'family': 'host', 'status': 'ok', 'message': message}
        self.metrics.compare.side_effect = lambda first, second, **kw: dict(self.compare(first, second), hostname=message)
        self.catalog.parse.return_value = {'kind': 'table', 'rows': [], 'notes': [message]}
        self.stop_results = [{'exit_code': 255, 'outcome': 'unknown', 'reason': message}]
        self.trace_release.clear()
        with self.quick_samples():
            review = self.planned(sections=('cpu',), connection=self._conn_dict(password=secrets[-1]))
            started = self.start(review)
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1 and self.spawned.is_set())
            failed_stop = self.stop(started)
            self.stop(started)
            view = self.finish(started)
        parsed = remote_trace.result({'collection_id': started['collection_id'], 'catalog_id': 'cpu_profile'}, self.workspace)
        saved = remote_trace.save({'collection_id': started['collection_id']}, self.workspace)
        text = json.dumps([review, failed_stop, view, parsed, saved, list(self.store.audit_records())])
        for secret in secrets:
            self.assertNotIn(secret, text)
        self.assertIn('[redacted]', text)

    def test_request_validation_rejects_seconds_duplicates_and_unknown_fields(self):
        bad = ({'os': ['cpu', 'cpu']}, {'os': ['bogus']}, {'interval_s': True}, {'limit_s': False},
               {'limit_s': 9}, {'limit_s': 3601}, {'recordings': [{'catalog_id': 'cpu_profile', 'options': {'seconds': 10}}]},
               {'recordings': [{'catalog_id': 'cpu_profile', 'options': {}}, {'catalog_id': 'cpu_profile', 'options': {}}]},
               {'recordings': [], 'os': []})
        for extra in bad:
            with self.subTest(extra=extra), self.assertRaises(remote_actions.RemoteActionRefusal):
                self.planned(**extra)
        self.assertFalse(self.sql_opens)
        self.assertNotIn('/api/remote/trace/cancel', remote_trace.PATHS)
        self.assertIn('/api/remote/trace/stop', remote_trace.PATHS)
        self.assertIn('/api/remote/trace/result', remote_trace.PATHS)

    def test_all_ten_recordings_have_individual_limits(self):
        ids = tuple(entry.id for entry in real_catalog.CATALOG)
        review = self.planned(ids=ids, limit_s=3600)
        self.assertEqual(len(review['recordings']), 10)
        expected = {'cpu_profile': 120, 'off_cpu': 120, 'slow_fs_ops': 120, 'syscalls': 30}
        self.assertEqual({v['catalog_id']: v['seconds'] for v in review['recordings']},
                         {ident: expected.get(ident, 600) for ident in ids})
        self.assertEqual(review['memory']['needed_bytes'], 640 << 20)
        view = self.finish(self.start(review))
        self.assertEqual([item['state'] for item in view['items']], ['done'] * 10)
        self.assertEqual(len(list(self.store.audit_records())), 1)

    def test_no_btf_cpu_ends_on_timer_without_a_stop_probe(self):
        self.ebpf['bpftrace']['version'] = '0.26.0'
        self.ebpf['btf'] = False
        review = self.planned()
        self.assertIsNone(review['stop_command'])
        self.assertFalse(review['recordings'][0]['early_stop'])
        self.assertNotIn('sys_enter_kill', review['recordings'][0]['program'])
        self.trace_release.clear()
        started = self.start(review)
        self.assertTrue(self.spawned.wait(5))
        view = self.stop(started)
        self.assertEqual(view['stop']['signal'], 'not_needed')
        self.assertIn('cannot stop early', view['stop']['message'])
        self.assertIsNotNone(view['stop']['ends_by'])
        self.assertFalse(self.stop_commands)
        self.trace_release.set()
        self.assertEqual(self.finish(started)['state'], 'done')

    def test_host_key_rechecked_before_every_spawn(self):
        def change(index, args):
            if index == 1:
                # A trust-file change is checked against the review snapshot.
                self.kh_path.write_text(self.kh_line + '\n')
        self.before_trace = change
        view = self.finish(self.start(self.planned(ids=('cpu_profile', 'off_cpu'))))
        self.assertEqual(len(self.trace_commands), 1)
        self.assertEqual(view['items'][1]['state'], 'failed')
        self.assertIn('host key', view['items'][1]['message'])

    def test_link_revision_rechecked_before_every_spawn(self):
        def change(index, args):
            if index == 1:
                current = self.store.remote_access_get('p1')
                self.store.remote_access_save('p1', {'ssh_connection_id': self.ssh['id'], 'unit': 'mariadb.service'}, current['revision'])
        self.before_trace = change
        view = self.finish(self.start(self.planned(ids=('cpu_profile', 'off_cpu'))))
        self.assertEqual(len(self.trace_commands), 1)
        self.assertEqual(view['items'][1]['state'], 'failed')
        self.assertIn('link changed', view['items'][1]['message'])

    def test_ssh_record_rechecked_before_every_spawn(self):
        def change(index, args):
            if index == 1:
                ssh_connections.save(self.store, {'connection': {
                    'id': self.ssh['id'], 'name': 'Changed SSH settings', 'host': self.ssh['host'],
                    'port': self.ssh['port'], 'user': self.ssh['user'], 'auth': 'password'}})
        self.before_trace = change
        view = self.finish(self.start(self.planned(ids=('cpu_profile', 'off_cpu'))))
        self.assertEqual(len(self.trace_commands), 1)
        self.assertEqual(view['items'][1]['state'], 'failed')
        self.assertIn('SSH connection changed', view['items'][1]['message'])

    def test_lease_rechecked_and_never_extended_for_later_spawns(self):
        rows = []
        def change(index, args):
            if index == 1:
                row = list(self.store.audit_records())[0]
                rows.append(row)
                self.store.audit_complete(row['id'], {'status': 'unknown', 'outcome': 'external change'})
        self.before_trace = change
        view = self.finish(self.start(self.planned(ids=('cpu_profile', 'off_cpu'))))
        self.assertEqual(len(self.trace_commands), 1)
        self.assertEqual(view['items'][1]['state'], 'failed')
        self.assertIn('lease expired', view['items'][1]['message'])
        final = list(self.store.audit_records())[0]
        self.assertEqual(final['target']['spawned_at'], rows[0]['target']['spawned_at'])

    def test_program_rechecked_between_spawns(self):
        jobs = []
        execute = remote_trace._execute
        def intercept(workspace, job, audit):
            jobs.append(job)
            execute(workspace, job, audit)
        def change(index, args):
            if index == 1:
                jobs[0]['pre']['programs']['off_cpu'] += '\nsystem("id");'
        self.before_trace = change
        with mock.patch.object(remote_trace, '_execute', side_effect=intercept):
            view = self.finish(self.start(self.planned(ids=('cpu_profile', 'off_cpu'))))
        self.assertEqual(len(self.trace_commands), 1)
        self.assertEqual(view['items'][1]['state'], 'failed')
        self.assertIn('reviewed program changed', view['items'][1]['message'])

    def test_tampered_stop_number_is_never_sent(self):
        self.trace_release.clear()
        started = self.start()
        self.assertTrue(self.spawned.wait(5))
        self.job(started)['pre']['details']['stop_number'] += 1
        view = self.stop(started)
        self.assertEqual(view['stop']['signal'], 'failed')
        self.assertFalse(self.stop_commands)
        self.trace_release.set()
        self.finish(started)

    def test_parser_failure_keeps_confirmed_exit_and_other_results(self):
        def parse(ident, *args, **kwargs):
            if ident == 'off_cpu':
                raise ValueError('bad output ssh-secret-value-99')
            return {'kind': 'stacks', 'stacks': []}
        self.catalog.parse.side_effect = parse
        view = self.finish(self.start(self.planned(ids=('cpu_profile', 'off_cpu'))))
        self.assertEqual(view['state'], 'done')
        self.assertEqual(view['items'][1]['state'], 'failed')
        self.assertNotIn('ssh-secret-value-99', view['items'][1]['message'])
        self.assertFalse(remote_trace._BUSY)
        self.assertFalse(list(remote_actions._host_claim_rows(self.workspace)))

    def test_truncated_transport_retains_host_claim(self):
        self.trace_result = lambda index: {'exit_code': 0, 'outcome': 'unknown', 'output': '{}', 'truncated': True}
        view = self.finish(self.start())
        self.assertEqual(view['state'], 'failed')
        self.assertIn('limit', view['items'][0]['message'])
        self.catalog.parse.assert_not_called()
        self.assertTrue(remote_trace._BUSY)
        self.assertEqual(list(self.store.audit_records())[0]['status'], 'unknown')

    def test_sftp_open_failure_releases_unspawned_reservations(self):
        review = self.planned(sections=('cpu',))
        self.pinned_opener.side_effect = OSError('ssh-secret-value-99 sign-in failed')
        view = self.finish(self.start(review))
        self.assertEqual(view['state'], 'failed')
        self.assertEqual(view['ended_by'], 'error')
        self.assertEqual(view['os']['state'], 'failed')
        self.assertNotIn('ssh-secret-value-99', json.dumps(view))
        self.assertFalse(remote_trace._BUSY)
        self.assertFalse(remote_trace._CONNECTION_BUSY)
        self.assertEqual(list(self.store.audit_records())[0]['status'], 'refused')

    def test_one_context_for_all_recordings(self):
        self.context_reader.side_effect = [{'snapshot': True, 't': 10, 'at': 'first'}, {'snapshot': True, 't': 14.5, 'at': 'second'}]
        with mock.patch.object(remote_trace, '_context_compare', return_value={'top': {'statements': []}}) as compare:
            view = self.finish(self.start(self.planned(ids=('cpu_profile', 'off_cpu', 'fsync_by_file'))))
        self.assertEqual(self.context_reader.call_count, 2)
        compare.assert_called_once()
        self.assertEqual(compare.call_args.args[2], 4.5)
        self.assertEqual(view['context'], {'top': {'statements': []}, 'started_at': 'first', 'ended_at': 'second'})

    def test_os_save_load_and_dynamic_point_names_are_redacted(self):
        def compare(first, second, **unused):
            return dict(self.compare(first, second),
                        disks=[{'device': 'ssh-secret-value-99', 'partition': None, 'util_pct': 20}],
                        threads_by_name=[{'name': 'db-secret-value-42', 'cpu_pct': 4}])
        self.metrics.compare.side_effect = compare
        with self.quick_samples():
            started = self.start(self.planned(ids=(), sections=('disks', 'threads')))
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1)
            self.stop(started)
            view = self.finish(started)
        self.assertNotIn('ssh-secret-value-99', json.dumps(view))
        self.assertNotIn('db-secret-value-42', json.dumps(view))
        remote_trace.save({'collection_id': started['collection_id']}, self.workspace)
        self.workspace.remote_traces['jobs'].pop(started['collection_id'])
        self.assertEqual(self.get(started)['os']['points'], view['os']['points'])

    def test_delete_and_save_refuse_an_active_collection(self):
        self.trace_release.clear()
        started = self.start()
        self.assertTrue(self.spawned.wait(5))
        for handler in (remote_trace.save, remote_trace.delete):
            with self.assertRaises(remote_actions.RemoteActionRefusal):
                handler({'collection_id': started['collection_id']}, self.workspace)
        self.stop(started)
        self.finish(started)

    def test_read_routes_reject_negative_offsets_unknown_items_and_injected_fields(self):
        started = self.start()
        self.finish(started)
        key = started['collection_id']
        for after in (-1, True, '0'):
            with self.assertRaises(remote_actions.RemoteActionRefusal):
                remote_trace.get({'collection_id': key, 'after': after}, self.workspace)
        with self.assertRaises(remote_actions.RemoteActionRefusal):
            remote_trace.result({'collection_id': key, 'catalog_id': 'off_cpu'}, self.workspace)
        with self.assertRaises(remote_actions.RemoteActionRefusal):
            remote_trace.stop({'collection_id': key, 'stop_number': 123}, self.workspace)

    def test_saved_symlink_and_extra_fields_are_rejected(self):
        started = self.start()
        self.finish(started)
        key = started['collection_id']
        path = remote_trace._save_path(self.workspace, key)
        target = path.parent / 'outside.json'
        target.write_text('{}')
        path.symlink_to(target)
        with self.assertRaises(FileExistsError):
            remote_trace.save({'collection_id': key}, self.workspace)
        self.assertEqual(target.read_text(), '{}')
        path.rename(path.with_suffix('.symlink'))
        remote_trace.save({'collection_id': key}, self.workspace)
        value = json.loads(path.read_text())
        value['collection']['program'] = 'arbitrary text'
        path.write_text(json.dumps(value))
        self.workspace.remote_traces['jobs'].pop(key)
        with self.assertRaises(ValueError):
            self.get(started)

    def test_os_only_survives_optional_readiness_failure_but_requires_proof(self):
        self.metrics.readiness.side_effect = ValueError('bpftrace check failed ssh-secret-value-99')
        review = self.planned(ids=(), sections=('cpu',))
        started = self.start(review)
        self.wait_for(lambda: self.get(started)['os']['state'] == 'sampling')
        self.stop(started)
        self.assertEqual(self.finish(started)['state'], 'done')
        self.default_sql['main_pid'] = [['999']]
        with self.assertRaises(remote_actions.RemoteActionRefusal) as caught:
            self.planned(ids=(), sections=('cpu',))
        self.assertEqual(caught.exception.code, 'unproved')

    def test_os_late_sample_counts_once_and_does_not_catch_up(self):
        started_at = time.monotonic()
        def slow(number):
            if number == 1:
                # The real minimum interval is two seconds. Exercise its
                # actual scheduler rather than changing public interval input.
                threading.Event().wait(2.05)
        self.sample_hook = slow
        started = self.start(self.planned(ids=(), sections=('cpu',)))
        self.wait_for(lambda: self.get(started)['os']['late_samples'] == 1)
        self.stop(started)
        view = self.finish(started)
        self.assertGreaterEqual(time.monotonic() - started_at, 2)
        self.assertEqual(view['os']['late_samples'], 1)
        self.assertLessEqual(self.sample_calls, 2)

    def test_http_collection_lifecycle_and_authenticated_new_routes(self):
        import test_ui_host_api
        from myflames import ui
        post = lambda path, body, headers=None: test_ui_host_api.HostApiTests.post(self, path, body, headers)
        prefix = '/api/remote/trace/'
        status, plan = post(prefix + 'plan', {'connection': self._conn_dict(), 'os': [],
            'recordings': [{'catalog_id': 'cpu_profile', 'options': {}}], 'limit_s': 10, 'interval_s': 2})
        self.assertEqual(status, 200, plan)
        status, started = post(prefix + 'run', {'token': plan['token']})
        self.assertEqual(status, 200, started)
        self.finish(started)
        key = started['collection_id']
        for operation, payload in (('get', {'collection_id': key, 'after': 0}),
                                   ('result', {'collection_id': key, 'catalog_id': 'cpu_profile'}),
                                   ('stop', {'collection_id': key}), ('save', {'collection_id': key})):
            self.assertEqual(post(prefix + operation, payload)[0], 200)
            for headers in ({'Origin': 'https://attacker.invalid'}, {'Cookie': None}, {'X-Myflames-Token': None}):
                self.assertEqual(post(prefix + operation, payload, headers)[0], 403)
        self.assertEqual(post(prefix + 'run', {'token': plan['token']})[0], 400)
        self.assertEqual(post(prefix + 'delete', {'collection_id': key})[0], 200)
        self.assertEqual(post(prefix + 'stop', {'collection_id': key})[0], 400)
        self.assertIn(prefix + 'run', ui._WRITE_PATHS)
        self.assertIn(prefix + 'stop', ui._SQL_OUTCOME_PATHS)
        self.assertNotIn(prefix + 'cancel', ui._REMOTE_TRACE_PATHS)

    def test_new_plan_texts_and_item_failure_redact_known_secrets(self):
        message = 'ssh-secret-value-99 db-secret-value-42'
        entries = self.catalog.entries
        def catalog(*args):
            values = entries(*args)
            for entry in values:
                entry['title'] = message
            return values
        self.catalog.entries = catalog
        self.ebpf['bpftrace']['version'] = '0.17.0'
        self.ebpf['sudo'].update(env_keep='missing', defaults_line=message)
        review = self.planned(ids=('run_queue_latency',))
        self.assertEqual(review['recordings'][0]['title'], '[redacted] [redacted]')
        self.assertNotIn('ssh-secret-value-99', review['recordings'][0]['note'])
        self.assertNotIn('db-secret-value-42', review['recordings'][0]['note'])
        self.trace_result = lambda index: {'exit_code': 2, 'outcome': 'error', 'output': '{}', 'reason': message}
        self.catalog.parse.return_value = {'error': message}
        view = self.finish(self.start(review))
        self.assertEqual(view['items'][0]['message'], '[redacted] [redacted]')

    def test_arch_is_bound_and_passed_to_each_parser(self):
        self.ebpf['arch'] = 'aarch64'
        review = self.planned(ids=('cpu_profile', 'syscalls'))
        pre = self.workspace.remote_traces['plans'][review['token']]
        self.assertEqual(pre['details']['arch'], 'aarch64')
        self.finish(self.start(review))
        self.assertEqual(len(self.catalog.parse.call_args_list), 2)
        self.assertTrue(all(call.kwargs['arch'] == 'aarch64' for call in self.catalog.parse.call_args_list))

    def test_two_host_capacity_refuses_before_audit_or_spawn(self):
        review = self.planned()
        with remote_trace._LOCK:
            for port in (23, 24):
                remote_trace._BUSY[('other.example', port)] = {
                    'active': True, 'until': time.monotonic() + 60, 'wall_until': time.time() + 60,
                    'fingerprint': None, 'host_key_claims': []}
        with self.assertRaises(remote_actions.RemoteActionRefusal) as caught:
            self.start(review)
        self.assertEqual(caught.exception.code, 'busy')
        self.assertFalse(self.trace_commands)
        self.assertFalse(list(self.store.audit_records()))

    def test_timer_start_failure_finishes_and_keeps_uncertain_host_claim(self):
        review = self.planned()
        with mock.patch.object(threading.Timer, 'start', side_effect=RuntimeError('No timer thread available.')):
            view = self.finish(self.start(review))
        self.assertEqual(view['state'], 'failed')
        self.assertEqual(view['items'][0]['state'], 'failed')
        self.assertFalse(remote_trace._CONNECTION_BUSY)
        self.assertTrue(remote_trace._BUSY)

    def test_optional_host_diagnostics_failure_preserves_os_result(self):
        self.rules.host_family.side_effect = ValueError('No diagnostic available.')
        with self.quick_samples():
            started = self.start(self.planned(ids=(), sections=('cpu',)))
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1)
            self.stop(started)
            view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual(view['os']['state'], 'failed')
        self.assertIsNotNone(view['os']['report'])
        self.assertTrue(view['os']['points'])

    def test_lost_first_stop_repeats_until_exit_and_failed_repeat_after_sent_keeps_sent(self):
        self.assertEqual(remote_trace.STOP_REPEAT_DELAYS_S, (1, 2, 3, 5, 8, 13, 21, 34, 60))
        self.trace_release.clear()
        started_holder = []
        second_failed = threading.Event()
        def hook(number, argv, kwargs, timeout):
            if number == 1:
                # Signal confirmed over SSH, but bpftrace had not attached probes yet.
                return {'exit_code': 1, 'outcome': 'error', 'reason': None}
            if number == 2:
                second_failed.set()
                return {'exit_code': 255, 'outcome': 'unknown', 'reason': 'Transient SSH failure.'}
            self.trace_release.set()
            self.assertTrue(self.job(started_holder[0])['runners'][0]['exited'].wait(5))
            return {'exit_code': 1, 'outcome': 'error', 'reason': None}
        self.stop_hook = hook
        with mock.patch.object(remote_trace, 'STOP_REPEAT_DELAYS_S', (.01, .01, .01)):
            started = self.start()
            started_holder.append(started)
            self.assertTrue(self.spawned.wait(5))
            first_view = self.stop(started)
            self.assertEqual(first_view['stop']['signal'], 'sent')
            self.assertTrue(second_failed.wait(5))
            view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual(view['stop']['signal'], 'sent')
        self.assertIsNone(view['stop']['message'])
        self.assertEqual(len(self.stop_commands), 3)

    def test_failed_first_stop_retries_on_schedule_and_turns_sent(self):
        self.trace_release.clear()
        started_holder = []
        def hook(number, argv, kwargs, timeout):
            if number == 1:
                return {'exit_code': 255, 'outcome': 'unknown', 'reason': 'SSH lost.'}
            self.trace_release.set()
            self.assertTrue(self.job(started_holder[0])['runners'][0]['exited'].wait(5))
            return {'exit_code': 1, 'outcome': 'error', 'reason': None}
        self.stop_hook = hook
        with mock.patch.object(remote_trace, 'STOP_REPEAT_DELAYS_S', (.01, .01)):
            started = self.start()
            started_holder.append(started)
            self.assertTrue(self.spawned.wait(5))
            first_view = self.stop(started)
            self.assertEqual(first_view['stop']['signal'], 'failed')
            view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual(view['stop']['signal'], 'sent')
        self.assertIsNone(view['stop']['message'])
        self.assertEqual(len(self.stop_commands), 2)

    def test_no_stop_repeat_after_exit_or_shutdown_and_repeat_rechecks_target(self):
        # 1. No repeat after all runners exited.
        self.trace_release.clear()
        started_holder = []
        def exit_first(number, argv, kwargs, timeout):
            self.trace_release.set()
            self.assertTrue(self.job(started_holder[0])['runners'][0]['exited'].wait(5))
            return {'exit_code': 1, 'outcome': 'error', 'reason': None}
        self.stop_hook = exit_first
        with mock.patch.object(remote_trace, 'STOP_REPEAT_DELAYS_S', (0, 0)):
            started = self.start()
            started_holder.append(started)
            self.assertTrue(self.spawned.wait(5))
            self.stop(started)
            view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual(len(self.stop_commands), 1)

        # 2. Repeat re-verifies target/material before SSH and refuses changed host key.
        self.stop_commands.clear()
        self.spawned.clear()
        self.trace_release.clear()
        refused = threading.Event()
        current_fn = remote_trace._current
        def spy_current(workspace, target):
            try:
                return current_fn(workspace, target)
            except remote_actions.RemoteActionRefusal as exc:
                if exc.code == 'host_key_changed':
                    refused.set()
                raise

        def sent_then_key_changes(number, argv, kwargs, timeout):
            self.kh_path.write_text(self.kh_line + '\n')
            return {'exit_code': 1, 'outcome': 'error', 'reason': None}

        self.stop_hook = sent_then_key_changes
        with mock.patch.object(remote_trace, 'STOP_REPEAT_DELAYS_S', (.01, .01)), \
                mock.patch.object(remote_trace, '_current', side_effect=spy_current):
            started = self.start()
            self.assertTrue(self.spawned.wait(5))
            self.stop(started)
            self.assertTrue(refused.wait(5))
            self.trace_release.set()
            view = self.finish(started)
        self.assertEqual(len(self.stop_commands), 1)
        self.assertEqual(view['stop']['signal'], 'sent')
        self.assertIsNone(view['stop']['message'])

        # 3. No repeat after shutdown even with zero repeat delay.
        self.kh_path.write_text(self.kh_line)
        self.stop_commands.clear()
        self.spawned.clear()
        self.trace_release.clear()
        self.stop_hook = None
        self.stop_results = [{'exit_code': 255, 'outcome': 'unknown', 'reason': 'SSH lost.'}]
        with mock.patch.object(remote_trace, 'STOP_REPEAT_DELAYS_S', (0, 0)):
            started = self.start()
            self.assertTrue(self.spawned.wait(5))
            remote_trace.shutdown(self.workspace)
            view = self.finish(started)
        self.assertEqual(view['ended_by'], 'closed')
        self.assertEqual(len(self.stop_commands), 1)
        self.assertEqual(self.stop_commands[0][2], remote_trace.SHUTDOWN_STOP_TIMEOUT_S)

    def test_stop_click_during_a_repeat_shares_it_and_later_clicks_send_at_once(self):
        for first_result in ({'exit_code': 255, 'outcome': 'unknown', 'reason': 'SSH lost.'},
                             {'exit_code': 1, 'outcome': 'error', 'reason': None}):
            with self.subTest(first_result=first_result):
                self.stop_commands.clear()
                self.spawned.clear()
                self.trace_release.clear()
                in_repeat, release_repeat = threading.Event(), threading.Event()
                lock = threading.Lock()
                in_flight = [0]
                max_in_flight = [0]
                def hook(number, argv, kwargs, timeout):
                    with lock:
                        in_flight[0] += 1
                        max_in_flight[0] = max(max_in_flight[0], in_flight[0])
                    try:
                        if number == 1:
                            return first_result
                        if number == 2:
                            in_repeat.set()
                            self.assertTrue(release_repeat.wait(5))
                            return {'exit_code': 255, 'outcome': 'unknown', 'reason': 'Repeat failed.'}
                        return {'exit_code': 1, 'outcome': 'error', 'reason': None}
                    finally:
                        with lock:
                            in_flight[0] -= 1
                self.stop_hook = hook
                # The second scheduled delay is 60 s: only a click after the repeat ended can send #3 now.
                with mock.patch.object(remote_trace, 'STOP_REPEAT_DELAYS_S', (.01, 60)):
                    started = self.start()
                    self.assertTrue(self.spawned.wait(5))
                    self.stop(started)
                    self.assertTrue(in_repeat.wait(5))
                    clicked = self.stop(started)
                    self.assertEqual(clicked['state'], 'stopping')
                    self.assertEqual(max_in_flight[0], 1)
                    release_repeat.set()
                    job = self.job(started)
                    self.assertTrue(job['signal_lock'].acquire(True, 5), 'the repeat ends')
                    job['signal_lock'].release()
                    self.assertEqual(len(self.stop_commands), 2, 'a click during a send adds none')
                    self.assertEqual(self.stop(started)['stop']['signal'], 'sent')
                    self.trace_release.set()
                    view = self.finish(started)
                self.assertEqual(view['state'], 'done')
                self.assertEqual(view['stop']['signal'], 'sent')
                self.assertEqual(len(self.stop_commands), 3)
                self.assertEqual(max_in_flight[0], 1)

    def test_closing_waits_for_a_send_in_flight_then_sends_its_own(self):
        self.trace_release.clear()
        in_flight, release = threading.Event(), threading.Event()

        def hook(number, argv, kwargs, timeout):
            if number == 1:
                in_flight.set()
                self.assertTrue(release.wait(5))
                return {'exit_code': 255, 'outcome': 'unknown', 'reason': 'SSH lost.'}
            self.trace_release.set()
            return {'exit_code': 1, 'outcome': 'error', 'reason': None}
        self.stop_hook = hook
        with mock.patch.object(remote_trace, 'STOP_REPEAT_DELAYS_S', (60,)):
            started = self.start()
            self.assertTrue(self.spawned.wait(5))
            click = threading.Thread(target=self.stop, args=(started,))
            click.start()
            self.assertTrue(in_flight.wait(5))
            closing = threading.Thread(target=remote_trace.shutdown, args=(self.workspace,))
            closing.start()
            release.set()
            click.join(5)
            closing.join(10)
            self.finish(started)
        self.assertEqual([cmd[2] for cmd in self.stop_commands],
                         [remote_trace.STOP_TIMEOUT_S, remote_trace.SHUTDOWN_STOP_TIMEOUT_S])

    def test_stop_timeouts_for_user_repeat_limit_and_shutdown(self):
        # User stop and coordinator repeat both use 15 s.
        self.trace_release.clear()
        started_holder = []
        def hook(number, argv, kwargs, timeout):
            if number == 1:
                return {'exit_code': 1, 'outcome': 'error', 'reason': None}
            self.trace_release.set()
            self.assertTrue(self.job(started_holder[0])['runners'][0]['exited'].wait(5))
            return {'exit_code': 1, 'outcome': 'error', 'reason': None}
        self.stop_hook = hook
        with mock.patch.object(remote_trace, 'STOP_REPEAT_DELAYS_S', (.01, .01)):
            started = self.start()
            started_holder.append(started)
            self.assertTrue(self.spawned.wait(5))
            self.stop(started)
            self.finish(started)
        self.assertEqual([cmd[2] for cmd in self.stop_commands], [15, 15])

        # Limit timer stop uses 15 s.
        self.stop_commands.clear()
        self.spawned.clear()
        self.trace_release.clear()
        self.stop_hook = None
        started = self.start()
        self.assertTrue(self.spawned.wait(5))
        timer = self.job(started)['timer']
        timer.function(*timer.args, **timer.kwargs)
        self.finish(started)
        self.assertEqual([cmd[2] for cmd in self.stop_commands], [15])

        # Shutdown keeps 3 s.
        self.stop_commands.clear()
        self.spawned.clear()
        self.trace_release.clear()
        started = self.start()
        self.assertTrue(self.spawned.wait(5))
        remote_trace.shutdown(self.workspace)
        self.finish(started)
        self.assertEqual([cmd[2] for cmd in self.stop_commands], [3])

    def test_first_os_sample_precedes_first_spawn_and_sql_baseline_follows_sample(self):
        events = []
        orig_sample = self.sample
        def record_sample(remote, pid, paths=None, sections=None, **unused):
            events.append('host_sample_%d' % (self.sample_calls + 1))
            return orig_sample(remote, pid, paths=paths, sections=sections, **unused)
        self.metrics.take_sample.side_effect = record_sample
        self.patch(mock.patch.object(remote_trace, '_sql_variables', side_effect=lambda conn: (events.append('sql_vars'), {})[1]))
        self.patch(mock.patch.object(health, 'take_sample', side_effect=lambda conn: (events.append('health_sample'), {'t': time.time(), 'status': {}})[1]))
        self.before_trace = lambda index, args: events.append('spawn_%d' % index)
        with self.quick_samples():
            started = self.start(self.planned(ids=('cpu_profile', 'off_cpu'), sections=('cpu',)))
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1 and len(self.trace_commands) == 2)
            self.stop(started)
            view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertLess(events.index('host_sample_1'), events.index('spawn_0'))
        self.assertLess(events.index('host_sample_1'), events.index('sql_vars'))
        self.assertLess(events.index('host_sample_1'), events.index('health_sample'))

    def test_slow_context_delays_neither_first_spawn_nor_os_points(self):
        context_entered, release_context = threading.Event(), threading.Event()
        connections = []
        original = remote_trace._check_process
        def check(workspace, job, remote, conn, **kwargs):
            result = original(workspace, job, remote, conn, **kwargs)
            if not connections:
                self.assertEqual(threading.current_thread().name, 'host-collection')
                connections.append(conn)
            return result
        def slow_context(conn):
            self.assertTrue(connections, 'SQL warm-up must finish before context starts')
            self.assertIs(conn, connections[0])
            context_entered.set()
            self.assertTrue(release_context.wait(5))
            return {'t': 10}
        self.context_reader.side_effect = slow_context
        self.trace_release.clear()
        with mock.patch.object(remote_trace, '_check_process', side_effect=check), self.quick_samples():
            started = self.start(self.planned(sections=('cpu',)))
            try:
                self.assertTrue(context_entered.wait(5))
                self.assertTrue(self.spawned.wait(5))
                self.wait_for(lambda: self.get(started)['os']['next'] >= 2)
                self.assertFalse(release_context.is_set())
                self.assertNotIn('io_lock', self.job(started))
                self.stop(started)
            finally:
                release_context.set()
                view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual(self.context_reader.call_count, 1)
        self.assertEqual(view['context']['state'], 'unavailable')
        self.assertIn('before the first SQL context sample completed', view['context']['reason'])

    def test_proof_overlaps_first_os_sample_and_spawn_waits_for_sample(self):
        warm, in_proof, in_os = threading.Event(), threading.Event(), threading.Event()
        release_proof, release_os = threading.Event(), threading.Event()
        checks, connections = [], []
        original = remote_trace._check_process
        def check(workspace, job, remote, conn, full=False, cancel=None):
            checks.append((threading.current_thread().name, full))
            connections.append(conn)
            if full:
                self.assertTrue(warm.is_set())
                in_proof.set()
                self.assertTrue(release_proof.wait(5))
            original(workspace, job, remote, conn, full=full, cancel=cancel)
            if not full:
                warm.set()
        def sample(number):
            if number == 1:
                self.assertTrue(warm.is_set())
                in_os.set()
                self.assertTrue(release_os.wait(5))
        self.sample_hook = sample
        self.trace_release.clear()
        with mock.patch.object(remote_trace, '_check_process', side_effect=check):
            started = self.start(self.planned(sections=('cpu',)))
            try:
                self.assertTrue(in_proof.wait(5))
                self.assertTrue(in_os.wait(5))
                self.assertFalse(self.trace_commands)
                release_proof.set()
                self.wait_for(lambda: self.job(started)['full_proved'])
                self.assertFalse(self.trace_commands)
                release_os.set()
                self.assertTrue(self.spawned.wait(5))
                # Initial light check replaces only the first leading check.
                self.assertEqual(checks[:3], [('host-collection', False),
                                              ('collection-starter', True), ('host-collection', False)])
                self.assertTrue(all(conn is connections[0] for conn in connections))
                self.stop(started)
            finally:
                release_proof.set()
                release_os.set()
                self.trace_release.set()
                self.finish(started)
        self.assertEqual(sum(full for _, full in checks), 1)

    def test_slow_os_sample_does_not_delay_second_spawn(self):
        in_os, release_os = threading.Event(), threading.Event()
        def sample(number):
            if number == 2:
                in_os.set()
                self.assertTrue(release_os.wait(5))
        def before(index, args):
            if index == 1:
                self.assertTrue(in_os.wait(5))
        self.sample_hook, self.before_trace = sample, before
        self.trace_release.clear()
        with self.quick_samples():
            started = self.start(self.planned(ids=('cpu_profile', 'off_cpu'), sections=('cpu',)))
            try:
                self.assertTrue(in_os.wait(5))
                self.wait_for(lambda: len(self.trace_commands) == 2)
                self.assertFalse(release_os.is_set())
                self.stop(started)
            finally:
                release_os.set()
                self.trace_release.set()
                view = self.finish(started)
        self.assertEqual([item['state'] for item in view['items']], ['done', 'done'])

    def test_failed_full_proof_refuses_all_recordings_but_os_keeps_sampling(self):
        original = remote_trace._check_process
        def check(*args, **kwargs):
            if kwargs.get('full'):
                raise ValueError('Full proof unavailable ssh-secret-value-99')
            return original(*args, **kwargs)
        with mock.patch.object(remote_trace, '_check_process', side_effect=check), self.quick_samples():
            started = self.start(self.planned(ids=('cpu_profile', 'off_cpu'), sections=('cpu',)))
            self.wait_for(lambda: self.get(started)['os']['next'] >= 2)
            self.stop(started)
            view = self.finish(started)
        self.assertEqual([item['state'] for item in view['items']], ['failed', 'failed'])
        self.assertTrue(all('Full proof unavailable' in item['message'] for item in view['items']))
        self.assertNotIn('ssh-secret-value-99', json.dumps(view))
        self.assertFalse(self.trace_commands)
        self.assertEqual(view['os']['state'], 'done')
        self.assertEqual(list(self.store.audit_records())[0]['status'], 'refused')

    def test_changed_full_proof_refuses_every_recording(self):
        review = self.planned(ids=('cpu_profile', 'off_cpu'))
        with mock.patch.object(remote_trace, '_same_proof', return_value=False) as same:
            view = self.finish(self.start(review))
        same.assert_called_once()
        self.assertFalse(self.trace_commands)
        self.assertEqual([item['state'] for item in view['items']], ['failed', 'failed'])
        self.assertTrue(all('identity changed' in item['message'] for item in view['items']))

    def test_process_changed_right_after_the_full_proof_refuses_the_first_spawn(self):
        def change(index, args):
            self.default_sql['main_pid'] = [['999']]
        self.before_trace = change
        with mock.patch.object(remote_trace, '_check_process', side_effect=remote_trace._check_process) as checks:
            view = self.finish(self.start())
        self.assertFalse(self.trace_commands)
        self.assertEqual(view['items'][0]['state'], 'failed')
        self.assertIn('identity changed', view['items'][0]['message'])
        self.assertEqual([bool(c.kwargs.get('full')) for c in checks.call_args_list], [False, True, False])

    def test_first_os_trailing_check_refuses_restart_after_fresh_proof(self):
        proved = threading.Event()
        original = remote_trace._check_process
        def check(*args, **kwargs):
            result = original(*args, **kwargs)
            if kwargs.get('full'):
                proved.set()
            return result
        def sample(number):
            self.assertTrue(proved.wait(5))
            self.proc_start += 1
        self.sample_hook = sample
        with mock.patch.object(remote_trace, '_check_process', side_effect=check):
            view = self.finish(self.start(self.planned(sections=('cpu',))))
        self.assertFalse(self.trace_commands)
        self.assertEqual(view['os']['state'], 'failed')
        self.assertEqual(view['items'][0]['state'], 'failed')
        self.assertIn('identity changed', view['items'][0]['message'])
        self.assertEqual(self.sample_calls, 1)

    def test_stop_during_context_baseline_waits_only_for_inflight_statement(self):
        inflight, release_statement, baseline_left = threading.Event(), threading.Event(), threading.Event()
        attempts, scopes = [], []
        def context(conn):
            scopes.append(read_cancel.current())
            try:
                read_cancel.current_guard()()
                attempts.append('first statement')
                inflight.set()
                self.assertTrue(release_statement.wait(5))
                # An ordinary Stop does not cancel the statement in flight.
                read_cancel.check()
                read_cancel.current_guard()()
                attempts.append('second statement')
                return {'t': 10}
            finally:
                baseline_left.set()
        self.context_reader.side_effect = context
        self.trace_release.clear()
        started = self.start()
        try:
            self.assertTrue(inflight.wait(5))
            self.assertTrue(self.spawned.wait(5))
            self.stop(started)
            self.assertFalse(baseline_left.is_set())
            self.assertFalse(self.job(started)['event'].is_set())
        finally:
            release_statement.set()
            view = self.finish(started)
        self.assertTrue(baseline_left.is_set())
        self.assertEqual(attempts, ['first statement'])
        self.assertEqual(scopes, [self.job(started)['event']])
        self.assertEqual(view['context']['state'], 'unavailable')
        self.assertIn('before the first SQL context sample completed', view['context']['reason'])

    def test_second_context_starts_on_stop_before_recording_exit(self):
        baseline, second = threading.Event(), threading.Event()
        scopes = []
        execute = remote_trace._execute
        def observe_baseline(workspace, job, audit):
            wait = job['context_wake'].wait
            def wait_after_baseline(timeout):
                # This wait starts after the whole baseline, including its
                # final cancellation check, has completed.
                baseline.set()
                return wait(timeout)
            job['context_wake'].wait = wait_after_baseline
            execute(workspace, job, audit)
        def context(conn):
            scopes.append((read_cancel.current(), read_cancel.current_guard()))
            if len(scopes) == 1:
                return {'t': 10, 'at': '2026-01-01T00:00:10+00:00'}
            second.set()
            return {'t': 17, 'at': '2026-01-01T00:00:17+00:00'}
        self.context_reader.side_effect = context
        self.trace_release.clear()
        self.stop_hook = lambda *args: {'exit_code': 1, 'outcome': 'error'}
        with mock.patch.object(remote_trace, '_context_compare', return_value={'top': {}}) as compare, \
                mock.patch.object(remote_trace, '_execute', side_effect=observe_baseline):
            started = self.start()
            try:
                self.assertTrue(self.spawned.wait(5))
                self.assertTrue(baseline.wait(5))
                self.stop(started)
                self.assertTrue(second.wait(5))
                self.assertFalse(self.job(started)['runners'][0]['exited'].is_set())
            finally:
                self.trace_release.set()
                view = self.finish(started)
        # The view names this window, not the collection's: recordings can end long before it.
        self.assertEqual(view['context'], {'top': {}, 'started_at': '2026-01-01T00:00:10+00:00',
                                           'ended_at': '2026-01-01T00:00:17+00:00'})
        self.assertEqual(compare.call_args.args[2], 7)
        self.assertEqual(scopes[1], (self.job(started)['event'], None))

    def test_shutdown_cancels_context_and_joins_it_before_sql_closes(self):
        inflight, context_left, sql_closed = threading.Event(), threading.Event(), threading.Event()
        original = remote_trace._sql
        @contextlib.contextmanager
        def sql(*args, **kwargs):
            with original(*args, **kwargs) as conn:
                try:
                    yield conn
                finally:
                    self.assertTrue(context_left.is_set())
                    sql_closed.set()
        def context(conn):
            inflight.set()
            try:
                while not read_cancel.current().wait(.05):
                    pass
                read_cancel.check()
            finally:
                context_left.set()
        review = self.planned()
        self.context_reader.side_effect = context
        self.trace_release.clear()
        with mock.patch.object(remote_trace, '_sql', side_effect=sql):
            started = self.start(review)
            self.assertTrue(inflight.wait(5))
            remote_trace.shutdown(self.workspace)
            view = self.finish(started)
        self.assertTrue(sql_closed.is_set())
        self.assertEqual(view['context']['state'], 'unavailable')

    def test_os_only_starts_no_context_helper(self):
        started = self.start(self.planned(ids=(), sections=('cpu',)))
        self.wait_for(lambda: self.get(started)['os']['state'] == 'sampling')
        self.stop(started)
        view = self.finish(started)
        self.context_reader.assert_not_called()
        self.assertIsNone(self.job(started)['context_worker'])
        self.assertIsNone(view['context'])

    def test_natural_end_context_overlaps_result_parsing(self):
        parsing, release_parse, second = threading.Event(), threading.Event(), threading.Event()
        def context(conn):
            if self.context_reader.call_count == 2:
                second.set()
            return {'t': self.context_reader.call_count * 4, 'at': 'sample %d' % self.context_reader.call_count}
        def parse(*args, **kwargs):
            parsing.set()
            self.assertTrue(release_parse.wait(5))
            return {'kind': 'stacks', 'stacks': []}
        self.context_reader.side_effect, self.catalog.parse.side_effect = context, parse
        with mock.patch.object(remote_trace, '_context_compare', return_value={'top': {}}):
            started = self.start()
            try:
                self.assertTrue(parsing.wait(5))
                self.assertTrue(second.wait(5))
                self.assertFalse(self.job(started)['runners'][0]['done'].is_set())
            finally:
                release_parse.set()
                view = self.finish(started)
        self.assertEqual(view['context'], {'top': {}, 'started_at': 'sample 1', 'ended_at': 'sample 2'})

    def test_sql_baseline_failure_keeps_os_series_without_sql_checks(self):
        from myflames.connector import ConnectorError
        for target_obj, attr in ((remote_trace, '_sql_variables'), (health, 'take_sample')):
            with self.subTest(failed=attr):
                self.rules.host_family.reset_mock()
                with mock.patch.object(target_obj, attr, side_effect=ConnectorError('SQL baseline failed')), self.quick_samples():
                    started = self.start(self.planned(ids=(), sections=('cpu',)))
                    self.wait_for(lambda: self.get(started)['os']['next'] >= 2)
                    self.stop(started)
                    view = self.finish(started)
                self.assertEqual(view['state'], 'done')
                self.assertEqual(view['os']['state'], 'done')
                self.assertGreaterEqual(len(view['os']['points']), 2)
                self.assertIsNotNone(view['os']['report'])
                self.assertIsNone(self.rules.host_family.call_args[0][1])

    def test_os_sampling_continues_while_spawns_are_in_progress(self):
        self.trace_release.clear()
        in_second_spawn, release_second_spawn = threading.Event(), threading.Event()
        def slow_spawn(index, args):
            if index == 1:
                in_second_spawn.set()
                self.assertTrue(release_second_spawn.wait(5))
        self.before_trace = slow_spawn
        with self.quick_samples():
            started = self.start(self.planned(ids=('cpu_profile', 'off_cpu', 'fsync_by_file'), sections=('cpu',)))
            self.assertTrue(in_second_spawn.wait(5))
            # While recording 2 is blocked in starter, OS sampling keeps appending points.
            self.wait_for(lambda: self.get(started)['os']['next'] >= 2)
            self.assertEqual(len(self.trace_commands), 1)
            release_second_spawn.set()
            self.wait_for(lambda: len(self.trace_commands) == 3)
            self.stop(started)
            view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual([item['state'] for item in view['items']], ['done'] * 3)
        self.assertEqual(view['os']['state'], 'done')
        self.assertGreaterEqual(len(view['os']['points']), 2)

    def test_initial_light_check_then_one_full_proof_and_later_light_checks(self):
        # 1. Warm-up light check, one full proof, then a light check before every spawn.
        calls = []
        orig_check = remote_trace._check_process
        def spy_check(*args, **kwargs):
            calls.append(bool(kwargs.get('full', False)))
            return orig_check(*args, **kwargs)
        with mock.patch.object(remote_trace, '_check_process', side_effect=spy_check):
            view = self.finish(self.start(self.planned(ids=('cpu_profile', 'off_cpu', 'fsync_by_file'))))
        self.assertEqual(view['state'], 'done')
        self.assertEqual(calls, [False, True, False, False, False])

        # 2. OS-only uses light check only (no full proof).
        calls.clear()
        with mock.patch.object(remote_trace, '_check_process', side_effect=spy_check), self.quick_samples():
            started = self.start(self.planned(ids=(), sections=('cpu',)))
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1)
            self.stop(started)
            view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertTrue(calls)
        self.assertTrue(all(full is False for full in calls))

        # 3. OS-only refuses immediately when light check fails at start.
        calls.clear()
        self.sample_calls = 0
        review = self.planned(ids=(), sections=('cpu',))
        self.default_sql['main_pid'] = [['999']]
        with mock.patch.object(remote_trace, '_check_process', side_effect=spy_check):
            view = self.finish(self.start(review))
        self.assertEqual(view['state'], 'failed')
        self.assertEqual(view['ended_by'], 'error')
        self.assertEqual(view['os']['state'], 'failed')
        self.assertIn('identity', view['os']['message'])
        self.assertEqual(self.sample_calls, 0)
        self.assertEqual(calls, [False])

    def test_sql_pid_change_between_spawn_1_and_2_refuses_spawn_2(self):
        calls = []
        orig_check = remote_trace._check_process
        def spy_check(*args, **kwargs):
            calls.append(bool(kwargs.get('full', False)))
            return orig_check(*args, **kwargs)
        def change(index, args):
            if index == 1:
                self.default_sql['main_pid'] = [['999']]
        self.before_trace = change
        with mock.patch.object(remote_trace, '_check_process', side_effect=spy_check):
            view = self.finish(self.start(self.planned(ids=('cpu_profile', 'off_cpu'))))
        self.assertEqual(calls, [False, True, False, False])
        self.assertEqual(len(self.trace_commands), 1)
        self.assertEqual([item['state'] for item in view['items']], ['done', 'failed'])
        self.assertIn('identity', view['items'][1]['message'])

    def test_stop_during_starter_ends_starter_at_once(self):
        self.trace_release.clear()
        in_second, release_second = threading.Event(), threading.Event()
        def block_second(index, args):
            if index == 1:
                in_second.set()
                self.assertTrue(release_second.wait(5))
        self.before_trace = block_second
        started = self.start(self.planned(ids=('cpu_profile', 'off_cpu', 'fsync_by_file')))
        self.assertTrue(in_second.wait(5))
        starter = self.job(started)['starter']
        self.assertIsNotNone(starter)
        self.stop(started)
        # Starter exits at once without waiting for runner 2's blocked before_trace.
        starter.join(1)
        self.assertFalse(starter.is_alive())
        self.assertEqual(len(self.job(started)['runners']), 2)
        release_second.set()
        view = self.finish(started)
        self.assertEqual([item['state'] for item in view['items']], ['done', 'cancelled', 'cancelled'])
        self.assertEqual(len(self.trace_commands), 1)

    def test_second_os_sample_comes_after_min_interval_2_then_interval_s(self):
        for interval_s in (2, 10, 30):
            with self.subTest(interval_s=interval_s):
                deltas = []
                orig_sample_os = remote_trace._sample_os
                def record_step(*args):
                    before = time.monotonic()
                    next_at = orig_sample_os(*args)
                    deltas.append(next_at - before)
                    return time.monotonic() + .01
                with mock.patch.object(remote_trace, '_sample_os', side_effect=record_step):
                    started = self.start(self.planned(ids=(), sections=('cpu',), interval_s=interval_s))
                    self.wait_for(lambda: self.get(started)['os']['next'] >= 2)
                    self.stop(started)
                    self.finish(started)
                self.assertGreaterEqual(len(deltas), 3)
                self.assertAlmostEqual(deltas[0], min(interval_s, 2), delta=.2)
                self.assertAlmostEqual(deltas[1], interval_s, delta=.2)
                self.assertAlmostEqual(deltas[2], interval_s, delta=.2)

    def test_stop_before_second_sample_takes_closing_sample_and_appends_point(self):
        steps = []
        cancel_seen = []
        orig_check = remote_trace._check_process
        orig_sample = self.sample
        def spy_check(workspace, job, remote, conn, full=False, cancel=None):
            if job['stop_event'].is_set():
                steps.append('closing_check')
                cancel_seen.append(cancel is job['event'] and read_cancel.current() is job['event'])
            return orig_check(workspace, job, remote, conn, full=full, cancel=cancel)
        def spy_sample(remote, pid, paths=None, sections=None, **unused):
            if self.sample_calls >= 1:
                steps.append('closing_sample')
            return orig_sample(remote, pid, paths=paths, sections=sections, **unused)
        self.metrics.take_sample.side_effect = spy_sample
        with mock.patch.object(remote_trace, '_check_process', side_effect=spy_check):
            started = self.start(self.planned(ids=(), sections=('cpu',), interval_s=10))
            self.wait_for(lambda: self.get(started)['os']['state'] == 'sampling')
            self.assertEqual(self.get(started)['os']['next'], 0)
            self.stop(started)
            view = self.finish(started)
        self.assertEqual(self.sample_calls, 2)
        self.assertEqual(steps[:2], ['closing_check', 'closing_sample'])
        self.assertTrue(cancel_seen and all(cancel_seen))
        self.assertEqual(len(view['os']['points']), 1)
        self.assertEqual(view['os']['next'], 1)
        self.assertEqual(view['os']['state'], 'done')
        self.assertEqual(view['state'], 'done')
        first_arg, second_arg = self.metrics.compare.call_args[0][:2]
        self.assertIsNot(first_arg, second_arg)

    def test_closing_sample_failure_restart_and_shutdown_keep_single_sample_report(self):
        # 1. Closing sample SFTP failure keeps the one-sample report.
        def fail_second(number):
            if number == 2:
                raise OSError('SFTP lost during close')
        self.sample_hook = fail_second
        started = self.start(self.planned(ids=(), sections=('cpu',), interval_s=10))
        self.wait_for(lambda: self.get(started)['os']['state'] == 'sampling')
        self.stop(started)
        view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual(view['os']['state'], 'done')
        self.assertEqual(view['os']['points'], [])
        self.assertIsNotNone(view['os']['report'])

        # 2. Process restart before closing sample skips take_sample and SQL checks.
        self.sample_hook = None
        self.sample_calls = 0
        self.rules.host_family.reset_mock()
        started = self.start(self.planned(ids=(), sections=('cpu',), interval_s=10))
        self.wait_for(lambda: self.get(started)['os']['state'] == 'sampling')
        self.proc_start += 1
        self.stop(started)
        view = self.finish(started)
        self.assertEqual(self.sample_calls, 1)
        self.assertEqual(view['os']['points'], [])
        self.assertIsNotNone(view['os']['report'])
        self.assertIsNone(self.rules.host_family.call_args[0][1])

        # 3. Shutdown skips the closing sample (cancellable by job['event']).
        self.sample_calls = 0
        started = self.start(self.planned(ids=(), sections=('cpu',), interval_s=10))
        self.wait_for(lambda: self.get(started)['os']['state'] == 'sampling')
        remote_trace.shutdown(self.workspace)
        view = self.finish(started)
        self.assertEqual(self.sample_calls, 1)
        self.assertEqual(view['ended_by'], 'closed')
        self.assertIsNotNone(view['os']['report'])

    def test_sftp_session_uses_default_packet_timeout_and_stop_cancels_slow_signin(self):
        # 1. Collection SFTP session uses the default 30 s packet timeout, not 2 s.
        started = self.start(self.planned(ids=(), sections=('cpu',)))
        self.wait_for(lambda: self.get(started)['os']['state'] == 'sampling')
        self.stop(started)
        self.finish(started)
        self.assertNotIn('packet_timeout', self.pinned_opener.call_args.kwargs)

        # 2. Stop cancels a slow sign-in at once even with the default 30 s timeout.
        from myflames import sftp
        from test_sftp import PipeServer
        from test_remote_trace import _REAL_SFTP_SESSION
        init_seen = threading.Event()
        peer = PipeServer(stall=True)
        orig_read_exact = peer.read_exact

        def spy_read(stream, size):
            data = orig_read_exact(stream, size)
            if size > 4 and data[:1] == bytes([sftp.INIT]):
                init_seen.set()
            return data

        peer.read_exact = spy_read

        def open_real(**kwargs):
            self.assertNotIn('packet_timeout', kwargs)
            return _REAL_SFTP_SESSION(kwargs['spec'], _process=peer)

        self.pinned_opener.side_effect = open_real
        started2 = self.start(self.planned(ids=(), sections=('cpu',)))
        try:
            self.assertTrue(init_seen.wait(5))
            before = time.monotonic()
            self.stop(started2)
            view = self.finish(started2)
            elapsed = time.monotonic() - before
        finally:
            peer.kill()
            peer.wait(2)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(view['state'], 'failed')
        self.assertEqual(view['ended_by'], 'user')

    def test_os_thread_kinds_per_sample_report_best_effort_and_closing_sample(self):
        # 1. When 'threads' is not ticked, _thread_snapshot is not read.
        with mock.patch.object(remote_trace, '_thread_snapshot') as snap_mock, self.quick_samples():
            started = self.start(self.planned(ids=(), sections=('cpu',)))
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1)
            self.stop(started)
            self.finish(started)
        snap_mock.assert_not_called()

        # 2. When 'threads' is ticked, read one snapshot per sample (beside take_sample,
        # before trailing check, same cancel scope); points and final report use the kinds.
        self.metrics.compare.side_effect = real_metrics.compare
        snapshots = [
            {'threads': {'1001': {'NAME': 'thread/sql/one_connection', 'TYPE': 'FOREGROUND', 'PROCESSLIST_ID': '7'},
                         '1002': {'NAME': 'thread/innodb/io_read_thread', 'TYPE': 'BACKGROUND', 'PROCESSLIST_ID': None}},
             'note': None},
            {'threads': {'1001': {'NAME': 'thread/sql/one_connection', 'TYPE': 'FOREGROUND', 'PROCESSLIST_ID': '7'},
                         '1002': {'NAME': 'thread/innodb/srv_purge_thread', 'TYPE': 'BACKGROUND', 'PROCESSLIST_ID': None}},
             'note': 'latest snapshot note'},
        ]
        events, scopes = [], []
        sample_no = [0]
        base_t = 1700000000.0

        def thread_sample(remote, pid, paths=None, sections=None, **unused):
            sample_no[0] += 1
            n = sample_no[0]
            events.append(('take_sample', n))
            return {
                'schema': real_metrics.SAMPLE_SCHEMA, 'pid': pid, 't': base_t + n * 2.0,
                'sections': list(sections), 'times': {}, 'notes': [], 'unreadable': [],
                'proc': {'starttime': self.proc_start, 'comm': 'mariadbd', 'num_threads': 2},
                'threads': {
                    '1001': {'name': 'mariadbd', 'starttime': 10, 'ticks': n * 40, 'vol': n * 5, 'invol': n, 'majflt': 0},
                    '1002': {'name': 'mariadbd', 'starttime': 10, 'ticks': n * 20, 'vol': n * 2, 'invol': n, 'majflt': 0},
                },
            }

        def read_snap(conn, pid):
            idx = len(scopes)
            events.append(('thread_snapshot', idx + 1))
            scopes.append(read_cancel.current())
            return snapshots[min(idx, len(snapshots) - 1)]

        orig_check = remote_trace._check_process

        def spy_check(workspace, job, remote, conn, full=False, cancel=None):
            if cancel is job['event']:
                events.append(('trailing_check', sample_no[0]))
            return orig_check(workspace, job, remote, conn, full=full, cancel=cancel)

        self.metrics.take_sample.side_effect = thread_sample
        with mock.patch.object(remote_trace, '_thread_snapshot', side_effect=read_snap), \
                mock.patch.object(remote_trace, '_check_process', side_effect=spy_check), \
                self.quick_samples():
            started = self.start(self.planned(ids=(), sections=('threads',)))
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1)
            self.stop(started)
            view = self.finish(started)
        job = self.job(started)
        self.assertEqual(view['os']['state'], 'done')
        self.assertGreaterEqual(len(scopes), 2)
        self.assertTrue(all(sc is job['stop_event'] for sc in scopes))
        # Both reads of a sample end before its trailing _check_process.
        for n in (1, 2):
            self.assertLess(events.index(('take_sample', n)), events.index(('trailing_check', n)))
            self.assertLess(events.index(('thread_snapshot', n)), events.index(('trailing_check', n)))
        point_kinds = set(view['os']['points'][-1]['threads'])
        report_kinds = {row['name'] for row in view['os']['report']['threads_by_name']}
        self.assertEqual(point_kinds, {'connection', 'InnoDB purge'})
        self.assertEqual(report_kinds, point_kinds)
        self.assertEqual(view['os']['report']['thread_kinds_note'], 'latest snapshot note')

        # 3. Best effort: _thread_snapshot errors fall back to OS names without failing sampling.
        sample_no[0] = 0
        with mock.patch.object(remote_trace, '_thread_snapshot', side_effect=RuntimeError('ps failed')), \
                self.quick_samples():
            started = self.start(self.planned(ids=(), sections=('threads',)))
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1)
            self.stop(started)
            view = self.finish(started)
        self.assertEqual(view['os']['state'], 'done')
        self.assertEqual(set(view['os']['points'][-1]['threads']), {'mariadbd'})
        self.assertEqual({row['name'] for row in view['os']['report']['threads_by_name']}, {'mariadbd'})

        # 4. Closing sample after Stop reads a thread snapshot in job['event'] scope.
        sample_no[0] = 0
        events.clear()
        scopes.clear()
        with mock.patch.object(remote_trace, '_thread_snapshot', side_effect=read_snap), \
                mock.patch.object(remote_trace, '_check_process', side_effect=spy_check):
            started = self.start(self.planned(ids=(), sections=('threads',), interval_s=10))
            self.wait_for(lambda: self.get(started)['os']['state'] == 'sampling')
            self.stop(started)
            view = self.finish(started)
        job = self.job(started)
        self.assertEqual(len(scopes), 2)
        self.assertIs(scopes[0], job['stop_event'])
        self.assertIs(scopes[1], job['event'])
        self.assertLess(events.index(('take_sample', 2)), events.index(('trailing_check', 2)))
        self.assertLess(events.index(('thread_snapshot', 2)), events.index(('trailing_check', 2)))
        self.assertEqual(set(view['os']['points'][0]['threads']), {'connection', 'InnoDB purge'})
        self.assertEqual({row['name'] for row in view['os']['report']['threads_by_name']},
                         {'connection', 'InnoDB purge'})

    def test_os_finishes_as_soon_as_sampling_ends_without_delaying_stop_repeats(self):
        # 1. On Stop, _finish_os runs right away (closing sample + SQL cross-checks +
        # readable report) while the recording is still running/resolving, without
        # breaking scheduled Stop repeats or running twice.
        finish_calls = [0]
        orig_finish = remote_trace._finish_os

        def spy_finish(*args, **kwargs):
            finish_calls[0] += 1
            return orig_finish(*args, **kwargs)

        health_calls = [0]

        def spy_health(conn):
            health_calls[0] += 1
            return {'t': time.time(), 'status': {}}

        repeat_sent = threading.Event()

        def stop_hook(number, argv, kwargs, timeout):
            if number >= 2:
                repeat_sent.set()
            return {'exit_code': 1, 'outcome': 'error', 'reason': None}

        self.trace_release.clear()
        self.stop_hook = stop_hook
        with mock.patch.object(remote_trace, '_finish_os', side_effect=spy_finish), \
                mock.patch.object(health, 'take_sample', side_effect=spy_health), \
                mock.patch.object(remote_trace, 'STOP_REPEAT_DELAYS_S', (.02, .02)):
            started = self.start(self.planned(ids=('cpu_profile',), sections=('cpu',), interval_s=10))
            try:
                self.assertTrue(self.spawned.wait(5))
                self.wait_for(lambda: self.get(started)['os']['state'] == 'sampling')
                self.stop(started)
                self.wait_for(lambda: self.get(started)['os']['state'] == 'done')
                mid = self.get(started)
                self.assertFalse(self.job(started)['runners'][0]['exited'].is_set())
                self.assertIsNotNone(mid['os']['report'])
                self.assertEqual(len(mid['os']['points']), 1)
                self.assertEqual(health_calls[0], 2)
                self.assertTrue(repeat_sent.wait(2))
                self.assertFalse(self.job(started)['runners'][0]['exited'].is_set())
            finally:
                self.trace_release.set()
                view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual(view['ended_by'], 'user')
        self.assertEqual(view['os']['state'], 'done')
        self.assertEqual(finish_calls[0], 1)

        # 2. On PID change / failure, OS report finishes before the recording exits,
        # keeping os.state == 'failed' and ended_by == 'error'.
        finish_calls[0] = 0
        self.spawned.clear()
        self.trace_release.clear()
        self.stop_hook = None
        self.sample_calls = 0

        restarted = [False]

        def restart_after_spawn(number):
            if not restarted[0] and number >= 2 and self.spawned.is_set():
                restarted[0] = True
                self.proc_start += 1

        self.sample_hook = restart_after_spawn
        with mock.patch.object(remote_trace, '_finish_os', side_effect=spy_finish), self.quick_samples():
            started = self.start(self.planned(ids=('cpu_profile',), sections=('cpu',)))
            try:
                self.assertTrue(self.spawned.wait(5))
                self.wait_for(lambda: self.get(started)['os']['report'] is not None)
                self.assertEqual(self.get(started)['os']['state'], 'failed')
                self.assertFalse(self.job(started)['runners'][0]['exited'].is_set())
            finally:
                self.trace_release.set()
                view = self.finish(started)
        self.assertEqual(view['state'], 'done')
        self.assertEqual(view['ended_by'], 'error')
        self.assertEqual(view['os']['state'], 'failed')
        self.assertEqual(finish_calls[0], 1)

        # 3. Fallback: early exit from the loop still runs _finish_os once.
        finish_calls[0] = 0
        self.sample_hook = None
        self.sample_calls = 0
        orig_execute = remote_trace._execute

        def abort_wait(workspace, job, audit):
            def fail_wait(timeout):
                raise RuntimeError('loop exited early')
            job['wake'].wait = fail_wait
            orig_execute(workspace, job, audit)

        with mock.patch.object(remote_trace, '_finish_os', side_effect=spy_finish), \
                mock.patch.object(remote_trace, '_execute', side_effect=abort_wait):
            started = self.start(self.planned(ids=(), sections=('cpu',), interval_s=10))
            view = self.finish(started)
        self.assertEqual(finish_calls[0], 1)
        self.assertIsNotNone(view['os']['report'])
        self.assertEqual(view['state'], 'done')

    def test_context_waits_for_recordings_unless_stop_signal_sent_or_shutdown(self):
        orig_execute = remote_trace._execute

        def run_case(btf, stop_hook, repeat_delays, mode):
            # bpftrace 0.25 and later cannot stop early on a host without BTF.
            self.ebpf['btf'] = btf
            self.ebpf['bpftrace']['version'] = '0.20.2' if btf else '0.26.0'
            self.spawned.clear()
            self.trace_release.clear()
            self.stop_commands.clear()
            self.stop_hook = stop_hook
            baseline = threading.Event()
            waited_after_stop = threading.Event()
            second = threading.Event()
            calls = [0]

            def observe(workspace, job, audit):
                wait = job['context_wake'].wait

                def spy_wait(timeout):
                    baseline.set()
                    if job['stop_event'].is_set():
                        waited_after_stop.set()
                    return wait(timeout)

                job['context_wake'].wait = spy_wait
                orig_execute(workspace, job, audit)

            def context(conn):
                calls[0] += 1
                if calls[0] == 1:
                    return {'t': 10, 'at': 't1'}
                second.set()
                return {'t': 20, 'at': 't2'}

            self.context_reader.side_effect = context
            with mock.patch.object(remote_trace, '_context_compare', return_value={'top': {}}), \
                    mock.patch.object(remote_trace, '_execute', side_effect=observe), \
                    mock.patch.object(remote_trace, 'STOP_REPEAT_DELAYS_S', repeat_delays):
                started = self.start()
                try:
                    self.assertTrue(self.spawned.wait(5))
                    self.assertTrue(baseline.wait(5))
                    if mode == 'shutdown':
                        remote_trace.shutdown(self.workspace)
                        view = self.finish(started)
                        self.assertFalse(second.is_set())
                        self.assertEqual(view['context']['state'], 'unavailable')
                        return
                    signal = self.stop(started)['stop']['signal']
                    self.assertEqual(signal, 'not_needed' if mode == 'not_needed' else 'failed')
                    self.assertTrue(waited_after_stop.wait(5),
                                    'context must stay in wait loop when stop signal is not sent')
                    self.assertFalse(second.is_set())
                    if mode == 'repeat_succeeds':
                        allow_repeat.set()
                        self.assertTrue(second.wait(5))
                        self.assertFalse(self.job(started)['runners'][0]['exited'].is_set())
                    else:
                        self.trace_release.set()
                        self.assertTrue(second.wait(5))
                        self.assertTrue(self.job(started)['runners'][0]['exited'].is_set())
                finally:
                    self.trace_release.set()
                    if mode != 'shutdown':
                        view = self.finish(started)
            self.assertEqual(view['context'], {'top': {}, 'started_at': 't1', 'ended_at': 't2'})

        # 1. Recording cannot stop early (signal == 'not_needed'): wait for exit.
        run_case(False, None, (60,), 'not_needed')

        # 2. First Stop fails (signal == 'failed'), repeat later sends ('sent'): ends early on repeat.
        allow_repeat = threading.Event()

        def fail_then_send(number, argv, kwargs, timeout):
            if number == 1:
                return {'exit_code': 255, 'outcome': 'unknown', 'reason': 'SSH lost.'}
            allow_repeat.wait(5)
            return {'exit_code': 1, 'outcome': 'error', 'reason': None}

        run_case(True, fail_then_send, (.01, 60), 'repeat_succeeds')

        # 3. Stop fails and never succeeds before recording exits: wait for exit.
        run_case(True, lambda *a: {'exit_code': 255, 'outcome': 'unknown', 'reason': 'SSH lost.'},
                 (60,), 'failed_until_exit')

        # 4. Shutdown ends context at once even when recording cannot stop early.
        run_case(False, None, (60,), 'shutdown')

    def test_os_sampling_does_not_drift_past_limit_when_timer_is_late(self):
        orig_execute = remote_trace._execute

        for ids in ((), ('cpu_profile',)):
            with self.subTest(ids=ids):
                self.sample_calls = 0
                self.spawned.clear()
                self.stop_commands.clear()
                self.stop_hook = None
                if ids:
                    self.trace_release.clear()
                else:
                    self.trace_release.set()
                job_holder = []
                shifted_at = [None]
                overrun = threading.Event()

                def capture_job(workspace, job, audit):
                    job_holder.append(job)
                    orig_execute(workspace, job, audit)

                def shift_clock(number):
                    if shifted_at[0] is not None:
                        overrun.set()
                        job_holder[0]['stop_event'].set()
                        self.trace_release.set()
                    elif number >= 2 and (not ids or self.spawned.is_set()):
                        shifted_at[0] = number
                        with remote_trace._LOCK:
                            job_holder[0]['clock_started'] -= 10

                self.sample_hook = shift_clock
                with mock.patch.object(remote_trace, '_execute', side_effect=capture_job), \
                        self.quick_samples():
                    started = self.start(self.planned(ids=ids, sections=('cpu',), limit_s=10, interval_s=2))
                    view = self.finish(started)
                self.assertIsNotNone(shifted_at[0])
                self.assertFalse(overrun.is_set(), 'sampling drifted past limit_s before the limit timer fired')
                self.assertEqual(self.sample_calls, shifted_at[0])
                self.assertEqual(view['state'], 'done')
                self.assertEqual(view['ended_by'], 'limit')
                self.assertEqual(view['os']['state'], 'done')
                self.assertEqual(len(view['os']['points']), shifted_at[0] - 1)
                self.assertIsNotNone(view['os']['report'])

        # Direct _sample_os call refuses a new sample once limit_s has elapsed.
        self.sample_calls = 0
        self.sample_hook = None
        job = job_holder[0]
        samples = {'first': {'t': 1.0}, 'last': {'t': 2.0}, 'count': 2, 'paths': {}}
        with remote_trace._LOCK:
            job['stop_event'].clear()
            job['public']['os']['state'] = 'sampling'
            job['clock_started'] = time.monotonic() - 10
        remote_trace._sample_os(self.workspace, job, self.remote, mock.Mock(), samples)
        self.assertEqual(self.sample_calls, 0)
        self.assertEqual(job['public']['os']['state'], 'sampling')
