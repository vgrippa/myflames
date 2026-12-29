# Copyright 2026 Vinicius Grippa / myflames contributors
# SPDX-License-Identifier: Apache-2.0
"""Collections at their edges: damaged saved files, a Stop that crosses the end, closing the app."""
import json
import os
import threading
import types
import unittest
from unittest import mock

from myflames import galera_host, host_metrics, remote_trace
from test_remote_collect import CollectHarness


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
                        closing=False, worker=None)
        jobs = {'a': job(), 'b': job()}
        seen = []
        workspace = types.SimpleNamespace(remote_traces={'closed': False, 'plans': {}, 'jobs': jobs})

        def request(_workspace, _job, **_kwargs):
            seen.append([j['stop_event'].is_set() and j['starter_wake'].is_set() for j in jobs.values()])

        with mock.patch.object(remote_trace, '_request_stop', side_effect=request):
            remote_trace.shutdown(workspace)
        self.assertEqual(seen, [[True, True], [True, True]])


class HostNumberTests(unittest.TestCase):
    def test_numbers_json_cannot_hold_are_unknown(self):
        for text in ('nan', 'inf', '-inf', 'NaN', '1e999'):
            with self.subTest(text=text):
                self.assertIsNone(host_metrics._float(text))
        self.assertEqual(host_metrics._float('0.25'), .25)


if __name__ == '__main__':
    unittest.main()
