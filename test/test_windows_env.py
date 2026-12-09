"""The desktop backend's environment on Windows: ssh and the file choosers.

The desktop app starts the backend with an allowlisted environment
(apps/desktop/backend.cjs backendEnvironment), an isolated HOME and
USERPROFILE, and the real profile in MYFLAMES_SSH_HOME and
MYFLAMES_USER_PROFILE (apps/desktop/main.cjs). Windows OpenSSH exits 255
before it logs anything when ProgramData is missing, and the Windows choosers
fail ("Unable to retrieve the root folder") under a USERPROFILE without a
Desktop. These tests read the allowlist from backend.cjs itself, so a change
there is checked here too. The Windows cases run the real ssh.exe; no dialog
ever opens. Run with a throwaway HOME and USERPROFILE (run-tests.sh, the
Windows desktop workflow), never the real profile.
"""
import ntpath
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from myflames import connector, editor_session, folder_picker, lifecycle, ssh_tunnel  # noqa: E402

BACKEND_CJS = Path(__file__).resolve().parents[1] / 'apps' / 'desktop' / 'backend.cjs'
WINDOWS_ONLY = 'Windows only: runs Windows OpenSSH and the chooser environment on Windows'


def backend_allowlist():
    """The names backendEnvironment copies from the desktop app's own
    environment, read from backend.cjs."""
    source = BACKEND_CJS.read_text(encoding='utf-8')
    body = source[source.index('function backendEnvironment('):]
    match = re.search(r"for \(const key of \[([^\]]*)\]\)", body)
    if match is None:
        raise AssertionError('The backendEnvironment allowlist was not found in %s' % BACKEND_CJS)
    return re.findall(r"'([^']+)'", match.group(1))


def backend_environment(inherited, isolated, real_profile):
    """The backend's os.environ on Windows: the allowlisted names from
    *inherited* (case-insensitive there; Python reports them in upper case),
    the isolated HOME and USERPROFILE, and the real profile for ssh and the
    choosers."""
    folded = {key.upper(): value for key, value in inherited.items()}
    env = {key.upper(): folded[key.upper()] for key in backend_allowlist() if key.upper() in folded}
    env.update(HOME=isolated, USERPROFILE=isolated, MYFLAMES_SSH_HOME=real_profile,
               MYFLAMES_USER_PROFILE=real_profile, MYFLAMES_SECRET_BACKEND='vault')
    return env


class BackendEnvironmentTest(unittest.TestCase):
    """Portable: the allowlist in backend.cjs and the helpers that use it."""

    INHERITED = {'Path': 'C:\\Windows\\System32', 'SystemRoot': 'C:\\Windows', 'ProgramData': 'C:\\ProgramData',
                 'USERPROFILE': 'C:\\Users\\name', 'APPDATA': 'C:\\Users\\name\\AppData\\Roaming',
                 'MYSQL_PWD': 'secret', 'MYSQL_HOME': 'C:\\evil'}

    def test_ssh_environment_keeps_programdata_from_the_backend(self):
        backend = backend_environment(self.INHERITED, 'C:\\data\\backend-home', 'C:\\Users\\name')
        self.assertEqual(backend.get('PROGRAMDATA'), 'C:\\ProgramData', 'backend.cjs must pass ProgramData on')
        for key in ('APPDATA', 'MYSQL_PWD', 'MYSQL_HOME'):
            self.assertNotIn(key, backend)
        with mock.patch.dict(os.environ, backend, clear=True):
            env = ssh_tunnel.ssh_environment()
        self.assertEqual(env['PROGRAMDATA'], 'C:\\ProgramData')
        for key in ('MYSQL_PWD', 'MYSQL_HOME', 'MYFLAMES_USER_PROFILE', 'MYFLAMES_SECRET_BACKEND'):
            self.assertNotIn(key, env)

    def test_the_chooser_environment_names_the_real_profile(self):
        backend = backend_environment(self.INHERITED, 'C:\\data\\backend-home', 'C:\\Users\\name')
        env = folder_picker.chooser_environment(backend)
        self.assertEqual(env['USERPROFILE'], 'C:\\Users\\name')
        self.assertEqual(env['HOME'], 'C:\\data\\backend-home')
        self.assertEqual(backend['USERPROFILE'], 'C:\\data\\backend-home', 'the given environment is not changed')


class DatabaseClientEnvironmentTest(unittest.TestCase):
    """Portable pin: ProgramData and the real profile reach ssh and the
    choosers only. Database clients (connector, Query editor sessions, dump,
    restore, clone and MySQL Shell) keep their own allowlists and a private
    HOME and USERPROFILE."""

    REAL = 'C:\\Users\\name'
    LEAVES_OUT = ('PROGRAMDATA', 'ProgramData', 'ALLUSERSPROFILE', 'MYFLAMES_USER_PROFILE', 'MYFLAMES_SSH_HOME')

    def client_environments(self, environ):
        home = os.path.join(tempfile.gettempdir(), 'myflames-client-home')
        with mock.patch.dict(os.environ, environ, clear=True):
            with connector.client_environment() as env:
                yield 'connector.client_environment', dict(env), env['HOME']
            yield 'editor_session._clean_env', editor_session._clean_env(home), home
            yield 'lifecycle._clean_env', lifecycle._clean_env(home), home
            yield 'lifecycle._clean_env(shell=True)', lifecycle._clean_env(home, shell=True), home

    def test_clients_never_get_programdata_or_the_real_profile(self):
        desktop = backend_environment(BackendEnvironmentTest.INHERITED, 'C:\\data\\backend-home', self.REAL)
        # Every spelling at once (POSIX keeps case; Windows folds it), plus a
        # CLI run where USERPROFILE itself is the real profile.
        desktop.update(PROGRAMDATA='C:\\ProgramData', ProgramData='C:\\ProgramData',
                       ALLUSERSPROFILE='C:\\ProgramData', LOCALAPPDATA=self.REAL + '\\AppData\\Local')
        cli = dict(desktop, USERPROFILE=self.REAL, HOME=self.REAL)
        self.assertEqual(desktop['PROGRAMDATA'], 'C:\\ProgramData', 'backend.cjs must pass ProgramData on')
        for label, environ in (('desktop', desktop), ('cli', cli)):
            for name, env, home in self.client_environments(environ):
                with self.subTest(run=label, environment=name):
                    for key in self.LEAVES_OUT:
                        self.assertNotIn(key, env)
                    self.assertEqual((env['HOME'], env['USERPROFILE']), (home, home))
                    self.assertEqual([key for key, value in env.items() if self.REAL.lower() in value.lower()], [])
                    self.assertEqual([key for key, value in env.items() if 'programdata' in value.lower()], [])


@unittest.skipUnless(os.name == 'nt', WINDOWS_ONLY)
class WindowsBackendEnvironmentTest(unittest.TestCase):
    """The real ssh.exe and profile under a backend-like environment."""

    def setUp(self):
        self.real_profile = os.environ.get('USERPROFILE') or ''
        self.assertTrue(ntpath.isabs(self.real_profile), 'USERPROFILE must be an absolute path')
        isolated = tempfile.TemporaryDirectory()
        self.addCleanup(isolated.cleanup)
        self.isolated = isolated.name
        self.backend = backend_environment(dict(os.environ), self.isolated, self.real_profile)

    def test_ssh_starts_under_the_backend_environment(self):
        with mock.patch.dict(os.environ, self.backend, clear=True):
            try:
                binary = ssh_tunnel.find_ssh()
            except ssh_tunnel.TunnelError:
                self.skipTest('the OpenSSH client is not installed on this Windows host')
            env = ssh_tunnel.ssh_environment()
        self.assertIn('PROGRAMDATA', env)
        self.assertEqual(env['USERPROFILE'], self.real_profile)
        proc = subprocess.run([binary, '-V'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, timeout=30)
        # Without ProgramData Windows OpenSSH exits 255 here and prints nothing.
        self.assertEqual(proc.returncode, 0, '%s -V: %r' % (binary, proc.stderr[:300]))
        self.assertIn(b'OpenSSH', proc.stdout + proc.stderr)

    def test_the_chooser_environment_names_the_real_profile(self):
        with mock.patch.dict(os.environ, self.backend, clear=True):
            env = folder_picker.chooser_environment()
        self.assertEqual(env['USERPROFILE'], self.real_profile)
        self.assertEqual(env['HOME'], self.isolated)
        self.assertTrue(os.path.isdir(env['USERPROFILE']))


if __name__ == '__main__':
    unittest.main()
