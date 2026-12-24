"""Local server hardening from the 3.7.0 security audit (SA1 H-c, H-d, H-g)."""
import io
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

from myflames import ui
from myflames.workspace_store import WorkspaceStore, validate_session_state


class Home(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = mock.patch.dict(os.environ, {'HOME': temp.name, 'USERPROFILE': temp.name,
                                          'MYFLAMES_SECRET_BACKEND': 'vault'})
        env.start()
        self.addCleanup(env.stop)


class TestSessionSecretKeys(Home):
    def test_session_snapshot_drops_secret_named_text_like_the_log_redactor(self):
        # H-c: the snapshot strips the keys ui._secret_values treats as secret.
        source = {'form': {'password': 'p0', 'ssh_password': 'p1', 'secret': 'p2', 'passphrase': 'p3',
                           'remember_password': True, 'host': 'db.example.test'}}
        state = validate_session_state({'lab': source})
        form = state['lab']['form']
        self.assertEqual(sorted(form), ['host', 'remember_password'])
        self.assertEqual(sorted(ui._secret_values(source)), ['p0', 'p1', 'p2', 'p3'])


class TestLogControls(Home):
    def test_logged_exception_text_carries_no_terminal_controls(self):
        # H-d: ESC and BEL from exception text never reach stderr raw.
        try:
            raise ValueError("bad \x1b[31mred\x07 text\tand\nlines")
        except ValueError:
            info = sys.exc_info()
        err = io.StringIO()
        with mock.patch.object(sys, 'stderr', err):
            ui._log_unexpected_error('/api/x\x1b', info)
        text = err.getvalue()
        self.assertNotIn('\x1b', text)
        self.assertNotIn('\x07', text)
        self.assertIn('\t', text)


class TestRequestTypes(Home):
    def test_lifecycle_routes_refuse_a_connection_that_is_not_an_object(self):
        # H-g: a clean ValueError (400 without a logged traceback).
        workspace = types.SimpleNamespace(store=WorkspaceStore())
        for path in ('/api/lifecycle/upgrade-targets', '/api/lifecycle/upgrade-check'):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'connection must be an object'):
                ui.api_response(path, {'connection': 'not-an-object'}, workspace)


if __name__ == '__main__':
    unittest.main()
