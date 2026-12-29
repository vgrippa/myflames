# Copyright 2026 Vinicius Grippa / myflames contributors
# SPDX-License-Identifier: Apache-2.0
"""Collections at their edges: damaged saved files, a Stop that crosses the end, closing the app."""
import json
import os
import subprocess
import sys
import threading
import time
import types
import unittest
from unittest import mock

from myflames import health, host_metrics, read_cancel, remote_actions, remote_trace, sftp
from test_remote_collect import CollectHarness
from test_remote_trace import _REAL_SFTP_SESSION


class SavedFileEdgeTests(CollectHarness):
    def write(self, key, value, mtime):
        path = remote_trace._save_path(self.workspace, key)
        path.write_text(value if isinstance(value, str) else json.dumps(value))
        os.chmod(str(path), 0o600)
        os.utime(str(path), (mtime, mtime))

    def saved_recording(self, key, identity):
        return {'recording_id': key, 'catalog_id': 'cpu_profile', 'created_at': remote_trace._iso(),
                'result': {'kind': 'stacks', 'total': 9}, 'profile_id': 'p1',
                'connection_identity': identity, 'host_key_fingerprint': self.host_fp}

    def listed(self):
        answer = remote_trace.list_collections({'connection': self._conn_dict()}, self.workspace)
        return [c['collection_id'] for c in answer['collections']]

    def test_damaged_files_and_other_connections_never_hide_a_saved_collection(self):
        started = self.start(self.planned())
        self.finish(started)
        key = started['collection_id']
        remote_trace.save({'collection_id': key}, self.workspace)
        self.workspace.remote_traces['jobs'].pop(key)
        for number, text in enumerate(('{"format": "collection-1.0", "coll', '', '[]', '{"format": "collection-9.9"}')):
            self.write('%032x' % number, text, 4000000000 + number)
        # More files of other connections than the list shows, all newer.
        for number in range(remote_trace.MAX_RESULTS + 6):
            name = '%032x' % (1000 + number)
            self.write(name, self.saved_recording(name, 'another-connection'), 4100000000 + number)
        self.assertEqual(self.listed(), [key])

    def test_list_keeps_the_newest_saved_collections_of_a_connection(self):
        identity = remote_trace._target(self.workspace, self._conn_dict())['identity']
        started = self.start(self.planned())  # Creates the private folder.
        self.finish(started)
        remote_trace.save({'collection_id': started['collection_id']}, self.workspace)
        names = ['%032x' % (1000 + number) for number in range(remote_trace.MAX_RESULTS + 6)]
        for number, name in enumerate(names):
            self.write(name, self.saved_recording(name, identity), 4000000000 + number)
        self.assertEqual(self.listed()[1:], names[:5:-1])

    def test_every_answer_carries_a_higher_number_than_the_one_before(self):
        # The view drops an answer that is older than the one it shows.
        payload = {'connection': self._conn_dict()}
        first = remote_trace.list_collections(payload, self.workspace)
        self.assertGreater(first['seq'], (time.time() - 3600) * 1000)  # Ahead of a page an earlier app served.
        with self.quick_samples():
            started = self.start(self.planned(sections=('cpu',)))
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1 and self.get(started)['items'][0]['has_result'])
            running = self.get(started)
            listing = remote_trace.list_collections(payload, self.workspace)
            stopping = self.stop(started)
            self.finish(started)
        finished = self.get(started)
        kept = remote_trace.save({'collection_id': started['collection_id']}, self.workspace)
        again = remote_trace.save({'collection_id': started['collection_id']}, self.workspace)
        self.workspace.remote_traces['jobs'].pop(started['collection_id'])
        reopened = self.get(started)
        last = remote_trace.list_collections(payload, self.workspace)
        numbers = [answer['seq'] for answer in (first, started, running, listing['collections'][0], listing, stopping,
                                                finished, kept, again, reopened, last['collections'][0], last)]
        self.assertEqual(numbers, sorted(set(numbers)))
        path = remote_trace._save_path(self.workspace, started['collection_id'])
        self.assertNotIn('seq', json.loads(path.read_text())['collection'])

    def test_a_slow_list_never_outranks_a_newer_one(self):
        key, value = self.kept()
        payload, real, newer = {'connection': self._conn_dict()}, remote_trace._read_saved, []

        def slow(workspace, name):
            saved = real(workspace, name)
            if not newer:
                newer.append(None)  # The newer list reads the files itself.
                newer[0] = remote_trace.list_collections(payload, self.workspace)
            return saved

        self.workspace.remote_traces['jobs'].clear()
        with mock.patch.object(remote_trace, '_read_saved', side_effect=slow):
            older = remote_trace.list_collections(payload, self.workspace)
        self.assertEqual([c['collection_id'] for c in older['collections']], [key])
        self.assertLess(older['collections'][0]['seq'], newer[0]['seq'])

    def test_closing_the_app_is_named_as_the_end_before_a_worker_can_see_it(self):
        started = self.start(self.planned(ids=(), sections=('cpu',), interval_s=10))
        self.wait_for(lambda: self.get(started)['os']['state'] == 'sampling')
        real = remote_trace._request_stop

        def late(*args, **kwargs):
            self.job(started)['worker'].join(5)  # The worker ends first.
            return real(*args, **kwargs)

        with mock.patch.object(remote_trace, '_request_stop', side_effect=late):
            remote_trace.shutdown(self.workspace)
        self.assertEqual(self.job(started)['public']['ended_by'], 'closed')

    def test_deleting_waits_for_a_list_that_reads_the_file(self):
        # Windows refuses to delete a file another thread has open.
        key, _value = self.kept()
        self.workspace.remote_traces['jobs'].clear()
        opened, go, real = threading.Event(), threading.Event(), os.fdopen

        def fdopen(fd, *args, **kwargs):
            if args == ('rb',) and threading.current_thread() is reader:
                opened.set()
                go.wait(5)
            return real(fd, *args, **kwargs)

        reader = threading.Thread(target=remote_trace._read_saved, args=(self.workspace, key))
        with mock.patch.object(remote_trace.os, 'fdopen', side_effect=fdopen):
            reader.start()
            self.assertTrue(opened.wait(5))
            unlinked = []
            with mock.patch.object(remote_trace, '_job', return_value={'public': {'state': 'done', 'collection_id': key, 'saved': True}}), \
                    mock.patch.object(type(self.workspace.store.path), 'unlink', autospec=True, side_effect=lambda path: unlinked.append(go.is_set())):
                eraser = threading.Thread(target=remote_trace.delete, args=({'collection_id': key}, self.workspace))
                eraser.start()
                eraser.join(.2)
                self.assertTrue(eraser.is_alive())
                go.set()
                eraser.join(5)
            reader.join(5)
        self.assertEqual(unlinked, [True])

    def test_names_inside_a_kept_result_are_made_safe(self):
        key, value = self.kept()
        result = {'kind': 'events', 'dropped': 0, 'events': [{'at_s': 1, 'fields': {'bad\x1b[31m\u202ename': 'x'}}]}
        value['collection']['items'][0]['result'] = result
        self.write(key, value, 4000000000)
        old = '%032x' % 9
        self.write(old, dict(self.saved_recording(old, 'other'), result=result), 4000000000)
        for name in (key, old):
            fields = remote_trace._read_saved(self.workspace, name)['public']['items'][0]['result']['events'][0]['fields']
            self.assertNotIn('\x1b', ''.join(fields))
            self.assertNotIn('\u202e', ''.join(fields))
            self.assertEqual(list(fields.values()), ['x'])

    def test_start_is_numbered_before_its_worker_can_be_read(self):
        planned, seen, real = self.planned(), [], threading.Thread.start

        def start(thread):
            real(thread)
            if thread.name == 'host-collection':
                key, = self.workspace.remote_traces['jobs']
                seen.append(remote_trace.get({'collection_id': key, 'after': 0}, self.workspace)['seq'])

        with mock.patch.object(threading.Thread, 'start', start):
            started = self.start(planned)
        self.assertLess(started['seq'], seen[0])
        self.stop(started)
        self.finish(started)

    def test_a_password_of_several_lines_never_survives_a_shortened_ssh_message(self):
        password = 'first-line-of-it\n' + 'x' * 390
        for hide, hidden in (([password], True), ((), False)):
            process = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stderr.write(sys.argv[1])', 'notice\n%s\n' % password],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
            with self.assertRaisesRegex(sftp.SftpError, 'notice') as refused:
                _REAL_SFTP_SESSION({'ssh_host': 'db.example'}, hide=hide, _process=process)
            self.assertEqual('first-line' in str(refused.exception), not hidden)
        started = self.start(self.planned())
        self.finish(started)
        self.assertTrue([call for call in sftp.SftpSession.call_args_list if isinstance(call[1].get('hide'), list)])

    def test_the_reads_of_one_sample_overlap(self):
        # Each one waits for the other: one after the other would break the barrier.
        sample, first = threading.Barrier(2), threading.Barrier(2)
        met = []

        def beside(barrier, name, real):
            def read(*args, **kwargs):
                barrier.wait(5)
                met.append(name)
                return real(*args, **kwargs)
            return read

        with self.quick_samples(), \
                mock.patch.object(self.metrics, 'take_sample',
                                  side_effect=beside(sample, 'host', self.metrics.take_sample.side_effect)), \
                mock.patch.object(remote_trace, '_thread_snapshot',
                                  side_effect=beside(sample, 'names', lambda conn, pid: {'threads': {}, 'note': None})), \
                mock.patch.object(health, 'take_sample',
                                  side_effect=beside(first, 'status', lambda conn: {'t': 1.0, 'status': {}})), \
                mock.patch.object(remote_trace, '_sql_variables',
                                  side_effect=beside(first, 'variables', lambda conn: {})):
            started = self.start(self.planned(ids=(), sections=('threads',)))
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1)
            first.reset()
            view = self.get(started)
        self.assertEqual(view['os']['late_samples'], 0)
        self.assertLessEqual({'host', 'names', 'status', 'variables'}, set(met))

    def test_a_failed_or_cancelled_read_waits_for_the_one_beside_it(self):
        cancel, ended = threading.Event(), []

        def slow():
            ended.append(cancel.wait(.05))
            return 'names'

        def broken():
            raise ValueError('The host read failed.')

        with self.assertRaisesRegex(ValueError, 'host read failed'):
            remote_trace._both(cancel, broken, slow)
        self.assertEqual(ended, [False])
        self.assertEqual(remote_trace._both(cancel, lambda: 'host', slow), ('host', 'names'))
        cancel.set()
        with self.assertRaises(read_cancel.CancelledRead):
            remote_trace._both(cancel, lambda: 'host', slow)
        self.assertEqual(len(ended), 2)  # The cancelled read never began.
        self.assertFalse([t for t in threading.enumerate() if t.name == 'host-collection-read'])

    def test_a_full_hour_at_two_seconds_can_be_kept_with_a_late_timer(self):
        with self.quick_samples():
            started = self.start(self.planned(ids=(), sections=('cpu',)))
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1)
            self.stop(started)
            self.finish(started)
        part = self.job(started)['public']['os']
        part['points'] = part['points'][:1] * 1804
        part['next'] = 1804
        self.assertTrue(remote_trace.save({'collection_id': started['collection_id']}, self.workspace)['saved'])
        bad = dict(self.job(started)['public'], context=None)
        bad['os'] = dict(part, points=part['points'][:1] * (remote_trace.MAX_SAVED_POINTS + 1))
        with self.assertRaises(ValueError):
            remote_trace._validate_saved_public(bad, started['collection_id'])

    def kept(self):
        with self.quick_samples():
            started = self.start(self.planned(sections=('cpu',)))
            self.wait_for(lambda: self.get(started)['os']['next'] >= 1 and self.get(started)['items'][0]['has_result'])
            self.stop(started)
            self.finish(started)
        key = started['collection_id']
        remote_trace.save({'collection_id': key}, self.workspace)
        self.workspace.remote_traces['jobs'].pop(key)
        return key, json.loads(remote_trace._save_path(self.workspace, key).read_text())

    def test_a_kept_collection_with_a_wrong_field_type_is_refused(self):
        key, value = self.kept()
        remote_trace._read_saved(self.workspace, key)

        def change(path, new):
            copy = json.loads(json.dumps(value))
            part = copy['collection']
            for name in path[:-1]:
                part = part[name]
            self.assertIn(path[-1], part if isinstance(part, dict) else range(len(part)))
            part[path[-1]] = new
            return copy

        cases = [(('os', 'message'), {'bad': 1}), (('os', 'sections'), ['cpu', 'cpu']), (('os', 'next'), 'x'),
                 (('os', 'late_samples'), -1), (('items', 0, 'message'), ['bad']),
                 (('items', 0, 'catalog_id'), 'cpu"]'), (('items', 0, 'options'), 'bad'),
                 (('items', 0, 'seconds'), True), (('items', 0, 'started_at'), {'bad': 1}),
                 (('stop', 'message'), {'bad': 1}), (('stop', 'signal'), 'a b'), (('ended_by',), {'bad': 1}),
                 (('created_at',), '<b>now</b>'), (('limit_s',), 'x'), (('interval_s',), [2])]
        for path, new in cases:
            with self.subTest(path=path):
                self.write(key, change(path, new), 4000000000)
                with self.assertRaises(ValueError):
                    remote_trace._read_saved(self.workspace, key)
        self.write(key, value, 4000000000)
        self.assertEqual(remote_trace._read_saved(self.workspace, key)['public']['state'], 'done')

    def test_names_in_a_kept_file_are_made_safe_when_it_is_opened(self):
        key, value = self.kept()
        point = value['collection']['os']['points'][0]
        point['threads'] = {'conn\x1b[31m\u202e': 1}
        point['disks'] = {'sda\x1b]0;x\x07': {'read': 1}}
        self.write(key, value, 4000000000)
        opened = remote_trace._read_saved(self.workspace, key)['public']['os']['points'][0]
        for group in ('threads', 'disks'):
            name, = opened[group]
            for character in '\x1b\x07\u202e':
                self.assertNotIn(character, name)

    def test_an_older_kept_recording_with_a_wrong_name_or_time_is_refused(self):
        self.kept()  # Creates the private folder.
        name = '%032x' % 7
        good = self.saved_recording(name, 'other')
        self.write(name, good, 4000000000)
        self.assertEqual(remote_trace._read_saved(self.workspace, name)['public']['items'][0]['catalog_id'], 'cpu_profile')
        for field, bad in (('catalog_id', 'cpu"]'), ('catalog_id', 'x\x1b[31m'), ('created_at', 'x\u202e'), ('created_at', 5)):
            with self.subTest(field=field, bad=bad):
                self.write(name, dict(good, **{field: bad}), 4000000000)
                with self.assertRaises(ValueError):
                    remote_trace._read_saved(self.workspace, name)

    def test_a_deeply_nested_file_is_refused_and_does_not_break_the_list(self):
        key, _value = self.kept()
        name = '%032x' % 9
        self.write(name, '[' * 200000 + ']' * 200000, 4000000000)
        with self.assertRaises(ValueError):
            remote_trace._read_saved(self.workspace, name)
        self.assertEqual(self.listed(), [key])


class StartEdgeTests(CollectHarness):
    def test_start_never_uses_the_workspace_database_while_it_holds_the_lock(self):
        # A spawning recording holds the database's write lock and then waits for _LOCK.
        plan, held, real = self.planned(), [], remote_trace._current

        def current(*args):
            # Another thread asks: the owner of a reentrant lock can always take it again.
            def probe():
                free = remote_trace._LOCK.acquire(timeout=.2)
                if free:
                    remote_trace._LOCK.release()
                held.append(not free)

            other = threading.Thread(target=probe)
            other.start()
            other.join(5)
            return real(*args)

        caller = threading.current_thread()
        with mock.patch.object(remote_trace, '_current', side_effect=lambda *a: (
                current(*a) if threading.current_thread() is caller else real(*a))):
            started = self.start(plan)
        self.finish(started)
        self.assertTrue(held)
        self.assertFalse(any(held))

    def test_two_clicks_on_start_run_one_collection(self):
        plan, real, meet = self.planned(), remote_trace._current, threading.Barrier(2)
        starts, refusals = [], []

        def current(*args):
            if threading.current_thread().name.startswith('click'):
                meet.wait(5)
            return real(*args)

        def click():
            try:
                starts.append(self.start(plan))
            except ValueError as exc:
                refusals.append(str(exc))

        with mock.patch.object(remote_trace, '_current', side_effect=current):
            clicks = [threading.Thread(target=click, name='click%d' % n) for n in range(2)]
            for thread in clicks:
                thread.start()
            for thread in clicks:
                thread.join(10)
        self.assertEqual((len(starts), len(refusals)), (1, 1))
        self.finish(starts[0])

    def test_closing_during_start_leaves_no_worker_and_no_open_claim(self):
        real = remote_actions._claim_attempt

        def claim(*args, **kwargs):
            real(*args, **kwargs)
            self.workspace.remote_traces['closed'] = True  # shutdown() saw no worker to join.

        plan = self.planned()
        with mock.patch.object(remote_actions, '_claim_attempt', side_effect=claim):
            with self.assertRaises(remote_actions.RemoteActionRefusal) as caught:
                self.start(plan)
        self.assertEqual(caught.exception.code, 'closed')
        self.assertFalse(self.spawned.is_set())
        self.assertEqual(self.workspace.remote_traces['jobs'], {})
        self.assertNotIn('pending', [row['status'] for row in self.workspace.store.audit_records(limit=10)])

    def test_another_ssh_sign_in_than_the_reviewed_one_is_refused(self):
        self.trace_release.clear()
        started = self.start(self.planned())
        self.assertTrue(self.spawned.wait(5))
        job = self.job(started)
        remote_trace._verify_material(job)
        ssh = job['pre']['target']['ssh']
        for name in ('user', 'id', 'host'):
            with self.subTest(name=name), mock.patch.dict(ssh, {name: 'other'}):
                with self.assertRaises(remote_actions.RemoteActionRefusal):
                    remote_trace._verify_material(job)
        self.trace_release.set()
        self.finish(started)

    def test_a_failed_start_never_shows_a_password(self):
        plan = self.planned()
        password = 'Sup3r-s3cret-value'
        with mock.patch.object(remote_trace, '_collection_secrets', return_value=[password]), \
                mock.patch.object(remote_actions, '_claim_attempt', side_effect=ValueError('vault: ' + password)):
            with self.assertRaises(ValueError) as caught:
                self.start(plan)
        self.assertNotIn(password, str(caught.exception))
        self.assertIn('vault', str(caught.exception))


class StopEdgeTests(CollectHarness):
    def test_stop_that_crosses_the_end_never_changes_a_finished_collection(self):
        in_stop, release = threading.Event(), threading.Event()

        def hold(index, argv, kwargs, timeout):
            in_stop.set()
            self.assertTrue(release.wait(5))
            raise ValueError('The reviewed programs changed; nothing further was run.')

        self.stop_hook = hold
        self.trace_release.clear()
        started = self.start(self.planned())
        self.assertTrue(self.spawned.wait(5))
        click = threading.Thread(target=self.stop, args=(started,))
        click.start()
        try:
            self.assertTrue(in_stop.wait(5))
            self.trace_release.set()  # The recording ends by itself meanwhile.
            view = self.finish(started)
        finally:
            release.set()
            click.join(5)
        self.assertEqual(view['state'], 'done')
        after = self.get(started)['stop']
        self.assertEqual(after, view['stop'])
        self.assertNotEqual(after['signal'], 'failed')

    def test_closing_blocks_every_collection_before_the_first_stop_is_sent(self):
        def job():
            return dict({name: threading.Event() for name in ('stop_event', 'starter_wake', 'context_wake', 'wake', 'event')},
                        closing=False, worker=None, public={'state': 'collecting', 'ended_by': None})
        jobs = {'a': job(), 'b': job()}
        seen = []
        workspace = types.SimpleNamespace(remote_traces={'closed': False, 'plans': {}, 'jobs': jobs})

        def request(_workspace, _job, **_kwargs):
            seen.append([j['stop_event'].is_set() and j['starter_wake'].is_set() for j in jobs.values()])

        with mock.patch.object(remote_trace, '_request_stop', side_effect=request):
            remote_trace.shutdown(workspace)
        self.assertEqual(seen, [[True, True], [True, True]])
        self.assertEqual([j['public']['ended_by'] for j in jobs.values()], ['closed', 'closed'])


class HostNumberTests(unittest.TestCase):
    def test_numbers_json_cannot_hold_are_unknown(self):
        for text in ('nan', 'inf', '-inf', 'NaN', '1e999'):
            with self.subTest(text=text):
                self.assertIsNone(host_metrics._float(text))
        self.assertEqual(host_metrics._float('0.25'), .25)


if __name__ == '__main__':
    unittest.main()
