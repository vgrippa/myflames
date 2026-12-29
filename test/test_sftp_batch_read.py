"""Batched pseudo-file reads against an independent, out-of-order pipe peer.

The peer holds every response until the client first waits for a reply, then
releases the whole flight in reverse order. A release is one network round
trip; request writes and replies already buffered cost no extra round trip.
No SSH subprocess, socket, server or real credential store is used.
"""
import itertools
import os
import stat
import struct
import threading
import time
import unittest
from unittest import mock

from myflames import host_metrics as hm, read_cancel, sftp
from test_host_metrics import Clock, FakeRemote, FIXTURES, PATHS, PID
from test_sftp import Isolated, PipeServer, SPEC, number, string


class WindowPeer(PipeServer):
    """Explicit flight barriers make both reordering and RTT counts deterministic."""

    def __init__(self, **kwargs):
        self.buffered = False
        self.condition = threading.Condition()
        self.replies_held = []
        self.round_trips = 0
        self.largest_flight = 0
        self.max_handles = 0
        super().__init__(**kwargs)

    def packet(self, data):
        if not self.buffered:
            return super().packet(data)
        with self.condition:
            self.replies_held.append(data)
            self.max_handles = max(self.max_handles, len(self.handles))
            self.condition.notify_all()

    def release(self, count):
        with self.condition:
            if not self.condition.wait_for(lambda: len(self.replies_held) >= count, timeout=2):
                raise AssertionError('The fake peer did not receive the complete request flight.')
            replies, self.replies_held = self.replies_held, []
        if len(replies) != count:
            raise AssertionError('Unexpected outstanding replies in the fake peer.')
        self.round_trips += 1
        self.largest_flight = max(self.largest_flight, count)
        for reply in reversed(replies):
            super().packet(reply)

    def attach(self, session):
        original = session._response

        def response(rid, expected, **kwargs):
            if rid not in session._pending:
                self.release(len(session._waiting) - len(session._pending))
            return original(rid, expected, **kwargs)

        session._response = response
        self.buffered = True


class BatchProtocolTests(Isolated):
    def batch_session(self, **kwargs):
        peer = WindowPeer(**kwargs)
        self.addCleanup(self.check_server, peer)
        session = sftp.SftpSession(SPEC, _process=peer, packet_timeout=1)
        self.addCleanup(session.close)
        peer.attach(session)
        return session, peer

    def assert_reusable(self, session, peer):
        self.assertEqual(peer.handles, {})
        self.assertEqual(session._waiting, set())
        self.assertEqual(session._pending, {})
        self.assertFalse(session._closed.is_set())
        self.assertEqual(session.read_pseudo('/proc/ok'), b'ok')
        self.assertEqual(peer.handles, {})

    def test_out_of_order_short_reads_zero_size_and_first_answer_times(self):
        files = {'/proc/%d/stat' % n: b'abcdef' for n in range(1, 9)}
        files['/proc/ok'] = b'ok'
        session, peer = self.batch_session(files=files, short_read=2)
        attrs = peer.attrs

        def zero_size(path, extended=False):
            value = attrs(path, extended)
            return value[:4] + struct.pack('>Q', 0) + value[12:]

        peer.attrs = zero_size
        paths = list(files)[:-1]
        values = session.read_pseudo_many(paths)
        self.assertEqual(values, {path: b'abcdef' for path in paths})
        self.assertEqual(peer.round_trips, 8)  # stat/open/fstat, 3 chunks, EOF, close
        self.assertEqual(set(values.read_times), set(paths))
        # Reply arrival order survives waiting for the first request ID first.
        self.assertLess(values.read_times[paths[-1]], values.read_times[paths[0]])
        self.assertTrue(all(values.read_starts[p] <= values.read_times[p] for p in paths))
        self.assert_reusable(session, peer)

    def test_errors_are_isolated_and_lstat_fstat_gate_every_read(self):
        files = {path: b'abcd' for path in (
            '/proc/permission', '/proc/fifo', '/proc/swapped', '/proc/vanished',
            '/proc/oversized', '/proc/large', '/proc/short')}
        files['/proc/ok'] = b'ok'

        def inject(peer, kind, rid, packet):
            at = packet.data.tell()
            if kind in (sftp.LSTAT, sftp.OPEN):
                path = packet.string().decode()
                if kind == sftp.OPEN and path in ('/proc/permission', '/proc/vanished'):
                    peer.status(rid, 3 if path.endswith('permission') else 2)
                    return True
            elif kind in (sftp.FSTAT, sftp.READ):
                path = peer.handles[packet.string()]
                if kind == sftp.FSTAT and path == '/proc/swapped':
                    peer.modes[path] = stat.S_IFDIR | 0o700
                if kind == sftp.READ and path == '/proc/oversized':
                    packet.uint64()
                    amount = packet.uint()
                    peer.packet(bytes([sftp.DATA]) + number(rid) + string(b'x' * (amount + 1)))
                    return True
                if kind == sftp.READ and path == '/proc/short':
                    offset = packet.uint64()
                    if offset:
                        peer.status(rid, 1)
                    else:
                        peer.packet(bytes([sftp.DATA]) + number(rid) + string(b'a'))
                    return True
            packet.data.seek(at)
            return False

        session, peer = self.batch_session(files=files, request_hook=inject)
        peer.modes['/proc/fifo'] = stat.S_IFIFO | 0o600
        values = session.read_pseudo_many(list(files) + ['/proc/missing'], limit=3)
        reasons = {path: value.reason for path, value in values.items() if isinstance(value, sftp.SftpError)}
        self.assertEqual(reasons, {
            '/proc/permission': 'permission', '/proc/fifo': 'not_regular', '/proc/swapped': 'not_regular',
            '/proc/vanished': 'missing', '/proc/oversized': 'io', '/proc/large': 'too_large',
            '/proc/missing': 'missing'})
        self.assertEqual(values['/proc/ok'], b'ok')
        self.assertEqual(values['/proc/short'], b'a')
        self.assertNotIn('/proc/fifo', [path for path, _flags in peer.open_flags])
        self.assertNotIn('/proc/swapped', values.read_times)
        self.assert_reusable(session, peer)

    def test_exact_limit_empty_file_zero_limit_and_no_duplicate_reads(self):
        for limit, data, expected in ((3, b'abc', b'abc'), (0, b'', b''), (0, b'x', 'too_large')):
            with self.subTest(limit=limit, data=data):
                session, peer = self.batch_session(files={'/proc/file': data, '/proc/ok': b'ok'})
                values = session.read_pseudo_many(['/proc/file', '/proc/file'], limit)
                value = values['/proc/file']
                self.assertEqual(value.reason if isinstance(value, sftp.SftpError) else value, expected)
                self.assertEqual(sum(kind == sftp.OPEN for kind, _ in peer.calls), 1)
                self.assert_reusable(session, peer)

    def test_syntax_and_limit_validation_do_not_reach_the_peer(self):
        session, peer = self.batch_session(files={'/proc/ok': b'ok'})
        bad = ['relative', '/proc/../etc/passwd', '/proc/a..b', '/proc/a;id', '/proc/a\x00', None, 42]
        values = session.read_pseudo_many(bad)
        self.assertTrue(all(isinstance(v, sftp.SftpError) and v.reason == 'io' for v in values.values()))
        self.assertEqual(peer.calls, [])
        for limit in (-1, True, 1.5, '3', None, 65537):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                session.read_pseudo_many(['/proc/ok'], limit)
        self.assertEqual(peer.calls, [])

    def test_cancellation_during_sending_each_phase_drains_and_closes(self):
        for phase in (sftp.LSTAT, sftp.OPEN, sftp.FSTAT, sftp.READ, sftp.CLOSE):
            for position in (1, 3):
                with self.subTest(phase=phase, position=position):
                    paths = ['/proc/%d/stat' % n for n in range(1, 5)]
                    files = dict.fromkeys(paths, b'x')
                    files['/proc/ok'] = b'ok'
                    session, peer = self.batch_session(files=files)
                    cancel = threading.Event()
                    original = session._send
                    count = [0]

                    def send(kind, payload=b''):
                        rid = original(kind, payload)
                        if kind == phase:
                            count[0] += 1
                            if count[0] == position:
                                cancel.set()
                        return rid

                    with mock.patch.object(session, '_send', side_effect=send):
                        with self.assertRaises(read_cancel.CancelledRead), read_cancel.scope(cancel):
                            session.read_pseudo_many(paths)
                    self.assert_reusable(session, peer)

    def test_cancellation_during_receiving_each_phase_drains_and_closes(self):
        for phase in (sftp.LSTAT, sftp.OPEN, sftp.FSTAT, sftp.READ, sftp.CLOSE):
            with self.subTest(phase=phase):
                files = {'/proc/a': b'a', '/proc/b': b'b', '/proc/ok': b'ok'}
                session, peer = self.batch_session(files=files)
                cancel = threading.Event()
                original, requests = session._response, {}
                send = session._send

                def record(kind, payload=b''):
                    rid = send(kind, payload)
                    requests[rid] = kind
                    return rid

                def response(rid, expected, **kwargs):
                    answer = original(rid, expected, **kwargs)
                    if requests[rid] == phase:
                        cancel.set()
                    return answer

                with mock.patch.object(session, '_send', side_effect=record), \
                        mock.patch.object(session, '_response', side_effect=response):
                    with self.assertRaises(read_cancel.CancelledRead), read_cancel.scope(cancel):
                        session.read_pseudo_many(['/proc/a', '/proc/b'])
                self.assert_reusable(session, peer)

    def test_deadline_is_shared_across_windows_and_cleanup_keeps_session_usable(self):
        files = {'/proc/%d/stat' % n: b'abc' for n in range(130)}
        files['/proc/ok'] = b'ok'
        session, peer = self.batch_session(files=files)
        now = [10.0]
        send = session._send

        def advance(kind, payload=b''):
            rid = send(kind, payload)
            now[0] += 0.01
            return rid

        with mock.patch.object(sftp.time, 'monotonic', side_effect=lambda: now[0]), \
                mock.patch.object(sftp, 'READ_SMALL_DEADLINE', 4.0), \
                mock.patch.object(session, '_send', side_effect=advance):
            with self.assertRaisesRegex(sftp.SftpError, 'did not finish'):
                session.read_pseudo_many(list(files)[:-1])
        self.assert_reusable(session, peer)

    def test_transport_loss_and_packet_timeout_close_session(self):
        for failure in ('lost', 'timeout'):
            def inject(peer, kind, rid, packet):
                if kind != sftp.READ:
                    return False
                if failure == 'lost':
                    peer.replies.close()
                return True

            with self.subTest(failure=failure):
                session, peer = self.session(files={'/proc/a': b'a'}, request_hook=inject)
                session.packet_timeout = 0.05
                with self.assertRaises(sftp.SftpError) as caught:
                    session.read_pseudo_many(['/proc/a'])
                self.assertEqual(caught.exception.reason, 'io')
                self.assertTrue(session._closed.is_set())
                self.assertIsNotNone(peer.poll())

    def test_110_files_use_twelve_round_trips_and_at_most_64_handles(self):
        files = {'/proc/%d/stat' % n: b'123' for n in range(110)}
        session, peer = self.batch_session(files=files)
        self.assertEqual(session.read_pseudo_many(files), files)
        self.assertEqual(peer.round_trips, 12)
        self.assertEqual(peer.largest_flight, 64)
        self.assertEqual(peer.max_handles, 64)
        self.assertEqual(peer.handles, {})

    def test_full_window_of_large_replies_drains_without_pipe_deadlock(self):
        files = {'/proc/%d/stat' % n: b'x' * 65536 for n in range(64)}
        session, peer = self.batch_session(files=files)
        self.assertEqual(session.read_pseudo_many(files), files)
        self.assertEqual(peer.round_trips, 7)  # Two full chunks and the one-byte EOF probe.
        self.assertEqual(peer.handles, {})
        self.assertEqual(session._waiting, set())

    def test_full_110_file_sample_including_metadata_uses_at_most_40_round_trips(self):
        fixture = FakeRemote('plain_vm')
        hm.take_sample(fixture, PID, PATHS, clock=Clock())
        snap = fixture.current
        files = {path: text.encode() for path, text in snap['files'].items()}
        names = list(snap['dirs']['/proc/%d/task' % PID])
        extra = 110 - len(set(fixture.reads))
        stat_text = files['/proc/%d/task/%d/stat' % (PID, PID)]
        status_text = files['/proc/%d/task/%d/status' % (PID, PID)]
        for tid in range(10000, 10000 + extra // 2):
            names.append(str(tid))
            files['/proc/%d/task/%d/stat' % (PID, tid)] = str(tid).encode() + b' ' + stat_text.split(b' ', 1)[1]
            files['/proc/%d/task/%d/status' % (PID, tid)] = status_text
        if extra % 2:
            names.append('20000')  # Vanished thread: stat is read, status is skipped.
        version = bytes([sftp.VERSION]) + number(3) + string('statvfs@openssh.com') + string('2')
        rounds, samples = [], []
        for batching in (False, True):
            reads = []

            def metadata(peer, kind, rid, packet):
                at = packet.data.tell()
                if kind == sftp.EXTENDED:
                    self.assertEqual(packet.string(), b'statvfs@openssh.com')
                    path = packet.string().decode()
                    fields = ('bsize', 'frsize', 'blocks', 'bfree', 'bavail', 'files', 'ffree',
                              'favail', 'fsid', 'flag', 'namemax')
                    peer.packet(bytes([sftp.EXTENDED_REPLY]) + number(rid)
                                + struct.pack('>11Q', *(snap['vfs'][path][f] for f in fields)))
                    return True
                if kind == sftp.REALPATH:
                    path = packet.string()
                    peer.packet(bytes([sftp.NAME]) + number(rid) + number(1)
                                + string(path) + string('') + number(0))
                    return True
                if kind == sftp.LSTAT:
                    reads.append(packet.string().decode())
                packet.data.seek(at)
                return False

            session, peer = self.batch_session(files=files, names=names, request_hook=metadata,
                                              raw_version=number(len(version)) + version)
            if not batching:
                session.read_pseudo_many = None
            sample = hm.take_sample(session, PID, PATHS, clock=Clock())
            sample.pop('times')  # Actual pipe arrival times differ between runs.
            samples.append(sample)
            self.assertEqual(len(reads), 110)
            self.assertEqual(len(set(reads)), 110)
            self.assertEqual(peer.handles, {})
            rounds.append(peer.round_trips)
        self.assertEqual(samples[0], samples[1])
        self.assertEqual(rounds[0], 659)  # 108 complete reads, two missing files, nine metadata waits.
        self.assertLessEqual(rounds[1], 40)
        self.assertEqual(rounds[1], 39)

    def test_empty_data_is_a_per_file_error_and_read_status_errors_are_isolated(self):
        def inject(peer, kind, rid, packet):
            if kind != sftp.READ:
                return False
            at = packet.data.tell()
            path = peer.handles[packet.string()]
            if path == '/proc/empty':
                peer.packet(bytes([sftp.DATA]) + number(rid) + string(b''))
                return True
            if path == '/proc/denied':
                peer.status(rid, 3)
                return True
            packet.data.seek(at)
            return False

        session, peer = self.batch_session(files=dict.fromkeys(['/proc/empty', '/proc/denied', '/proc/ok'], b'ok'),
                                          request_hook=inject)
        result = session.read_pseudo_many(['/proc/empty', '/proc/denied', '/proc/ok'])
        self.assertEqual(result['/proc/empty'].reason, 'changed')
        self.assertEqual(result['/proc/denied'].reason, 'permission')
        self.assertEqual(result['/proc/ok'], b'ok')
        self.assert_reusable(session, peer)

    def test_protocol_corruption_and_failed_close_retire_the_session(self):
        for bad in ('unknown_id', 'duplicate_id', 'handle', 'attrs', 'close', 'connection_status'):
            def inject(peer, kind, rid, packet):
                if kind == sftp.LSTAT and bad in ('unknown_id', 'duplicate_id', 'attrs', 'connection_status'):
                    if bad == 'connection_status':
                        peer.status(rid, 7)
                    elif bad == 'attrs':
                        peer.packet(bytes([sftp.ATTRS]) + number(rid) + b'\x00')
                    else:
                        reply = bytes([sftp.ATTRS]) + number(rid + int(bad == 'unknown_id')) + peer.attrs('/proc/a')
                        peer.packet(reply)
                        if bad == 'duplicate_id':
                            peer.packet(reply)
                    return True
                if kind == sftp.OPEN and bad == 'handle':
                    peer.packet(bytes([sftp.HANDLE]) + number(rid) + string(b''))
                    return True
                if kind == sftp.CLOSE and bad == 'close':
                    peer.status(rid, 4)
                    return True
                return False

            with self.subTest(bad=bad):
                session, peer = self.session(files={'/proc/a': b'a'}, request_hook=inject)
                with self.assertRaises(sftp.SftpError):
                    session.read_pseudo_many(['/proc/a'])
                self.assertTrue(session._closed.is_set())
                self.assertIsNotNone(peer.poll())

    def test_packet_wait_honors_cancel_keeps_session_and_isolates_late_reply(self):
        # 1. Sign-in wait honors read_cancel promptly and closes the half-open peer.
        init_seen = threading.Event()
        peer = PipeServer(stall=True)
        self.addCleanup(self.check_server, peer)
        orig_read_exact = peer.read_exact

        def spy_read(stream, size):
            data = orig_read_exact(stream, size)
            if size > 4 and data[:1] == bytes([sftp.INIT]):
                init_seen.set()
            return data

        peer.read_exact = spy_read
        cancel = threading.Event()

        def trigger_signin_cancel():
            if init_seen.wait(2):
                cancel.set()

        canceller = threading.Thread(target=trigger_signin_cancel, daemon=True)
        canceller.start()
        started = time.monotonic()
        with self.assertRaises(read_cancel.CancelledRead), read_cancel.scope(cancel):
            sftp.SftpSession(SPEC, _process=peer, packet_timeout=1.5)
        elapsed = time.monotonic() - started
        canceller.join(2)
        self.assertFalse(canceller.is_alive())
        self.assertTrue(init_seen.is_set())
        self.assertLess(elapsed, 1.0)
        self.assertIsNotNone(peer.poll())

        # 2. Mid-request cancel wakes promptly without closing; abandoned reply
        # stays tracked in _waiting, lands in _pending, and never breaks a later
        # stat or read_pseudo_many call.
        in_flight = threading.Event()
        abandoned = []
        emit_late = [None]

        def hook(srv, kind, rid, packet):
            at = packet.data.tell()
            if kind == sftp.LSTAT:
                path = packet.string().decode()
                if path == '/proc/a':
                    abandoned.append(rid)
                    in_flight.set()
                    return True
                if emit_late[0] is not None and path in ('/proc/b', '/proc/c'):
                    late_rid = emit_late[0]
                    emit_late[0] = None
                    srv.packet(bytes([sftp.ATTRS]) + number(late_rid) + srv.attrs('/proc/a'))
            packet.data.seek(at)
            return False

        files = {'/proc/a': b'aaa', '/proc/b': b'bbbbbb', '/proc/c': b'cc'}
        session, peer2 = self.session(files=files, request_hook=hook)
        session.packet_timeout = 1.5
        cancel2 = threading.Event()

        def cancel_when_sent():
            if in_flight.wait(2):
                cancel2.set()

        t = threading.Thread(target=cancel_when_sent, daemon=True)
        t.start()
        started = time.monotonic()
        with self.assertRaises(read_cancel.CancelledRead), read_cancel.scope(cancel2):
            session.lstat('/proc/a')
        elapsed = time.monotonic() - started
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertLess(elapsed, 1.0)
        self.assertFalse(session._closed.is_set())
        rid1 = abandoned[0]
        self.assertIn(rid1, session._waiting)
        self.assertNotIn(rid1, session._pending)

        emit_late[0] = rid1
        attrs = session.lstat('/proc/b')
        self.assertEqual(attrs['size'], len(b'bbbbbb'))
        self.assertIn(rid1, session._waiting)
        self.assertIn(rid1, session._pending)
        self.assertFalse(session._closed.is_set())

        # Late reply arriving during a subsequent read_pseudo_many must not break arrived().
        in_flight.clear()
        cancel3 = threading.Event()
        t2 = threading.Thread(target=lambda: in_flight.wait(2) and cancel3.set(), daemon=True)
        t2.start()
        with self.assertRaises(read_cancel.CancelledRead), read_cancel.scope(cancel3):
            session.lstat('/proc/a')
        t2.join(2)
        self.assertFalse(t2.is_alive())
        rid2 = abandoned[1]
        emit_late[0] = rid2
        batch = session.read_pseudo_many(['/proc/c'])
        self.assertEqual(batch, {'/proc/c': b'cc'})
        self.assertIn(rid2, session._waiting)
        self.assertIn(rid2, session._pending)
        self.assertFalse(session._closed.is_set())

        # 3. read_pseudo_many cancelled while waiting in _packet still drains and closes handles.
        open_seen, in_open_wait, release_open = threading.Event(), threading.Event(), threading.Event()

        def hold_open(srv, kind, rid, packet):
            if kind == sftp.OPEN:
                open_seen.set()
                release_open.wait(2)
            return False

        session3, peer3 = self.session(files={'/proc/x': b'xx', '/proc/ok': b'ok'}, request_hook=hold_open)
        session3.packet_timeout = 1.5
        cancel4 = threading.Event()
        orig_response = session3._response
        seen_open_rids = set()

        def spy_response(rid, expected, **kwargs):
            if expected == sftp.HANDLE:
                if rid in seen_open_rids:
                    # Second call for the same rid is cleanup draining after cancel.
                    release_open.set()
                else:
                    seen_open_rids.add(rid)
                    in_open_wait.set()
            return orig_response(rid, expected, **kwargs)

        t3 = threading.Thread(target=lambda: open_seen.wait(2) and in_open_wait.wait(2) and cancel4.set(), daemon=True)
        t3.start()
        with mock.patch.object(session3, '_response', side_effect=spy_response):
            with self.assertRaises(read_cancel.CancelledRead), read_cancel.scope(cancel4):
                session3.read_pseudo_many(['/proc/x'])
        t3.join(2)
        self.assertFalse(t3.is_alive())
        self.assertTrue(release_open.is_set())
        self.assertEqual(peer3.handles, {})
        self.assertEqual(session3._waiting, set())
        self.assertEqual(session3._pending, {})
        self.assertFalse(session3._closed.is_set())
        self.assertEqual(session3.read_pseudo('/proc/ok'), b'ok')

        # 4. Total packet_timeout stays the same when an unset cancel scope is active.
        session4, peer4 = self.session(files={'/proc/a': b'a'},
                                       request_hook=lambda srv, kind, rid, pkt: kind == sftp.LSTAT)
        session4.packet_timeout = 0.12
        started = time.monotonic()
        with self.assertRaisesRegex(sftp.SftpError, 'timed out'), read_cancel.scope(threading.Event()):
            session4.lstat('/proc/a')
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.10)
        self.assertLess(elapsed, 0.5)
        self.assertTrue(session4._closed.is_set())


class BatchRemote(FakeRemote):
    def __init__(self, case, **kwargs):
        super().__init__(case, **kwargs)
        self.batches, self.serial = [], []

    def read_pseudo_many(self, paths, limit=65536):
        paths = list(paths)
        self.batches.append(paths)
        result = {}
        for path in paths:
            try:
                result[path] = FakeRemote.read_pseudo(self, path, limit)
            except sftp.SftpError as exc:
                result[path] = exc
        return result

    def read_pseudo(self, path, limit=65536):
        self.serial.append(path)
        return super().read_pseudo(path, limit)


class BatchHostTests(unittest.TestCase):
    def test_every_fixture_full_and_single_sections_equal_serial_samples(self):
        cases = [name for name in os.listdir(FIXTURES)
                 if os.path.isfile(os.path.join(FIXTURES, name, 's1.txt'))]
        for case in sorted(cases):
            for sections in [None] + [[section] for section in hm.SECTIONS]:
                for snapshot in (0, 1):
                    with self.subTest(case=case, sections=sections, snapshot=snapshot):
                        serial, batched = FakeRemote(case), BatchRemote(case)
                        serial.index = batched.index = snapshot
                        expected = hm.take_sample(serial, PID, PATHS, clock=Clock(), sections=sections)
                        actual = hm.take_sample(batched, PID, PATHS, clock=Clock(), sections=sections)
                        self.assertEqual(actual, expected)
                        self.assertEqual(set(batched.reads), set(serial.reads))
                        self.assertEqual(len(batched.reads), len(set(batched.reads)))
                        self.assertEqual(batched.listings, serial.listings)
                        self.assertEqual(batched.statvfs_calls, serial.statvfs_calls)

    def test_allowlist_pid_and_budget_gate_prefetch_without_reordering_errors(self):
        remote, clock = BatchRemote('plain_vm'), Clock()
        reader = hm._Reader(remote, PID, clock, 1)
        paths = ['/proc/999/stat', '/etc/passwd', '/proc/../stat', '/proc/stat', '/proc/missing']
        reader.prefetch(paths)
        self.assertEqual(remote.reads, ['/proc/stat'])
        self.assertEqual(reader.unreadable, [])
        clock.sleep(2)
        for path in paths:
            reader.read(path)
        self.assertIsNotNone(reader.read('/proc/stat'))
        self.assertIsNone(reader.read('/proc/meminfo'))
        self.assertEqual(reader.unreadable, [
            {'path': path, 'reason': 'not_allowed'} for path in paths if path != '/proc/stat'
        ] + [{'path': '/proc/meminfo', 'reason': 'deadline'}])
        self.assertEqual(remote.reads, ['/proc/stat'])

    def test_budget_exhausted_before_prefetch_has_identical_results(self):
        serial, batch = FakeRemote('plain_vm'), BatchRemote('plain_vm')
        expected = hm.take_sample(serial, PID, PATHS, clock=Clock(), budget_s=0)
        actual = hm.take_sample(batch, PID, PATHS, clock=Clock(), budget_s=0)
        self.assertEqual(actual, expected)
        self.assertEqual(batch.reads, [])

    def test_first_read_midpoints_use_the_callers_clock_and_not_batch_completion(self):
        clock = Clock(start=1000)
        remote = BatchRemote('plain_vm')
        values = sftp.PseudoReadResults()
        values.update({'/proc/stat': b'cpu 1 2 3 4', '/proc/vmstat': b'pswpout 3'})
        values.read_starts.update({'/proc/stat': 11.0, '/proc/vmstat': 12.0})
        values.read_times.update({'/proc/stat': 13.0, '/proc/vmstat': 14.0})

        def delayed(paths, limit):
            list(paths)
            clock.sleep(10)
            return values

        with mock.patch.object(remote, 'read_pseudo_many', side_effect=delayed), \
                mock.patch.object(hm.time, 'monotonic', return_value=10.0):
            reader = hm._Reader(remote, PID, clock, 15)
            reader.prefetch(['/proc/stat', '/proc/vmstat'])
            reader.read('/proc/vmstat')
            reader.read('/proc/stat')
        self.assertEqual(reader.times, {'/proc/stat': 1002.0, '/proc/vmstat': 1003.0})
        self.assertEqual(clock(), 1010)

    def test_budget_is_rechecked_between_windows_and_completed_reads_are_cached(self):
        clock = Clock()
        remote = BatchRemote('plain_vm')
        paths = ['/proc/%d/task/%d/stat' % (PID, tid) for tid in range(130)]
        calls = []

        def windows(sources, limit):
            result = {}
            sources = iter(sources)
            while True:
                window = list(itertools.islice(sources, 64))
                if not window:
                    return result
                calls.extend(window)
                result.update(dict.fromkeys(window, b'stat'))
                clock.sleep(2)

        with mock.patch.object(remote, 'read_pseudo_many', side_effect=windows):
            reader = hm._Reader(remote, PID, clock, 1)
            reader.prefetch(paths)
        self.assertEqual(calls, paths[:64])
        for path in paths[:64]:
            self.assertEqual(reader.read(path), 'stat')
        for path in paths[64:]:
            self.assertIsNone(reader.read(path))
        self.assertTrue(all(entry['reason'] == 'deadline' for entry in reader.unreadable))
        self.assertEqual(len(reader.unreadable), 66)
        self.assertEqual(remote.reads, [])

    def test_batch_transport_failure_is_not_retried_and_cancellation_escapes(self):
        remote = BatchRemote('plain_vm')
        paths = ['/proc/stat', '/proc/meminfo']

        def fail(sources, limit):
            list(sources)
            raise sftp.SftpError('transport lost')

        with mock.patch.object(remote, 'read_pseudo_many', side_effect=fail):
            reader = hm._Reader(remote, PID, Clock(), 15)
            reader.prefetch(paths)
            for path in reversed(paths):
                self.assertIsNone(reader.read(path))
        self.assertEqual(reader.unreadable, [{'path': path, 'reason': 'io'} for path in reversed(paths)])
        self.assertEqual(remote.reads, [])
        with mock.patch.object(remote, 'read_pseudo_many', side_effect=read_cancel.CancelledRead):
            with self.assertRaises(read_cancel.CancelledRead):
                hm._Reader(remote, PID, Clock(), 15).prefetch(paths)


if __name__ == '__main__':
    unittest.main()
