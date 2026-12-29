"""Collections with real reviews, host leases, audit rows and private saved files.

Only transports, optional SQL observations and host counters are doubles. No
database or SSH server is opened. Thread handshakes exercise the Stop races.
"""
import contextlib
import copy
import datetime
import json
import os
import threading
import time
from unittest import mock

from myflames import ebpf_catalog as real_catalog
from myflames import galera_host, health, host_metrics as real_metrics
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
        self.stop_commands = []
        self.stop_results = []
        self.before_trace = None
        self.after_spawn = None
        self.trace_result = None
        self.metrics.take_sample.side_effect = self.sample
        self.metrics.compare.side_effect = self.compare
        self.catalog.parse.return_value = {'kind': 'stacks', 'total': 5, 'stacks': [], 'truncated': False}
        self.patch(mock.patch.object(remote_trace, '_sql_variables', return_value={}))
        self.patch(mock.patch.object(remote_trace, '_paths', return_value={}))
        self.patch(mock.patch.object(health, 'take_sample', side_effect=lambda conn: {'t': time.time(), 'status': {}}))
        self.patch(mock.patch.object(remote_trace, '_thread_snapshot', return_value={'threads': {}, 'note': None}))

    def patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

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
        return self.get(started)

    def transport(self, argv, ssh, secret, timeout, **kwargs):
        galera_host._command(argv, trace=kwargs.get('trace', False), read_only=kwargs.get('read_only', False),
                            trace_stop=kwargs.get('trace_stop', False))
        if kwargs.get('trace_stop'):
            kwargs['before_login']()
            self.stop_commands.append((tuple(argv), kwargs, timeout))
            result = self.stop_results.pop(0) if self.stop_results else {'exit_code': 1, 'outcome': 'error', 'reason': None}
            if isinstance(result, Exception):
                raise result
            if result.get('exit_code') in (0, 1) and result.get('outcome') in ('ok', 'error'):
                self.trace_release.set()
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

    def test_three_recordings_and_os_share_connections_token_and_audit(self):
        self.trace_release.clear()
        review = self.planned(ids=('cpu_profile', 'off_cpu', 'fsync_by_file'), sections=('cpu',))
        opens = len(self.sql_opens)
        with self.quick_samples():
            started = self.start(review)
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1)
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

    def test_stop_while_running_twice_preserves_partial_results(self):
        self.trace_release.clear()
        review = self.planned()
        started = self.start(review)
        self.assertTrue(self.spawned.wait(5))
        self.stop(started)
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
            if number == 2:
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
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1)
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
        self.context_reader.side_effect = None
        self.context_reader.return_value = {'snapshot': True}
        with mock.patch.object(remote_trace, '_context_compare', return_value={'top': {'statements': []}}) as compare:
            view = self.finish(self.start(self.planned(ids=('cpu_profile', 'off_cpu', 'fsync_by_file'))))
        self.assertEqual(self.context_reader.call_count, 2)
        compare.assert_called_once()
        self.assertEqual(view['context'], {'top': {'statements': []}})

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
