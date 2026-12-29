"""Pipe transport tests for pseudo-file reads and OpenSSH statvfs."""
import stat
import struct
import threading
import time
from unittest import mock

from myflames import read_cancel, sftp
from test_sftp import Isolated, number, string


class TestPseudoFiles(Isolated):
    PATH = '/proc/123/status'

    def zero_size(self, server):
        original = server.attrs

        def attrs(path, extended=False):
            value = original(path, extended)
            return value[:4] + struct.pack('>Q', 0) + value[12:]
        server.attrs = attrs

    def test_size_zero_is_read_through_eof_after_short_chunks(self):
        session, server = self.session(files={self.PATH: b'abcdef'}, short_read=2)
        self.zero_size(server)
        self.assertEqual(session.read_pseudo(self.PATH), b'abcdef')
        self.assertEqual([k for k, _ in server.calls], [7, 3, 8, 5, 5, 5, 5, 4])
        self.assertEqual(server.handles, {})

    def cancelled_on(self, stalled, read):
        """Seconds a cancelled read still takes when the link goes silent at request *stalled*."""
        cancel = threading.Event()

        def silent(server, kind, rid, packet):
            if cancel.is_set():
                return True
            if kind == stalled:
                threading.Timer(.05, cancel.set).start()
                cancel.wait(5)
                return True
            return False

        session, _server = self.session(files={self.PATH: b'abcdef'}, request_hook=silent)
        session.packet_timeout = 30
        with mock.patch.object(sftp, 'CANCEL_CLEANUP_S', .2), read_cancel.scope(cancel):
            begun = time.monotonic()
            with self.assertRaises(read_cancel.CancelledRead):
                read(session)
        self.assertTrue(session._closed.is_set(), 'a session that owes replies is never used again')
        self.assertEqual(session.packet_timeout, 30)
        return time.monotonic() - begun

    def test_stop_never_waits_for_a_link_that_went_silent(self):
        for stalled in (7, 3, 8, 5, 4):
            with self.subTest(stalled=stalled, read='many'):
                self.assertLess(self.cancelled_on(stalled, lambda session: session.read_pseudo_many([self.PATH])), 3)
        for stalled in (8, 5, 4):  # 4: Stop comes when the read is already closing its file.
            with self.subTest(stalled=stalled, read='one'):
                self.assertLess(self.cancelled_on(stalled, lambda session: session.read_pseudo(self.PATH)), 3)

    def test_replies_that_trickle_in_after_a_stop_share_one_limit(self):
        cancel, answered = threading.Event(), []

        def slow(server, kind, rid, packet):
            if kind in (5, 4):
                threading.Timer(.05, cancel.set).start()
                cancel.wait(5)
                time.sleep(.15)
                answered.append(kind)
                server.status(rid, 1 if kind == 5 else 0)
                return True
            return False

        session, _server = self.session(files={self.PATH: b'abcdef'}, request_hook=slow)
        session.packet_timeout = 30
        with mock.patch.object(sftp, 'CANCEL_CLEANUP_S', .2), read_cancel.scope(cancel):
            with self.assertRaises(read_cancel.CancelledRead):
                session.read_pseudo(self.PATH)
        self.assertTrue(session._closed.is_set())

    def test_a_stop_answered_in_time_keeps_the_session(self):
        cancel = threading.Event()

        def stop(server, kind, rid, packet):
            if kind == 5:
                cancel.set()
            return False

        for read in (lambda s: s.read_pseudo(self.PATH), lambda s: s.read_pseudo_many([self.PATH])):
            cancel.clear()
            session, server = self.session(files={self.PATH: b'abcdef'}, request_hook=stop)
            with read_cancel.scope(cancel), self.assertRaises(read_cancel.CancelledRead):
                read(session)
            self.assertFalse(session._closed.is_set())
            self.assertEqual((server.handles, session._waiting, session._pending), ({}, set(), {}))
            self.assertEqual(session.read_pseudo(self.PATH), b'abcdef')

    def test_stop_never_waits_for_a_request_that_cannot_be_sent(self):
        session, _server = self.session(files={self.PATH: b'abcdef'})
        session.packet_timeout, cancel, held = 30, threading.Event(), []

        def hold(item):  # The writer never gets it: a full pipe.
            held.append(item)
            threading.Timer(.05, cancel.set).start()

        with mock.patch.object(session._outgoing, 'put', hold), mock.patch.object(sftp, 'CANCEL_CLEANUP_S', .2), \
                read_cancel.scope(cancel):
            begun = time.monotonic()
            with self.assertRaises((read_cancel.CancelledRead, sftp.SftpError)):
                session.read_pseudo_many([self.PATH])
            self.assertLess(time.monotonic() - begun, 3)
        self.assertEqual(len(held), 1)
        self.assertTrue(session._closed.is_set())

    def test_limit_is_inclusive_and_checked_with_one_byte_probe(self):
        for data, limit, expected in ((b'abc', 3, b'abc'), (b'', 0, b''), (b'abcd', 3, None), (b'a', 0, None)):
            with self.subTest(data=data, limit=limit):
                session, server = self.session(files={self.PATH: data})
                self.zero_size(server)
                if expected is None:
                    with self.assertRaises(sftp.SftpError) as caught:
                        session.read_pseudo(self.PATH, limit)
                    self.assertEqual(caught.exception.reason, 'too_large')
                else:
                    self.assertEqual(session.read_pseudo(self.PATH, limit), expected)
                self.assertEqual(server.handles, {})

    def test_nonregular_before_and_after_open_is_refused(self):
        for stage in (7, 8):
            def change(server, kind, rid, packet):
                if kind == stage:
                    server.modes[self.PATH] = stat.S_IFIFO | 0o600
                return False
            with self.subTest(stage=stage):
                session, server = self.session(files={self.PATH: b'abc'}, request_hook=change)
                with self.assertRaises(sftp.SftpError) as caught:
                    session.read_pseudo(self.PATH)
                self.assertEqual(caught.exception.reason, 'not_regular')
                self.assertEqual(server.handles, {})

    def test_eof_after_partial_data_returns_data(self):
        def reply(server, kind, rid, packet):
            if kind == 5:
                packet.string()
                offset = packet.uint64()
                if offset:
                    server.status(rid, 1, 'End of file')
                else:
                    server.packet(bytes([103]) + number(rid) + string(b'ab'))
                return True
            return False
        session, server = self.session(files={self.PATH: b'abcd'}, request_hook=reply)
        self.assertEqual(session.read_pseudo(self.PATH), b'ab')
        self.assertEqual(server.handles, {})

    def test_statvfs_requires_advertisement(self):
        session, server = self.session()
        with self.assertRaises(sftp.SftpError) as caught:
            session.statvfs('/')
        self.assertEqual(caught.exception.reason, 'unsupported')
        self.assertEqual(server.calls, [])

    def test_statvfs_decodes_all_fields(self):
        version = bytes([2]) + number(3) + string('statvfs@openssh.com') + string('2')
        def reply(server, kind, rid, packet):
            if kind == 200:
                self.assertEqual(packet.string(), b'statvfs@openssh.com')
                self.assertEqual(packet.string(), b'/data')
                server.packet(bytes([201]) + number(rid) + struct.pack('>11Q', *range(1, 12)))
                return True
            return False
        session, _ = self.session(raw_version=number(len(version)) + version, request_hook=reply)
        self.assertEqual(session.statvfs('/data'), dict(zip(
            ('bsize', 'frsize', 'blocks', 'bfree', 'bavail', 'files', 'ffree',
             'favail', 'fsid', 'flag', 'namemax'), range(1, 12))))
