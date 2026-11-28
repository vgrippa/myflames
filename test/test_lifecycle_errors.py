"""Paired tests for lifecycle MySQL Shell Python-mode validation, error parsing,
redaction, CRLF stderr handling, and CLI/handbook Python forms.

All child processes and files stay inside TemporaryDirectory; no live database
server, real user ~/.myflames, or keychain is touched.
"""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from _client_tools_fixture import private_client_dir
from test_lifecycle import CONNECTION, ReplayConnection, server_variables

from myflames import lifecycle as lc, lifecycle_cli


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


class ShellPythonDocsAndHelpTests(unittest.TestCase):
    """CLI help and handbook use Python-mode MySQL Shell forms."""

    def test_cli_help_and_handbook_use_python_shell_forms(self):
        out = io.StringIO()
        with mock.patch('sys.stdout', out), self.assertRaises(SystemExit) as caught:
            lifecycle_cli.cmd_upgrade_check(['--help'])
        self.assertEqual(caught.exception.code, 0)
        help_text = out.getvalue()
        self.assertIn('util.check_for_server_upgrade', help_text)
        self.assertNotIn('util.checkForServerUpgrade', help_text)

        handbook = (Path(__file__).resolve().parent.parent / 'docs' / 'handbook' / 'server.md').read_text(
            encoding='utf-8')
        self.assertIn('util.check_for_server_upgrade()', handbook)
        self.assertNotIn('util.checkForServerUpgrade', handbook)
        self.assertIn('{"ddlOnly": True}', handbook)
        self.assertNotIn('ddlOnly: true', handbook)


if __name__ == '__main__':
    unittest.main()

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

