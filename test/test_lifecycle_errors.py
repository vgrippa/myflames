"""Paired tests for lifecycle MySQL Shell Python-mode validation, error parsing,
redaction, CRLF stderr handling, and handbook Python forms.

All child processes and files stay inside TemporaryDirectory; no live database
server, real user ~/.myflames, or keychain is touched.
"""
import io
import json
import os
from pathlib import Path
import re
import secrets
import socket
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from _client_tools_fixture import private_client_dir
from test_lifecycle import CONNECTION, ReplayConnection, server_variables

from myflames import client_tools, cluster_shell, connector, lifecycle as lc


class LoneSurrogateRefusalTests(unittest.TestCase):
    """Lone surrogates are refused at plan time before any tool runs."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='lc-surr-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.conn = ReplayConnection()
        self.tools = {
            'tools': {
                'mysqlsh': {
                    'available': True, 'deprecated': False, 'path': str(self.root / 'mysqlsh'),
                    'realpath': str(self.root / 'mysqlsh'), 'version': 'mysqlsh Ver 9.6.0',
                    'version_tuple': [9, 6, 0], 'engine': 'mysql',
                },
                'mysqldump': {
                    'available': True, 'deprecated': False, 'path': str(self.root / 'mysqldump'),
                    'realpath': str(self.root / 'mysqldump'), 'version': 'mysqldump Ver 8.4.3',
                    'version_tuple': [8, 4, 3], 'engine': 'mysql',
                },
            }
        }

    def _make_valid_dump(self, scope=None, extra_file=None):
        folder = self.root / 'valid-dump'
        folder.mkdir(exist_ok=True)
        done = folder / '@.done.json'
        done.write_text('{}', encoding='utf-8')
        import hashlib
        digest = hashlib.sha256(done.read_bytes()).hexdigest()
        files = [{'path': '@.done.json', 'size_bytes': done.stat().st_size, 'sha256': digest}]
        if extra_file is not None:
            files.append(extra_file)
        manifest = {
            'schema_version': 'lifecycle-manifest-1.0',
            'source': {
                'engine': 'mysql', 'flavor': 'mysql', 'product': 'MySQL', 'version': '8.4.3',
                'identity': {
                    'server_uuid': 'source-uuid', 'server_id': '99', 'hostname': 'source',
                    'port': '3306', 'version': '8.4.3', 'datadir': '/src/', 'socket': '/src/s.sock',
                },
            },
            'scope': scope if scope is not None else {'schemas': ['app'], 'tables': ['t']},
            'tool': {'name': 'mysqlsh', 'version': 'mysqlsh Ver 9.6.0'},
            'options': {'structure_only': False},
            'files': files,
            'samples': [],
            'object_catalog': [],
            'verification': [],
            'complete': True,
        }
        # json.dumps with ensure_ascii=True preserves surrogate escapes when testing manifest refusal.
        (folder / lc.MANIFEST).write_text(json.dumps(manifest), encoding='utf-8')
        return folder

    def test_shell_literal_refuses_lone_surrogates(self):
        for bad in ('bad\udc80', 'high\ud800', 'pair\ud83d\udd25', ['ok', 'bad\udc80'],
                    {'k': 'bad\udc80'}, {'bad\udc80': 'v'}):
            with self.subTest(bad=repr(bad)), self.assertRaisesRegex(ValueError, 'UTF-8'):
                lc._shell_literal(bad)

    def test_prepare_dump_refuses_lone_surrogates_before_any_tool_runs(self):
        with mock.patch.object(lc, '_invoke', side_effect=AssertionError('tool must not run')):
            with self.assertRaisesRegex(ValueError, 'UTF-8'):
                lc.prepare_dump(self.conn, CONNECTION, str(self.root / 'bad\udc80'),
                                schemas=['app'], tools=self.tools)
            with self.assertRaisesRegex(ValueError, 'UTF-8'):
                lc.prepare_dump(self.conn, CONNECTION, str(self.root / 'ok-dir'),
                                schemas=['app\udc80'], tools=self.tools)
            with self.assertRaisesRegex(ValueError, 'UTF-8'):
                lc.prepare_dump(self.conn, CONNECTION, str(self.root / 'ok-dir'),
                                schemas=['app'], tables=['t\ud800'], tools=self.tools)
            real = os.path.realpath
            with mock.patch.object(lc.os.path, 'realpath',
                                   side_effect=lambda p: str(self.root / 'resolved\udc80')
                                   if str(p) == str(self.root) else real(p)):
                with self.assertRaisesRegex(ValueError, 'UTF-8'):
                    lc.prepare_dump(self.conn, CONNECTION, str(self.root / 'ok-dir'),
                                    schemas=['app'], tools=self.tools)

    def test_prepare_restore_and_dump_info_refuse_lone_surrogates_before_any_tool_runs(self):
        valid = self._make_valid_dump()
        with mock.patch.object(lc, '_invoke', side_effect=AssertionError('tool must not run')):
            with self.assertRaisesRegex(lc.Refused, 'UTF-8'):
                lc.prepare_restore(self.conn, CONNECTION, str(self.root / 'bad\udc80'), tools=self.tools)
            with self.assertRaisesRegex(lc.Refused, 'UTF-8'):
                lc.dump_info(str(self.root / 'bad\udc80'))
            with self.assertRaisesRegex(ValueError, 'UTF-8'):
                lc.prepare_restore(self.conn, CONNECTION, str(valid),
                                   staging_directory=str(self.root / 'stage\udc80'), tools=self.tools)
            with self.assertRaisesRegex(ValueError, 'UTF-8'):
                lc.prepare_restore(self.conn, CONNECTION, str(valid),
                                   schema='target\udc80', tools=self.tools)
            real = os.path.realpath
            with mock.patch.object(lc.os.path, 'realpath',
                                   side_effect=lambda p: str(self.root / 'resolved\udc80')
                                   if str(p) == str(valid) else real(p)):
                with self.assertRaisesRegex(lc.Refused, 'UTF-8'):
                    lc.prepare_restore(self.conn, CONNECTION, str(valid), tools=self.tools)

        # Surrogates inside a manifest (scope names or file record paths) are refused too.
        bad_scope = self._make_valid_dump(scope={'schemas': ['app\udc80'], 'tables': []})
        with mock.patch.object(lc, '_invoke', side_effect=AssertionError('tool must not run')):
            with self.assertRaises(lc.Refused):
                lc.prepare_restore(self.conn, CONNECTION, str(bad_scope), tools=self.tools)

        bad_file = self._make_valid_dump(
            extra_file={'path': 'bad\udc80.tsv', 'size_bytes': 0, 'sha256': '0' * 64})
        with mock.patch.object(lc, '_invoke', side_effect=AssertionError('tool must not run')):
            with self.assertRaises(lc.Refused):
                lc.prepare_restore(self.conn, CONNECTION, str(bad_file), tools=self.tools)

    def test_upgrade_check_refuses_lone_surrogate_config_path_before_shell_runs(self):
        conn = ReplayConnection(server_variables(version='8.0.36'))
        with mock.patch.object(lc, '_invoke', side_effect=AssertionError('tool must not run')):
            with self.assertRaisesRegex(ValueError, 'UTF-8'):
                lc.upgrade_check(conn, '8.4.0', CONNECTION, tools=self.tools,
                                 config_path=str(self.root / 'my\udc80.cnf'))


class ToolErrorCodeTests(unittest.TestCase):
    """_tool_error_code reads every Shell and classic-client error form."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='lc-code-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.bin = self.root / 'bin'
        private_client_dir(self.bin)

    def _run_stderr_job(self, raw_bytes, password):
        script = 'import sys\nsys.stderr.buffer.write(%r)\nsys.exit(1)\n' % (raw_bytes,)
        codes = []

        def work(job):
            try:
                if os.name == 'nt':
                    real_popen = lc.subprocess.Popen
                    with mock.patch('myflames.connector.checked_program', side_effect=lambda p, **kw: p), \
                            mock.patch.object(lc.subprocess, 'Popen',
                                              side_effect=lambda argv, **kw: real_popen(
                                                  [sys.executable, '-c', script], **kw)):
                        return job.process_tool([str(self.bin / 'test-tool')], dict(os.environ))
                tool = self.bin / 'test-tool'
                tool.write_text('#!' + sys.executable + '\n' + script, encoding='utf-8')
                tool.chmod(0o700)
                return job.process_tool([str(tool)], dict(os.environ))
            except lc.LifecycleError as exc:
                codes.append(exc.server_error_code)
                raise

        job = lc.LifecycleJob('dump', work, dict(CONNECTION, password=password))
        return job.run(), codes

    def test_tool_error_code_reads_all_shell_and_classic_forms(self):
        cases = (
            # Python exception summaries
            ('Traceback (most recent call last):\n'
             '  File "<string>", line 2, in <module>\n'
             'mysqlsh.DBError: MySQL Error (1045): Access denied for user\n', 1045),
            ('Traceback (most recent call last):\n'
             '  File "<string>", line 2, in <module>\n'
             'mysqlsh.DBError: MySQL Error (2003): Can\'t connect to MySQL server\n', 2003),
            ('Traceback (most recent call last):\n'
             '  File "<string>", line 2, in <module>\n'
             'mysqlsh.Error: Shell Error (53000): Could not dump table\n', 53000),
            ('Traceback (most recent call last):\n'
             '  File "<string>", line 2, in <module>\n'
             'mysqlsh.Error: Shell Error: Could not dump table\n', None),
            # Shell connection-setup and CLI upgrade-check forms
            ('ERROR: MySQL Error 2002 (HY000): Can\'t connect to local MySQL server through socket \'/tmp/s\' (2)\n', 2002),
            ('\x1b[31mERROR: \x1b[0mMySQL Error 2003 (HY000): Can\'t connect to MySQL server on \'127.0.0.1:3306\'\n', 2003),
            ('MySQL Error 2003 (HY000): Can\'t connect to MySQL server on \'127.0.0.1:3306\' (61)\n', 2003),
            ('MySQL Error 2003: Can\'t connect to MySQL server\n', 2003),
            ('ERROR: MySQL Error 1045 (28000): Access denied for user \'operator\'@\'localhost\'\n', 1045),
            ('ERROR: MySQL Error 2006: MySQL server has gone away\n', 2006),
            ('ERROR: Error 2002: Can\'t connect to local MySQL server\n', 2002),
            ('ERROR: 2003 (HY000): Can\'t connect to MySQL server\n', 2003),
            ('Creating a session to \'operator@error-host:3306\'\n'
             'ERROR: MySQL Error 2003 (HY000): Can\'t connect to MySQL server\n', 2003),
            # Classic clients
            ('ERROR 2002 (HY000): Can\'t connect to local MySQL server through socket \'/tmp/mysql.sock\' (2)\n', 2002),
            ('ERROR 2003 (HY000): Can\'t connect to MySQL server on \'127.0.0.1:3306\' (111)\n', 2003),
            ('ERROR 1045 (28000): Access denied for user \'operator\'@\'localhost\' (using password: YES)\n', 1045),
            ('ERROR 2003: Cannot connect\n', 2003),
            ('ERROR 3707 (HY000) at line 2: Restart server failed\n', 3707),
            # Chained Python traceback: earlier code must not override final non-coded exception
            ('Traceback (most recent call last):\n'
             '  File "<string>", line 2, in <module>\n'
             'mysqlsh.DBError: MySQL Error (2003): earlier connection error\n\n'
             'During handling of the above exception, another exception occurred:\n\n'
             'Traceback (most recent call last):\n'
             '  File "<string>", line 4, in <module>\n'
             'RuntimeError: wrapper failure\n', None),
        )
        for stderr, expected in cases:
            with self.subTest(stderr=stderr.splitlines()[-1]):
                self.assertEqual(lc._tool_error_code(stderr), expected)

    def test_shell_connection_setup_errors_classify_as_connection_category(self):
        cases = (
            (b"ERROR: MySQL Error 2002 (HY000): Can't connect via socket\n", 2002),
            (b"MySQL Error 2003 (HY000): Can't connect to MySQL server\n", 2003),
            (b"\x1b[31mERROR: \x1b[0mMySQL Error 1045 (28000): Access denied\n", 1045),
            (b"ERROR: 2003 (HY000): Can't connect\n", 2003),
            (b"ERROR 2002 (HY000): Can't connect to local MySQL server\n", 2002),
        )
        for raw, expected_code in cases:
            with self.subTest(code=expected_code, raw=raw):
                # Also verify error code extraction survives password overlapping the numeric code.
                result, codes = self._run_stderr_job(raw, str(expected_code))
                self.assertEqual(codes, [expected_code])
                self.assertEqual(result['state'], 'failed')
                self.assertEqual(result['result']['failure_category'], 'connection')
                self.assertNotIn(str(expected_code), result['error'])
                self.assertIn('[redacted]', result['error'])


class ToolErrorRedactionAndTracebackTests(unittest.TestCase):
    """Whole-stderr redaction, repr/option-file escapes, colon-less/SyntaxError, and CRLF."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='lc-err-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.bin = self.root / 'bin'
        private_client_dir(self.bin)

    def _run_process_tool_error(self, raw_bytes, password):
        script = 'import sys\nsys.stderr.buffer.write(%r)\nsys.exit(1)\n' % (raw_bytes,)
        job = lc.LifecycleJob('dump', lambda j: None, dict(CONNECTION, password=password))
        if os.name == 'nt':
            real_popen = lc.subprocess.Popen
            with mock.patch('myflames.connector.checked_program', side_effect=lambda p, **kw: p), \
                    mock.patch.object(lc.subprocess, 'Popen',
                                      side_effect=lambda argv, **kw: real_popen(
                                          [sys.executable, '-c', script], **kw)):
                with self.assertRaises(lc.LifecycleError) as caught:
                    job.process_tool([str(self.bin / 'test-tool')], dict(os.environ))
        else:
            tool = self.bin / 'test-tool'
            tool.write_text('#!' + sys.executable + '\n' + script, encoding='utf-8')
            tool.chmod(0o700)
            with self.assertRaises(lc.LifecycleError) as caught:
                job.process_tool([str(tool)], dict(os.environ))
        return caught.exception

    def test_tool_error_line_redacts_edge_spaces_tabs_newlines_nbsp_and_lsep(self):
        passwords = (
            (' secret', ('secret',)),
            ('secret ', ('secret',)),
            (' secret ', ('secret',)),
            ('\tsecret\t', ('secret',)),
            ('part1\npart2', ('part1', 'part2')),
            ('secret\n', ('secret',)),
            ('\u00a0secret\u00a0', ('secret',)),
            ('part1\u2028part2', ('part1', 'part2')),
            ('\u2028secret\u2028', ('secret',)),
        )
        templates = (
            'ERROR: bad value %s\n',
            '%s failed\n',
            'ERROR: bad value %s at STDIN:2\n',
            'Traceback (most recent call last):\n'
            '  File "<string>", line 2, in <module>\n'
            'ValueError: bad value %s\n',
        )
        for password, fragments in passwords:
            for template in templates:
                stderr = template % password
                with self.subTest(password=repr(password), template=template.splitlines()[0]):
                    line = lc.tool_error_line(stderr, (password,))
                    self.assertIn('[redacted]', line)
                    self.assertNotIn(password, line)
                    for fragment in fragments:
                        self.assertNotIn(fragment, line)

    def test_safe_redacts_python_repr_and_option_file_escapes(self):
        cases = (
            # Python repr() with non-ASCII + newline/tab (raw UTF-8 + \n/\t)
            ('café\n\tsecret', repr('café\n\tsecret')[1:-1], 'secret'),
            # Python ascii() with Latin-1 hex escape + newline
            ('café\nsecret', ascii('café\nsecret')[1:-1], 'secret'),
            # Python repr() with unescaped double quote + newline
            ('a"b\nc-secret', repr('a"b\nc-secret')[1:-1], 'secret'),
            # Python repr() with single quote + double quote + newline
            ('a\'b"c\nd-secret', repr('a\'b"c\nd-secret')[1:-1], 'secret'),
            # Python repr() with single quote + newline (both double- and single-quoted forms)
            ("a'b\nc-secret", repr("a'b\nc-secret")[1:-1], 'secret'),
            ("a'b\nc-secret", "a\\'b\\nc-secret", 'secret'),
            # Python repr() for \x07, \b (\x08), \f (\x0c)
            ('bell\x07bs\x08ff\x0csecret', repr('bell\x07bs\x08ff\x0csecret')[1:-1], 'secret'),
            # Python repr() for U+00A0 (\xa0) and U+2028 (\u2028)
            ('\u00a0secret\u2028tail', repr('\u00a0secret\u2028tail')[1:-1], 'secret'),
            # Option-file escape as written by _credential_file (\\, \", \n, \r, \t, \b, raw non-ASCII/\f/\x07)
            ('opt\\q"nl\ncr\rtab\tbs\bff\fbel\x07café',
             lc._option_file_escape('opt\\q"nl\ncr\rtab\tbs\bff\fbel\x07café'), 'café'),
            # Option-file escape with single quote, \f, \x07 and \a escapes
            ('opt\'q"nl\ntab\tbs\bff\fbel\x07secret',
             r'opt\'q\"nl\ntab\tbs\bff\fbel\x07secret', 'secret'),
            ('opt\'q"nl\ntab\tbs\bff\fbel\x07secret',
             r'opt\'q\"nl\ntab\tbs\bff\fbel\asecret', 'secret'),
            # JSON with ensure_ascii=False (raw non-ASCII + \b, \f, \u0007)
            ('café\b\f\x07secret', json.dumps('café\b\f\x07secret', ensure_ascii=False)[1:-1], 'secret'),
        )
        for password, echoed, marker in cases:
            with self.subTest(password=repr(password), echoed=repr(echoed)):
                redacted = lc._safe('Error value: ' + echoed, (password,))
                self.assertIn('[redacted]', redacted)
                self.assertNotIn(echoed, redacted)
                self.assertNotIn(marker, redacted)

        # Verify actual _credential_file encoding matches _safe redaction.
        secret = 'opt\\q"nl\ncr\rtab\tbs\bff\fbel\x07café'
        tool = {'path': str(self.bin / 'mysqlsh'), 'name': 'mysqlsh', 'engine': 'mysql'}
        with lc._credentials(dict(CONNECTION, password=secret), tool) as (argv, unused):
            cnf_text = Path(argv[1].split('=', 1)[1]).read_text(encoding='utf-8')
        self.assertIn('password="', cnf_text)
        scrubbed = lc._safe(cnf_text, (secret,))
        self.assertNotIn('café', scrubbed)
        self.assertIn('password="[redacted]"', scrubbed)

        # _safe must not raise even if a password contains a lone surrogate.
        self.assertEqual(lc._safe('bad val\udc80 here', ('val\udc80',)), 'bad [redacted] here')

    def test_tool_error_line_handles_colonless_exceptions_and_headerless_syntax_error(self):
        cases = (
            # Colon-less KeyboardInterrupt with no error words in frames
            ('Traceback (most recent call last):\n'
             '  File "<string>", line 2, in <module>\n'
             '    util.dump_schemas(["app"], "/backup", {})\n'
             'KeyboardInterrupt\n', 'KeyboardInterrupt'),
            # Colon-less KeyboardInterrupt with error words in filename and source
            ('Traceback (most recent call last):\n'
             '  File "error-handler.py", line 2, in <module>\n'
             '    raise RuntimeError("error word in source")\n'
             'KeyboardInterrupt\n', 'KeyboardInterrupt'),
            # Chained exception ending in colon-less KeyboardInterrupt
            ('Traceback (most recent call last):\n'
             '  File "<string>", line 2, in <module>\n'
             '    raise RuntimeError("earlier error")\n'
             'RuntimeError: earlier error\n\n'
             'During handling of the above exception, another exception occurred:\n\n'
             'Traceback (most recent call last):\n'
             '  File "<string>", line 4, in <module>\n'
             '    raise KeyboardInterrupt\n'
             'KeyboardInterrupt\n', 'KeyboardInterrupt'),
            # Chained exception ending in colon-less ValueError
            ('Traceback (most recent call last):\n'
             '  File "<string>", line 2, in <module>\n'
             'RuntimeError: earlier\n\n'
             'The above exception was the direct cause of the following exception:\n\n'
             'Traceback (most recent call last):\n'
             '  File "<string>", line 4, in <module>\n'
             'ValueError\n', 'ValueError'),
            # Headerless SyntaxError with error words in file and source line
            ('  File "error-script.py", line 1\n'
             '    bad_error_call(\n'
             '                   ^\n'
             'SyntaxError: \'(\' was never closed\n', 'SyntaxError: \'(\' was never closed'),
            # Headerless IndentationError
            ('  File "<string>", line 2\n'
             '    error_line()\n'
             '    ^^^^^^^^^^^^\n'
             'IndentationError: unexpected indent\n', 'IndentationError: unexpected indent'),
            # Headerless colon-less SyntaxError
            ('  File "<string>", line 1\n'
             '    bad(\n'
             '       ^\n'
             'SyntaxError\n', 'SyntaxError'),
            # Chained exception ending in headerless SyntaxError
            ('Traceback (most recent call last):\n'
             '  File "<string>", line 1, in <module>\n'
             'RuntimeError: earlier\n\n'
             'During handling of the above exception, another exception occurred:\n\n'
             '  File "<string>", line 1\n'
             '    bad(\n'
             '       ^\n'
             'SyntaxError: invalid syntax\n', 'SyntaxError: invalid syntax'),
        )
        for stderr, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(lc.tool_error_line(stderr), expected)

    def test_process_tool_normalizes_crlf_stderr_before_redaction(self):
        password = 'first-part\nsecond-part'
        # Fallback path: tool_error_line drops NOTE:, so process_tool falls back to _safe(strip_ansi(stderr)).
        fallback_exc = self._run_process_tool_error(b'NOTE: first-part\r\nsecond-part\r\n', password)
        self.assertIn('[redacted]', str(fallback_exc))
        self.assertNotIn('first-part', str(fallback_exc))
        self.assertNotIn('second-part', str(fallback_exc))
        self.assertNotIn('\r\n', str(fallback_exc))

        # Error-line path with CRLF and a Shell connection error code.
        err_exc = self._run_process_tool_error(
            b'ERROR: MySQL Error 1045 (28000): denied for first-part\r\nsecond-part\r\n', password)
        self.assertEqual(err_exc.server_error_code, 1045)
        self.assertIn('[redacted]', str(err_exc))
        self.assertNotIn('first-part', str(err_exc))
        self.assertNotIn('second-part', str(err_exc))

        # Direct tool_error_line call with CRLF stderr.
        self.assertEqual(lc.tool_error_line('ERROR: denied for first-part\r\nsecond-part\r\n', (password,)),
                         'ERROR: denied for [redacted]')


class ShellPythonDocsTests(unittest.TestCase):
    """The handbook uses Python-mode MySQL Shell forms."""

    def test_handbook_uses_python_shell_forms(self):
        handbook = (Path(__file__).resolve().parent.parent / 'docs' / 'handbook' / 'server.md').read_text(
            encoding='utf-8')
        self.assertIn('util.check_for_server_upgrade()', handbook)
        self.assertNotIn('util.checkForServerUpgrade', handbook)
        self.assertIn('{"ddlOnly": True}', handbook)
        self.assertNotIn('ddlOnly: true', handbook)


class ErrorCodeDigitBoundTests(unittest.TestCase):
    def test_huge_digit_run_is_not_an_error_code(self):
        from myflames import lifecycle
        stderr = "MySQL Error (" + "9" * 5000 + "): forged\n"
        self.assertIsNone(lifecycle._tool_error_code(stderr))
        self.assertEqual(lifecycle._tool_error_code("ERROR: MySQL Error 2003 (HY000): Can't connect\n"), 2003)


class RedactionOrderTests(unittest.TestCase):
    def test_url_shaped_password_is_fully_redacted(self):
        from myflames import lifecycle
        password = "head mysql://user:token@host tail"
        line = lifecycle.tool_error_line("ERROR: bad value " + password + "\n", [password])
        for fragment in ("head", "token", "tail", "mysql://user"):
            self.assertNotIn(fragment, line)
        tail = lifecycle._safe(lifecycle.strip_ansi(lifecycle._safe("NOTE: " + password, [password])), [password])
        self.assertNotIn("token", tail)
        self.assertNotIn("tail", tail)

    def test_password_with_ansi_codes_is_redacted(self):
        from myflames import lifecycle
        password = "head\x1b[31msecret-tail"
        line = lifecycle.tool_error_line("ERROR: bad value " + password + "\n", [password])
        self.assertNotIn("secret-tail", line)
        self.assertNotIn("headsecret", line)
        stripped_echo = lifecycle.tool_error_line("ERROR: bad value headsecret-tail\n", [password])
        self.assertNotIn("secret-tail", stripped_echo)


def _discover_local_mysqlsh():
    try:
        shells = client_tools.discover(refresh=True, cache_shell_trust=False).get('shells') or []
    except Exception:
        return None
    for entry in shells:
        if entry.get('path') and tuple(entry.get('version_tuple') or ()) >= (8, 0, 0):
            return dict(entry, name='mysqlsh', available=True, engine='mysql')
    return None


class _MinimalClassicServer(object):
    """Minimal loopback classic-protocol MySQL server for offline mysqlsh tests.

    Completes Handshake v10 without TLS, records the auth response payload and
    queries, answers Shell's connect-time session-tracking queries and
    SELECT CONNECTION_ID(), and optionally returns a configured ERR packet for
    other queries.
    """

    def __init__(self, server_version='8.0.36'):
        self.server_version = server_version
        self._conn_id = 40
        self._stop = False
        self._lock = threading.Lock()
        self._clients = set()
        self._threads = []
        self.auth_responses = []
        self.queries = []
        self.error_code = None
        self.error_message = ''
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(('127.0.0.1', 0))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    @staticmethod
    def _lenenc_int(value):
        if value < 0xfb:
            return bytes([value])
        if value < 0x10000:
            return b'\xfc' + struct.pack('<H', value)
        return b'\xfd' + struct.pack('<I', value)[:3]

    @classmethod
    def _lenenc_str(cls, data):
        if isinstance(data, str):
            data = data.encode('utf-8')
        return cls._lenenc_int(len(data)) + data

    @staticmethod
    def _send(conn, seq, payload):
        conn.sendall(struct.pack('<I', len(payload))[:3] + bytes([seq & 0xff]) + payload)

    @staticmethod
    def _recv_exact(conn, count):
        buf = bytearray()
        while len(buf) < count:
            chunk = conn.recv(count - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    @classmethod
    def _recv(cls, conn):
        header = cls._recv_exact(conn, 4)
        if header is None:
            return None, None
        length = header[0] | (header[1] << 8) | (header[2] << 16)
        payload = cls._recv_exact(conn, length) if length else b''
        return (None, None) if payload is None else (header[3], payload)

    @classmethod
    def _send_resultset(cls, conn, seq, columns, rows):
        cls._send(conn, seq, cls._lenenc_int(len(columns)))
        seq += 1
        for name in columns:
            raw = name.encode('utf-8')
            col_def = (
                cls._lenenc_str(b'def') + cls._lenenc_str(b'') + cls._lenenc_str(b'') +
                cls._lenenc_str(b'') + cls._lenenc_str(raw) + cls._lenenc_str(raw) +
                b'\x0c' + struct.pack('<H', 45) + struct.pack('<I', 1024) +
                bytes([0xfd]) + struct.pack('<H', 0) + b'\x00\x00\x00'
            )
            cls._send(conn, seq, col_def)
            seq += 1
        cls._send(conn, seq, b'\xfe' + struct.pack('<HH', 0, 0x0002))
        seq += 1
        for row in rows:
            cls._send(conn, seq, b''.join(b'\xfb' if cell is None else cls._lenenc_str(str(cell)) for cell in row))
            seq += 1
        cls._send(conn, seq, b'\xfe' + struct.pack('<HH', 0, 0x0002))

    @staticmethod
    def _parse_auth(payload):
        if len(payload) < 32:
            return b'', ''
        caps = struct.unpack('<I', payload[:4])[0]
        pos = payload.find(b'\x00', 32)
        if pos < 0:
            return b'', ''
        pos += 1
        if caps & 0x00200000:
            first = payload[pos]
            if first < 0xfb:
                auth_len, pos = first, pos + 1
            elif first == 0xfc:
                auth_len, pos = struct.unpack('<H', payload[pos + 1:pos + 3])[0], pos + 3
            else:
                auth_len, pos = 0, pos + 1
            auth = payload[pos:pos + auth_len]
            pos += auth_len
        elif caps & 0x8000:
            auth_len = payload[pos]
            auth = payload[pos + 1:pos + 1 + auth_len]
            pos += 1 + auth_len
        else:
            nul = payload.find(b'\x00', pos)
            auth = payload[pos:] if nul < 0 else payload[pos:nul]
            pos = len(payload) if nul < 0 else nul + 1
        if caps & 0x0008:
            nul = payload.find(b'\x00', pos)
            pos = len(payload) if nul < 0 else nul + 1
        plugin = ''
        if caps & 0x00080000 and pos < len(payload):
            nul = payload.find(b'\x00', pos)
            plugin = (payload[pos:] if nul < 0 else payload[pos:nul]).decode('ascii', 'replace')
        return auth, plugin

    def _accept_loop(self):
        self._sock.settimeout(0.2)
        while not self._stop:
            try:
                conn, unused = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self._conn_id += 1
                cid = self._conn_id
                self._clients.add(conn)
            thread = threading.Thread(target=self._handle, args=(conn, cid), daemon=True)
            thread.start()
            self._threads.append(thread)

    def _handle(self, conn, cid):
        conn.settimeout(10.0)
        ok = b'\x00\x00\x00' + struct.pack('<HH', 0x0002, 0)
        try:
            scramble = bytes((b % 94) + 33 for b in secrets.token_bytes(20))
            caps = 0x0001 | 0x0002 | 0x0004 | 0x0008 | 0x0200 | 0x2000 | 0x8000 | 0x00020000 | 0x00080000
            handshake = (
                b'\x0a' + self.server_version.encode('ascii') + b'\x00' +
                struct.pack('<I', cid) + scramble[:8] + b'\x00' +
                struct.pack('<H', caps & 0xffff) + b'\x2d' +
                struct.pack('<H', 0x0002) + struct.pack('<H', (caps >> 16) & 0xffff) +
                bytes([21]) + b'\x00' * 10 + scramble[8:] + b'\x00' +
                b'mysql_native_password\x00'
            )
            self._send(conn, 0, handshake)
            seq, payload = self._recv(conn)
            if payload is None:
                return
            auth, plugin = self._parse_auth(payload)
            with self._lock:
                self.auth_responses.append(auth)
            if plugin == 'caching_sha2_password':
                self._send(conn, seq + 1, b'\x01\x03')
                self._send(conn, seq + 2, ok)
            else:
                self._send(conn, seq + 1, ok)
            while not self._stop:
                seq, payload = self._recv(conn)
                if payload is None:
                    break
                cmd = payload[0]
                if cmd == 0x01:
                    break
                if cmd in (0x02, 0x0e):
                    self._send(conn, seq + 1, ok)
                    continue
                if cmd == 0x03:
                    sql = payload[1:].decode('utf-8', 'replace')
                    with self._lock:
                        self.queries.append(sql)
                        err_code, err_msg = self.error_code, self.error_message
                    low = ' '.join(sql.strip().lower().split())
                    if low == 'select @@session.session_track_system_variables':
                        self._send_resultset(conn, seq + 1, ['@@SESSION.session_track_system_variables'],
                                             [['time_zone,autocommit,character_set_client']])
                    elif low.startswith('set session session_track_system_variables'):
                        self._send(conn, seq + 1, ok)
                    elif low == 'select connection_id()':
                        self._send_resultset(conn, seq + 1, ['CONNECTION_ID()'], [[cid]])
                    elif err_code is not None:
                        err = b'\xff' + struct.pack('<H', err_code) + b'#45000' + err_msg.encode('utf-8')
                        self._send(conn, seq + 1, err)
                    else:
                        self._send_resultset(conn, seq + 1, ['1'], [['1']])
                    continue
                self._send(conn, seq + 1, ok)
        except OSError:
            pass
        finally:
            with self._lock:
                self._clients.discard(conn)
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self._stop = True
        try:
            self._sock.close()
        except OSError:
            pass
        with self._lock:
            active = list(self._clients)
        for conn in active:
            try:
                conn.close()
            except OSError:
                pass
        self._accept_thread.join(2)
        for thread in self._threads:
            thread.join(1)


class ShellProgramDataLineTests(unittest.TestCase):
    """MySQL Shell on Windows prints one expected stderr line while it starts, because tools run
    without SystemDrive (lifecycle._SHELL_PROGRAMDATA_LINE): as a Shell run's first stderr line
    on Windows it is never logged and never taken as a failed run's error. Anywhere else (a
    server message with a line break can start a line with it) it is shown."""

    LINE = 'Error when gathering the PROGRAMDATA folder path: The system cannot find the path specified.'
    PREFIX = 'Error when gathering the PROGRAMDATA folder path: '
    DENIED = "MySQL Error 1045 (28000): Access denied for user 'app'@'10.0.0.5' (using password: YES)"

    def setUp(self):
        windows = mock.patch.object(lc, '_on_windows', return_value=True)
        windows.start()
        self.addCleanup(windows.stop)

    def _texts(self, job):
        return [event['text'] for event in job.snapshot()['events']]

    def test_only_the_exact_line_as_the_first_stderr_line_on_windows_is_expected(self):
        expected = (
            self.LINE,
            self.PREFIX + 'Das System kann den angegebenen Pfad nicht finden.',
            self.PREFIX + 'x' * 512,
        )
        shown = (
            '',
            self.PREFIX,
            ' ' + self.LINE,
            'ERROR: ' + self.LINE,
            'Dump failed. ' + self.LINE,
            'error when gathering the programdata folder path: x',
            'Error when gathering the APPDATA folder path: The system cannot find the path specified.',
            self.PREFIX + 'x' * 513,
            self.LINE + '\n' + self.DENIED,
            self.LINE + '\r',
        ) + tuple(self.PREFIX + 'a' + brk + 'b' for brk in ('\r', '\n', '\x0b', '\x0c', '\x85', '\u2028', '\u2029'))
        for line in expected:
            with self.subTest(line=line[:80]):
                self.assertTrue(lc._expected_shell_stderr(line, 0))
                self.assertFalse(lc._expected_shell_stderr(line, 1))
                with mock.patch.object(lc, '_on_windows', return_value=False):
                    self.assertFalse(lc._expected_shell_stderr(line, 0))
        for line in shown:
            with self.subTest(line=line[:80]):
                self.assertFalse(lc._expected_shell_stderr(line, 0))

    def test_a_shell_run_does_not_log_its_first_stderr_line_of_that_form_and_shows_later_ones(self):
        job = lc.LifecycleJob('dump', lambda j: None, CONNECTION)
        job._tool_shell = True
        before = self._texts(job)
        job.emit(self.LINE, 'stderr')
        self.assertEqual(self._texts(job), before)
        later = ('ERROR: ' + self.LINE, 'Acquiring global read lock', self.PREFIX + "zz' (MySQL Error 3100)", self.LINE)
        for line in later:
            job.emit(line, 'stderr')
        self.assertEqual(self._texts(job)[len(before):], list(later))

    def test_other_tools_other_streams_and_other_systems_still_log_the_line(self):
        job = lc.LifecycleJob('dump', lambda j: None, CONNECTION)
        before = len(self._texts(job))
        job.emit(self.LINE, 'stderr')  # mysqldump, mariadb-dump, the mysql client
        shell = lc.LifecycleJob('dump', lambda j: None, CONNECTION)
        shell._tool_shell = True
        shell.emit(self.LINE, 'stdout')
        shell.emit(self.LINE, 'status')
        posix = lc.LifecycleJob('dump', lambda j: None, CONNECTION)
        posix._tool_shell = True
        with mock.patch.object(lc, '_on_windows', return_value=False):
            posix.emit(self.LINE, 'stderr')
        self.assertEqual(self._texts(job)[before:], [self.LINE])
        self.assertEqual(self._texts(shell)[before:], [self.LINE] * 2)
        self.assertEqual(self._texts(posix)[before:], [self.LINE])

    def test_a_failed_shell_run_names_its_real_error_not_the_line(self):
        for newline in ('\n', '\r\n'):
            with self.subTest(newline=repr(newline)):
                stderr = newline.join((self.LINE, 'Acquiring global read lock', self.DENIED, ''))
                self.assertEqual(lc.tool_error_line(stderr), self.DENIED)
                self.assertEqual(lc._tool_error_code(stderr), 1045)
        # Alone, the line is not an error line; process_tool then shows the
        # whole stderr, so nothing is hidden from a failure.
        self.assertEqual(lc.tool_error_line(self.LINE + '\n'), '')

    def test_a_server_message_that_starts_a_later_line_with_the_words_still_counts(self):
        injected = self.PREFIX + "zz' (MySQL Error 3100)"
        self.assertEqual(lc.tool_error_line('ERROR: x\n' + injected + ' failed\n'), 'ERROR: x')
        self.assertEqual(lc.tool_error_line('Acquiring global read lock\n' + injected + '\n'), injected)
        self.assertEqual(lc.tool_error_line(self.LINE + '\n' + injected + '\n'), injected)
        with mock.patch.object(lc, '_on_windows', return_value=False):
            self.assertEqual(lc.tool_error_line(self.LINE + '\n' + self.DENIED + '\n'), self.LINE)

    def test_the_prefix_and_bound_are_the_ones_the_developer_reference_states(self):
        # The workspace's Shell output panel mirrors this sentence too, so the
        # documented line is the one source for both.
        reference = (Path(__file__).resolve().parents[1] / 'docs' / 'DEVELOPER_REFERENCE.md').read_text(encoding='utf-8')
        found = re.findall(r'Expected MySQL Shell line prefix: `([^`]+)` \(exact and case-sensitive, ending with one '
                           r'space, matched only from a line\'s first character and followed by 1 to (\d+) characters',
                           reference)
        self.assertEqual(len(found), 1)
        prefix, bound = found[0]
        self.assertTrue(prefix.endswith(': ') and not prefix.endswith('  '))
        self.assertEqual(re.sub(r'[A-Za-z :]', '', prefix), '')  # plain text: no regular expression syntax
        self.assertEqual(lc._SHELL_PROGRAMDATA_LINE.pattern,
                         prefix + '[^\r\n\x0b\x0c\x85\u2028\u2029]{1,%s}\\Z' % bound)
        self.assertIn('Line breaks there are CR, LF, VT, FF, NEL (U+0085), U+2028 and U+2029', reference)
        self.assertTrue(self.LINE.startswith(prefix))

    @unittest.skipUnless(os.name == 'posix', 'runs a fake mysqlsh script through its shebang')
    def test_real_shell_process_runs_drop_the_line_from_the_log_and_the_error_each_run(self):
        # Two runs in one job, as a dryRun and then the dump itself: each run's first stderr line
        # is its own.
        with tempfile.TemporaryDirectory(prefix='lc-pd-') as temp:
            tool = Path(temp).resolve() / 'mysqlsh'
            tool.write_text('#!%s\nimport sys\nsys.stderr.write(%r)\nsys.stderr.flush()\nsys.exit(1)\n' % (
                sys.executable, self.LINE + '\nAcquiring global read lock\n' + self.DENIED + '\n'), encoding='utf-8')
            tool.chmod(0o700)
            job = lc.LifecycleJob('dump', lambda j: None, CONNECTION)
            errors = []
            with mock.patch('myflames.connector.checked_shell_program', side_effect=lambda p, **kw: p):
                for unused in range(2):
                    with self.assertRaises(lc.LifecycleError) as caught:
                        job.process_tool([str(tool), '--py'], dict(os.environ))
                    errors.append(caught.exception)
        for error in errors:
            self.assertEqual(str(error), 'Tool exited 1: ' + self.DENIED)
            self.assertEqual(error.server_error_code, 1045)
        texts = self._texts(job)
        self.assertEqual(texts.count('Acquiring global read lock'), 2)
        self.assertEqual(texts.count(self.DENIED), 2)
        self.assertFalse(any('PROGRAMDATA' in text for text in texts))


class ShellPre9ConnectionIdTests(unittest.TestCase):
    """Item 1: connection id marker works on MySQL Shell 8.0 and 8.4 (no get_connection_id)."""

    def test_shell_script_uses_select_connection_id_without_get_connection_id(self):
        job = lc.LifecycleJob('dump', lambda j: None, CONNECTION)
        script = lc._shell_script(job, 'util.dump_schemas(["app"], "/out", {"dryRun": True})')
        first_line = script.splitlines()[0]
        self.assertNotIn('get_connection_id', script)
        self.assertIn('session.run_sql("SELECT CONNECTION_ID()").fetch_one()[0]', first_line)
        self.assertIn('flush=True', first_line)

        # Simulate a Shell 8.0/8.4 ClassicSession: exposes run_sql/fetch_one, no get_connection_id.
        class Pre9ClassicSession(object):
            def __init__(self):
                self.queries = []

            def run_sql(self, sql):
                self.queries.append(sql)
                return types.SimpleNamespace(fetch_one=lambda: (73,))

        session = Pre9ClassicSession()
        self.assertFalse(hasattr(session, 'get_connection_id'))
        output = io.StringIO()
        flushed = []
        original_flush = output.flush

        def flush():
            flushed.append(output.getvalue())
            original_flush()

        called = []
        util = types.SimpleNamespace(dump_schemas=lambda *args: called.append((output.getvalue(), list(flushed), args)))
        with mock.patch('sys.stdout', output), mock.patch.object(output, 'flush', side_effect=flush):
            exec(compile(script, '<pre9-shell>', 'exec'), {'session': session, 'util': util})
        self.assertEqual(session.queries, ['SELECT CONNECTION_ID()'])
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][0], job.marker + '73\n')
        self.assertIn(job.marker + '73\n', called[0][1])
        job.emit(called[0][0].strip(), 'stdout')
        self.assertEqual(job.connection_id, 73)


class PasswordlessShellTests(unittest.TestCase):
    """Item 2: mysqlsh always gets password="" when none is set and --no-wizard."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='lc-nopw-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.bin = private_client_dir(self.root / 'bin')

    def test_credentials_always_writes_password_line_for_mysqlsh_and_cluster_shell(self):
        shell_tool = {'name': 'mysqlsh', 'path': str(self.bin / 'mysqlsh'), 'engine': 'mysql'}
        dump_tool = {'name': 'mysqldump', 'path': str(self.bin / 'mysqldump'), 'engine': 'mysql'}
        for connection in ({'host': '127.0.0.1', 'port': 3306, 'user': 'operator'},
                           {'host': '127.0.0.1', 'port': 3306, 'user': 'operator', 'password': None},
                           {'host': '127.0.0.1', 'port': 3306, 'user': 'operator', 'password': ''}):
            with self.subTest(connection=connection):
                with lc._credentials(connection, shell_tool) as (argv, unused):
                    content = Path(argv[1].split('=', 1)[1]).read_text(encoding='utf-8')
                self.assertIn('password=""\n', content)
                if connection.get('password') is None:
                    with lc._credentials(connection, dump_tool) as (argv, unused):
                        dump_content = Path(argv[1].split('=', 1)[1]).read_text(encoding='utf-8')
                    self.assertNotIn('password=', dump_content)

        # cluster_shell shares lifecycle._credentials: passwordless accounts get password="" there too.
        for pw in (None, ''):
            with self.subTest(cluster_password=pw):
                conn = types.SimpleNamespace(host='127.0.0.1', port=3306, user='mf_admin', password=pw,
                                             socket=None, ssl_mode=None, ssl_ca=None, ssl_cert=None,
                                             ssl_key=None, ssl_cipher=None, ssh_host=None,
                                             ssh_user=None, ssh_port=None)
                with lc._credentials(cluster_shell._connection(conn), shell_tool) as (argv, unused):
                    content = Path(argv[1].split('=', 1)[1]).read_text(encoding='utf-8')
                self.assertIn('password=""\n', content)

    def test_invoke_adds_no_wizard_and_empty_password_for_mysqlsh(self):
        if os.name == 'nt':
            self.skipTest('POSIX fake binary')
        binary = self.bin / 'mysqlsh'
        binary.write_text(
            '#!' + sys.executable + '\n'
            'import json, sys\n'
            'from pathlib import Path\n'
            'cnf = next(a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--defaults-file="))\n'
            'print(json.dumps({"argv": sys.argv[1:], "cnf": Path(cnf).read_text(encoding="utf-8")}))\n',
            encoding='utf-8')
        binary.chmod(0o700)
        tool = {'name': 'mysqlsh', 'path': str(binary), 'realpath': str(binary),
                'version_tuple': [9, 6, 0], 'engine': 'mysql'}
        job = lc.LifecycleJob('dump', lambda j: None, {'host': '127.0.0.1', 'user': 'operator'})
        with mock.patch.object(connector, 'MYSQLSH_SYSTEM_CONFIG_DIR', str(self.root / 'etc-mysql')):
            stdout, stderr = lc._invoke(job, tool, {'host': '127.0.0.1', 'user': 'operator'}, ['--py'])
        self.assertEqual(stderr, '')
        seen = json.loads(stdout)
        self.assertIn('--no-wizard', seen['argv'])
        self.assertIn('--py', seen['argv'])
        self.assertIn('password=""\n', seen['cnf'])

    def test_real_mysqlsh_passwordless_run_prints_marker_and_does_not_wait(self):
        tool = _discover_local_mysqlsh()
        if not tool:
            self.skipTest('mysqlsh is not installed')
        server = _MinimalClassicServer(server_version='8.0.36')
        self.addCleanup(server.close)
        connection = {'host': '127.0.0.1', 'port': server.port, 'user': 'operator', 'ssl_mode': 'PREFERRED'}
        job = lc.LifecycleJob('probe', lambda j: None, connection)
        script = lc._shell_script(job, 'import site, sys\nprint("FLAGS", sys.flags.dont_write_bytecode, sys.flags.no_user_site, site.ENABLE_USER_SITE, flush=True)')
        started = time.monotonic()
        stdout, stderr = lc._invoke(job, tool, connection, ['--py'], script, timeout=30)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 25)
        self.assertIn(job.marker + '41', stdout)
        self.assertIn('FLAGS 1 1 False', stdout)
        self.assertTrue(any('select connection_id()' == ' '.join(q.strip().lower().split()) for q in server.queries),
                        server.queries)
        self.assertEqual(server.auth_responses, [b''])
        self.assertNotIn('Please provide the password', stderr)


class FailureCategoryAfterMarkerTests(unittest.TestCase):
    """Item 3: tool failure is 'connection' only when that run never printed its marker."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='lc-cat-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.bin = private_client_dir(self.root / 'bin')

    def _run_tool_job(self, body, operation='restore'):
        if os.name == 'nt':
            self.skipTest('POSIX fake tool')
        tool = self.bin / 'fake-tool'
        tool.write_text('#!' + sys.executable + '\n' + body, encoding='utf-8')
        tool.chmod(0o700)
        errors = []

        def work(job):
            try:
                return job.process_tool([str(tool), job.marker], dict(os.environ))
            except lc.LifecycleError as exc:
                errors.append(exc)
                raise

        job = lc.LifecycleJob(operation, work, CONNECTION)
        return job.run(), errors[0]

    def test_codes_1045_and_2013_after_marker_classify_as_operation_and_cli_exit_1(self):
        stderr_cases = (
            ('direct 1045',
             'Traceback (most recent call last):\n  File "<string>", line 2, in <module>\n'
             'mysqlsh.DBError: MySQL Error (1045): Access denied for user\n', 1045),
            ('direct 2013',
             'Traceback (most recent call last):\n  File "<string>", line 2, in <module>\n'
             'mysqlsh.DBError: MySQL Error (2013): gone\n', 2013),
            ('spoofed traceback 1045',
             'Traceback (most recent call last):\n  File "<string>", line 2, in <module>\n'
             'mysqlsh.DBError: MySQL Error (1644): x\n'
             'Traceback (most recent call last):\n'
             'mysqlsh.DBError: MySQL Error (1045): Access denied\n', 1045),
            ('classic 1045 after marker', 'ERROR 1045 (28000): Access denied\n', 1045),
            ('classic 2013 after marker', 'ERROR 2013 (HY000) at line 2: Lost connection to MySQL server\n', 2013),
        )
        for label, stderr_text, expected_code in stderr_cases:
            with self.subTest(label=label):
                body = (
                    'import sys\n'
                    'print(sys.argv[1] + "41", flush=True)\n'
                    'sys.stderr.write(%r)\n'
                    'sys.exit(1)\n' % (stderr_text,)
                )
                snapshot, exc = self._run_tool_job(body)
                self.assertTrue(exc.marker_seen)
                self.assertEqual(exc.server_error_code, expected_code)
                self.assertEqual(snapshot['state'], 'failed')
                self.assertEqual(snapshot['result']['failure_category'], 'operation')

    def test_earlier_error_1045_line_ignored_after_marker(self):
        cases = (
            'NOTE: table `ERROR 1045 x` skipped\n'
            'Traceback (most recent call last):\n  File "<string>", line 2, in <module>\n'
            'RuntimeError: Fatal error during dump\n',
            'NOTE: table `ERROR 1045 x` skipped\n'
            'Fatal error during load\n',
            'Failed while applying DDL\n'
            'Earlier context: ERROR 1045 (28000): unrelated\n',
        )
        for stderr_text in cases:
            with self.subTest(stderr=stderr_text.splitlines()[0]):
                self.assertIsNone(lc._tool_error_code(stderr_text, marker_seen=True))
                body = (
                    'import sys\n'
                    'print(sys.argv[1] + "41", flush=True)\n'
                    'sys.stderr.write(%r)\n'
                    'sys.exit(1)\n' % (stderr_text,)
                )
                snapshot, exc = self._run_tool_job(body)
                self.assertTrue(exc.marker_seen)
                self.assertIsNone(exc.server_error_code)
                self.assertEqual(snapshot['result']['failure_category'], 'operation')

    def test_status_codes_1227_and_1317_after_marker_keep_status_and_operation_category(self):
        for code, expected_status in ((1227, 'denied'), (1317, 'interrupted')):
            with self.subTest(code=code):
                stderr_text = ('Traceback (most recent call last):\n  File "<string>", line 2, in <module>\n'
                               'mysqlsh.DBError: MySQL Error (%d): server error\n' % code)
                body = ('import sys\nprint(sys.argv[1] + "41", flush=True)\n'
                        'sys.stderr.write(%r)\nsys.exit(1)\n' % (stderr_text,))
                snapshot, exc = self._run_tool_job(body)
                self.assertEqual(exc.server_error_code, code)
                self.assertEqual(snapshot['result']['status'], expected_status)
                self.assertEqual(snapshot['result']['failure_category'], 'operation')

    def test_nothing_listening_before_marker_gives_connection_and_cli_exit_2(self):
        # Fake-tool unit check (no marker emitted -> connection).
        body = ('import sys\n'
                'sys.stderr.write("ERROR: MySQL Error 2003 (HY000): Can\'t connect to MySQL server on \'127.0.0.1:9\' (61)\\n")\n'
                'sys.exit(1)\n')
        snapshot, exc = self._run_tool_job(body)
        self.assertFalse(exc.marker_seen)
        self.assertEqual(exc.server_error_code, 2003)
        self.assertEqual(snapshot['result']['failure_category'], 'connection')

        # Real mysqlsh offline against an unbound ephemeral localhost port.
        tool = _discover_local_mysqlsh()
        if not tool:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(('127.0.0.1', 0))
        unused_port = sock.getsockname()[1]
        sock.close()
        connection = {'host': '127.0.0.1', 'port': unused_port, 'user': 'operator', 'ssl_mode': 'PREFERRED'}
        job = lc.LifecycleJob(
            'restore',
            lambda j: lc._invoke(j, tool, connection, ['--py'], lc._shell_script(j, 'print("NEVER")'), timeout=30),
            connection,
        )
        real_snapshot = job.run()
        self.assertEqual(real_snapshot['state'], 'failed')
        self.assertEqual(real_snapshot['result']['failure_category'], 'connection')


class LinearStdinLocationTrimmingTests(unittest.TestCase):
    """Item 4: stripping trailing ' at STDIN:N' is strictly linear on long whitespace runs."""

    def test_strip_stdin_location_matches_expected_edge_cases(self):
        cases = (
            ('Unsupported server (RuntimeError)  at STDIN:2', 'Unsupported server (RuntimeError)'),
            ('Error text at STDIN:123   \t', 'Error text'),
            ('at STDIN:2', 'at STDIN:2'),
            ('foo_at STDIN:2', 'foo_at STDIN:2'),
            ('foo at STDIN:', 'foo at STDIN:'),
            ('foo at STDIN:2x', 'foo at STDIN:2x'),
            ('plain error   ', 'plain error   '),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(lc._strip_stdin_location(raw), expected)

    def test_long_space_run_and_statement_echo_finish_in_linear_time(self):
        cases = (
            ('200k spaces', 'x' + ' ' * 200000 + 'y\n', 'x y'),
            ('200k spaces with STDIN suffix', 'ERROR: bad' + ' ' * 200000 + 'at STDIN:2   \n', 'ERROR: bad'),
            ('long statement echo',
             'ERROR: [Worker001]: While executing DDL script for `app`.`t`: ' + ' ' * 200000 + 'SELECT 1\n',
             'ERROR: [Worker001]: While executing DDL script for `app`.`t`: SELECT 1'),
        )
        for label, stderr, expected in cases:
            with self.subTest(label=label):
                started = time.perf_counter()
                line = lc.tool_error_line(stderr)
                code = lc._tool_error_code(stderr)
                elapsed = time.perf_counter() - started
                self.assertEqual(line, expected)
                self.assertIsNone(code)
                self.assertLess(elapsed, 0.5, '%s took %.3fs' % (label, elapsed))


class ShellEnvAndArgvHardeningTests(unittest.TestCase):
    """Item 5: Shell env disables bytecode/user-site and process_tool requires --py."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='lc-hard-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.bin = private_client_dir(self.root / 'bin')

    def test_clean_env_sets_python_isolation_only_for_shell(self):
        with mock.patch.dict(os.environ, {'PYTHONDONTWRITEBYTECODE': '0', 'PYTHONNOUSERSITE': '0'}):
            shell_env = lc._clean_env(str(self.root), shell=True)
            plain_env = lc._clean_env(str(self.root), shell=False)
        self.assertEqual(shell_env['PYTHONDONTWRITEBYTECODE'], '1')
        self.assertEqual(shell_env['PYTHONNOUSERSITE'], '1')
        self.assertEqual(shell_env['OPENSSL_CONF'], os.devnull)
        self.assertNotIn('PYTHONDONTWRITEBYTECODE', plain_env)
        self.assertNotIn('PYTHONNOUSERSITE', plain_env)
        self.assertNotIn('OPENSSL_CONF', plain_env)

    def test_process_tool_refuses_mysqlsh_without_py_before_spawning(self):
        binary = self.bin / ('mysqlsh.exe' if os.name == 'nt' else 'mysqlsh')
        binary.write_text('#!/bin/sh\necho must not run\n', encoding='utf-8')
        if os.name == 'posix':
            binary.chmod(0o700)
        job = lc.LifecycleJob('dump', lambda j: None, CONNECTION)
        bad_argvs = (
            [str(binary), '--defaults-file=/tmp/x.cnf'],
            [str(binary), '--defaults-file=/tmp/x.cnf', '--js'],
            [str(binary), '--defaults-file=/tmp/x.cnf', '--py', '--js'],
            [str(binary), '--defaults-file=/tmp/x.cnf', '--py', '--javascript'],
            [str(binary), '--defaults-file=/tmp/x.cnf', '--py', '--sql'],
            [str(binary), '--defaults-file=/tmp/x.cnf', '--', '--py'],
        )
        with mock.patch.object(connector, 'checked_shell_program', side_effect=lambda p, *a, **kw: p), \
                mock.patch.object(lc.subprocess, 'Popen') as spawn:
            for argv in bad_argvs:
                with self.subTest(argv=argv), self.assertRaisesRegex(lc.LifecycleError, '--py'):
                    job.process_tool(argv, lc._clean_env(str(self.root), shell=True))
            # Also check Windows binary basename explicitly on any OS.
            with self.assertRaisesRegex(lc.LifecycleError, '--py'):
                job.process_tool([str(self.bin / 'mysqlsh.exe'), '--defaults-file=x'], {})
            spawn.assert_not_called()


class DeveloperReferenceScopeTests(unittest.TestCase):
    """DEVELOPER_REFERENCE records Python-mode MySQL Shell for lifecycle and Cluster."""

    def test_developer_reference_scopes_python_mode_and_leaves_cluster_js_intact(self):
        ref = (Path(__file__).resolve().parent.parent / 'docs' / 'DEVELOPER_REFERENCE.md').read_text(encoding='utf-8')
        self.assertNotIn('\nmyflames runs the MySQL Shell scripts it builds in Python mode.', ref)
        lifecycle_idx = ref.index('### Server lifecycle: upgrade-check, dump, restore, clone\n')
        lifecycle_block = ref[lifecycle_idx:lifecycle_idx + 2200]
        self.assertIn('For server lifecycle operations (upgrade check, dump and restore)', lifecycle_block)
        self.assertIn('SELECT CONNECTION_ID()', lifecycle_block)
        self.assertNotIn('get_connection_id', lifecycle_block)

        shell_idx = ref.index('### MySQL Shell\n')
        shell_block = ref[shell_idx:shell_idx + 800]
        self.assertIn('For server lifecycle operations (upgrade check, dump and restore)', shell_block)

        cluster_idx = ref.index('`cluster_shell.ShellWriter` sends the reviewed script')
        cluster_block = ref[cluster_idx:cluster_idx + 200]
        self.assertIn('mysqlsh --py --no-wizard --quiet-start=2', cluster_block)


if __name__ == '__main__':
    unittest.main()


class ShellCliErrorFormTests(unittest.TestCase):
    def test_command_line_integration_error_code_is_read(self):
        from myflames import lifecycle
        self.assertEqual(lifecycle._tool_error_code("ERROR: MYSQLSH 1644: something failed\n"), 1644)
        self.assertIsNone(lifecycle._tool_error_code("ERROR: MYSQLSH " + "7" * 5000 + ": forged\n"))

