"""Pipe worker failures must not turn partial client output into success."""
import io
import threading
import time
import types
import unittest
from unittest import mock

from myflames import connector
from myflames.connector import ConnectorError


class WorkerAbort(BaseException):
    """Exercise exceptions outside Exception without interrupting the harness."""


class FailingReader(io.BytesIO):
    def __init__(self, first_chunk, error):
        super().__init__(first_chunk)
        self.error = error
        self.reads = 0

    def read(self, size=-1):
        self.reads += 1
        if self.reads > 1:
            raise self.error
        return super().read(size)


class FailingWriter(io.BytesIO):
    def __init__(self, error):
        super().__init__()
        self.error = error

    def write(self, data):
        raise self.error


class ReaderErrorTests(unittest.TestCase):
    def run_after_exit(self, stdout=None, stderr=None, stdin=None, returncode=0, **options):
        """Finish actual pipe threads after the loop check and process exit.

        The gate, rather than scheduling delays, determines the outcome.
        Wait timeouts only bound a broken test harness; they cannot make a
        successful test pass. No child process or database is started.
        """
        proc = mock.Mock()
        proc.stdout = io.BytesIO(b'complete stdout\n') if stdout is None else stdout
        proc.stderr = io.BytesIO(b'complete stderr\n') if stderr is None else stderr
        proc.stdin = stdin
        proc.returncode = returncode
        proc.poll.return_value = returncode
        proc.wait.return_value = returncode
        release = threading.Event()
        workers = []
        uncaught = []
        main_calls = []
        real_thread = threading.Thread
        real_monotonic = time.monotonic

        def worker(target, args=(), daemon=None):
            def gated():
                try:
                    if not release.wait(5):
                        raise AssertionError('main loop did not release pipe workers')
                    target(*args)
                except BaseException as exc:
                    uncaught.append(exc)

            thread = real_thread(target=gated, daemon=daemon)
            workers.append(thread)
            return thread

        def monotonic():
            if threading.current_thread() is threading.main_thread():
                main_calls.append(None)
                if len(main_calls) == 2:
                    self.assertIsNotNone(proc.returncode)
                    release.set()
                    for thread in workers:
                        thread.join(timeout=5)
                        self.assertFalse(thread.is_alive(), 'pipe worker did not finish')
            return real_monotonic()

        try:
            with mock.patch.object(connector.subprocess, 'Popen', return_value=proc), \
                    mock.patch.object(connector.threading, 'Thread', side_effect=worker), \
                    mock.patch.object(connector, 'time', types.SimpleNamespace(monotonic=monotonic)):
                return connector._run_bounded(['fake-client'], timeout=30, **options)
        finally:
            release.set()
            for thread in workers:
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive(), 'test left a pipe worker running')
            self.assertGreaterEqual(len(main_calls), 2)
            self.assertEqual(uncaught, [], 'pipe worker let an exception escape')
            self.assertTrue(proc.stdout.closed)
            self.assertTrue(proc.stderr.closed)
            if stdin is not None:
                self.assertTrue(stdin.closed)
            proc.kill.assert_not_called()

    def test_stdout_value_error_after_first_chunk_is_unknown(self):
        pipe = FailingReader(b'partial stdout\n', ValueError('pipe is unusable'))
        with self.assertRaisesRegex(ConnectorError, 'output was not read completely.*outcome is unknown'):
            self.run_after_exit(stdout=pipe)
        self.assertEqual(pipe.reads, 2)

    def test_reader_base_exception_and_memory_error_are_unknown_on_both_pipes(self):
        for stream in ('stdout', 'stderr'):
            for error in (WorkerAbort('reader stopped'), MemoryError('allocation failed')):
                with self.subTest(stream=stream, error=type(error).__name__):
                    pipe = FailingReader(b'partial output\n', error)
                    with self.assertRaisesRegex(ConnectorError,
                                                'output was not read completely.*outcome is unknown'):
                        self.run_after_exit(**{stream: pipe})
                    self.assertEqual(pipe.reads, 2)

    def test_reader_os_error_keeps_existing_message(self):
        with self.assertRaises(ConnectorError) as raised:
            self.run_after_exit(stdout=FailingReader(b'partial\n', OSError('read failed')))
        self.assertEqual(str(raised.exception),
                         'Lost connection to the MySQL client while reading; the outcome is unknown.')

    def test_tail_start_runtime_error_is_unknown(self):
        callback = mock.Mock(side_effect=RuntimeError('tail callback failed'))
        with self.assertRaisesRegex(ConnectorError, 'output was not read completely.*outcome is unknown'):
            self.run_after_exit(stdout=io.BytesIO(b'prefix\nTAIL\nremaining output\n'),
                                tail_timeout=('TAIL', 30), on_tail_start=callback)
        callback.assert_called_once_with()

    def test_tail_marker_search_type_error_is_unknown(self):
        marker = mock.Mock()
        marker.search.side_effect = TypeError('marker cannot search this buffer')
        with mock.patch.object(connector.re, 'compile', return_value=marker):
            with self.assertRaises(ConnectorError) as raised:
                self.run_after_exit(tail_timeout=('TAIL', 30))
        self.assertIn('output was not read completely', str(raised.exception))
        self.assertIn('outcome is unknown', str(raised.exception))
        marker.search.assert_called_once()

    def test_sender_runtime_error_and_base_exception_are_unknown(self):
        for error in (RuntimeError('send failed'), WorkerAbort('sender stopped'), OSError('send failed')):
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(ConnectorError) as raised:
                    self.run_after_exit(stdin=FailingWriter(error), input=b'SELECT 1;')
                self.assertEqual(str(raised.exception),
                                 'Lost connection to the MySQL client while sending SQL; '
                                 'the outcome is unknown.')

    def test_sender_broken_pipe_preserves_client_returncode_and_stderr(self):
        result = self.run_after_exit(stdin=FailingWriter(BrokenPipeError()), input=b'SELECT 1;',
                                     returncode=7, stderr=io.BytesIO(b'client rejected input\n'))
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, b'complete stdout\n')
        self.assertEqual(result.stderr, b'client rejected input\n')

    def test_output_callback_runtime_error_does_not_interrupt_run(self):
        callback = mock.Mock(side_effect=RuntimeError('display unavailable'))
        result = self.run_after_exit(on_output=callback)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b'complete stdout\n')
        self.assertEqual(result.stderr, b'complete stderr\n')
        self.assertCountEqual(callback.call_args_list,
                              [mock.call('stdout', b'complete stdout\n'),
                               mock.call('stderr', b'complete stderr\n')])


if __name__ == '__main__':
    unittest.main()
