"""MySQL Shell trees deeper than the Windows path limit (MAX_PATH).

A Microsoft Store copy's tools folder is about 122 characters long, and MySQL
Shell 9.7.0 holds files about 155 characters deep under it. Without the
LongPathsEnabled policy (off by default) an ordinary Windows path of 260 or
more characters fails, and a new folder fails at 248. These tests build a
small archive with real Shell member names under a folder padded to the Store
length, so the deepest file passes 300 characters, and run the real
extraction, structure check, tree-trust walk, install, reinstall and removal.

They run on every host: POSIX allows such paths, so there they check the code
path. The Windows-only tests pin the extended spelling and, where the machine
keeps the default LongPathsEnabled=0, show that an ordinary deep path fails
and is named. A hosted Windows runner may set LongPathsEnabled=1, so the lab,
not CI, proves the Windows default.
"""
import copy
from email.message import Message
import hashlib
import io
import os
import ssl
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from myflames import connector
from myflames import managed_shell as shell

WINDOWS_ONLY = 'Windows long-path coverage runs only on Windows'
LONG_PATHS_ON = 'LongPathsEnabled is 1 on this machine; the lab checks the Windows default (0)'
NO_LINK = 'this Windows runner cannot create the directory link the test needs'
# The walk's allowed roots (connector._check_shell_tree_trust); the link tests
# leave only MYFLAMES_USER_PROFILE so "outside" is outside for certain.
WALK_ROOTS = ('ProgramFiles', 'ProgramFiles(x86)', 'ProgramW6432', 'LOCALAPPDATA', 'USERPROFILE')
STORE_TOOLS_LENGTH = 122
# Real Shell 9.7.0 members: the longest one (in the bundled OCI Python SDK),
# the one that failed first in the lab, and a folder that passes 248.
DEEP_PYTHON = ('lib/Python3.13/Lib/site-packages/oci/distributed_database/models/'
               'upload_distributed_autonomous_database_signed_certificate_and_generate_wallet_details.py')
DEEP_PLUGIN = ('lib/mysqlsh/plugins/gui_plugin/debugger/scripts/regression/sql_editor/'
               'columns_ordered_by_ordinal_position.js')
DEEP_FOLDER_FILE = ('lib/mysqlsh/plugins/mrs_plugin/db_schema/mysql_rest_service_metadata.msm.project/'
                    'releases/deployment/mysql_rest_service_metadata_deployment_4.0.0.sql')


def archive_bytes(root, extras=()):
    """A Windows Shell zip: the required layout plus the deep members."""
    entries = [('dir', '', b''), ('dir', 'bin', b''), ('dir', 'lib', b''), ('dir', 'lib/mysqlsh', b''),
               ('dir', 'share', b''), ('dir', 'share/mysqlsh', b''), ('file', 'LICENSE.txt', b'license'),
               ('file', 'bin/mysqlsh.exe', b'program', 0o755), ('file', 'bin/python313.dll', b'library'),
               ('file', DEEP_PYTHON, b'deep python'), ('file', DEEP_PLUGIN, b'deep plugin'),
               ('file', DEEP_FOLDER_FILE, b'deep folder')] + list(extras)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as contents:
        for item in entries:
            kind, name, data = item[:3]
            info = zipfile.ZipInfo(root + ('/' + name if name else '') + ('/' if kind == 'dir' else ''))
            info.create_system = 3
            mode = item[3] if len(item) > 3 else 0o644
            info.external_attr = ((stat.S_IFDIR if kind == 'dir' else stat.S_IFREG) | mode) << 16
            contents.writestr(info, data)
    return stream.getvalue()


def native(path):
    return connector.extended_path(path)


class Response(io.BytesIO):
    def __init__(self, body, url):
        super().__init__(body)
        self.url, self.length, self.status = url, None, 200
        self.headers = Message()
        self.headers['Content-Length'] = str(len(body))

    def geturl(self):
        return self.url


class DeepShellTreeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='myflames-longpath-')
        self.addCleanup(temp.cleanup)
        # realpath: the walk compares resolved paths with the allowed root.
        self.base = os.path.realpath(temp.name)
        # Pad so the tools folder is as long as a Store copy's.
        padding = 'p' * max(1, STORE_TOOLS_LENGTH - len(self.base) - len(os.sep + os.sep + 'tools'))
        self.tools = os.path.join(self.base, padding, 'tools')
        self.install = os.path.join(self.tools, 'mysqlsh')
        os.makedirs(self.install, 0o700)
        for folder in (self.tools, self.install):
            os.chmod(folder, 0o700)  # makedirs gives the mode to the last folder only.
        # A failed test can leave deep files that an ordinary rmtree cannot remove.
        self.addCleanup(shell._remove, os.path.join(self.base, padding))
        self.lock = copy.deepcopy(shell.load_lock())
        self.entry = self.lock['archives']['win32-x64']
        self.entry.setdefault('version', self.lock['version'])
        # Windows: the walk's and the tools guard's allowed root. POSIX: never
        # read the machine's /etc/mysql.
        for patcher in (patch.dict(os.environ, {'MYFLAMES_USER_PROFILE': self.base}),
                        patch.object(connector, 'MYSQLSH_SYSTEM_CONFIG_DIR', os.path.join(self.base, 'etc-mysql'))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def pin(self, body):
        self.entry['size'] = len(body)
        self.entry['sha256'] = hashlib.sha256(body).hexdigest()
        return body

    def test_deep_archive_extracts_checks_and_removes(self):
        body = self.pin(archive_bytes(self.entry['root']))
        part = os.path.join(self.install, '.mysqlsh-download-test.part')
        with open(part, 'wb') as handle:
            handle.write(body)
        os.chmod(part, 0o600)
        stage = tempfile.mkdtemp(prefix='.mysqlsh-stage-', dir=self.install)
        job = shell.InstallJob('win32-x64', self.entry, self.install)
        with shell.open_verified(part, self.entry, job) as handle:
            shell._extract(handle, stage, self.entry, 'win32-x64', job)
        deep_python = os.path.join(stage, *DEEP_PYTHON.split('/'))
        deep_plugin = os.path.join(stage, *DEEP_PLUGIN.split('/'))
        deep_folder = os.path.dirname(os.path.join(stage, *DEEP_FOLDER_FILE.split('/')))
        self.assertGreaterEqual(len(self.tools), STORE_TOOLS_LENGTH)
        self.assertGreater(len(deep_python), 300)
        self.assertGreaterEqual(len(deep_plugin), 260)
        self.assertGreater(len(deep_folder), 248)
        for path, data in ((deep_python, b'deep python'), (deep_plugin, b'deep plugin')):
            with open(native(path), 'rb') as handle:
                self.assertEqual(handle.read(), data)
        self.assertTrue(os.path.isdir(native(deep_folder)))
        binary = shell._structure(stage, 'win32-x64')
        self.assertEqual(binary, os.path.join(stage, 'bin', 'mysqlsh.exe'))
        with patch.object(connector.os, 'lstat', wraps=os.lstat) as lstat:
            connector._check_shell_tree_trust(os.path.realpath(binary))
        raw = [call[0][0] for call in lstat.call_args_list]
        walked = {connector.logical_path(path) for path in raw}
        self.assertIn(deep_plugin, walked)
        if os.name == 'nt':
            # Every OS call of the walk gets the extended form, whatever LongPathsEnabled says.
            self.assertTrue(raw)
            self.assertEqual([path for path in raw if not path.startswith('\\\\?\\')], [])
        if os.name == 'nt':
            self.assertIn(deep_python, walked)  # The Python home is walked on Windows only.
        shell._remove(part)
        shell._remove(stage)
        self.assertFalse(os.path.lexists(native(stage)))
        self.assertEqual(os.listdir(self.install), [])

    def test_install_publish_reinstall_and_remove_with_deep_paths(self):
        for patcher in (
                patch.dict(os.environ, {'MYFLAMES_TOOLS_DIR': self.tools, 'MYFLAMES_DESKTOP_DATA': '',
                                        'MYFLAMES_BUNDLED_CLIENT_DIR': ''}),
                patch.object(shell, '_JOB', None),
                patch.object(shell, 'host_platform', return_value='win32-x64'),
                patch.object(shell, 'load_lock', side_effect=lambda: shell.validate_lock(copy.deepcopy(self.lock))),
                patch.object(shell.tls, 'https_context', return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)),
                # The synthetic program is not a real executable: never run or parse it.
                patch.object(shell, '_check_binary'), patch.object(shell, '_probe_version'),
                patch.object(shell.subprocess, 'Popen', side_effect=AssertionError('No executable may run'))):
            patcher.start()
            self.addCleanup(patcher.stop)
        network = patch.object(shell.urllib.request, 'build_opener')
        opener = network.start().return_value
        self.addCleanup(network.stop)

        def install(extras=()):
            body = self.pin(archive_bytes(self.entry['root'], extras))
            opener.open.side_effect = None
            opener.open.return_value = Response(body, self.entry['url'])
            shell.start_install()
            if shell._JOB and shell._JOB.thread:
                shell._JOB.thread.join(60)
                self.assertFalse(shell._JOB.thread.is_alive(), 'Installer worker did not stop')
            return shell.status()['job']

        result = install()
        self.assertEqual(result['state'], 'done', result)
        bin_dir = shell.installed_bin_dir()
        self.assertIsNotNone(bin_dir, 'The deep installed tree must pass the trust walk')
        target = os.path.dirname(bin_dir)
        deep_python = os.path.join(target, *DEEP_PYTHON.split('/'))
        self.assertGreater(len(deep_python), 300)
        with open(native(deep_python), 'rb') as handle:
            self.assertEqual(handle.read(), b'deep python')
        # A new pin retires the deep tree, publishes the new one, then removes the old one.
        result = install(extras=[('file', 'newfile', b'new')])
        self.assertEqual(result['state'], 'done', result)
        self.assertEqual(shell.installed_bin_dir(), bin_dir)
        with open(native(os.path.join(target, 'newfile')), 'rb') as handle:
            self.assertEqual(handle.read(), b'new')
        self.assertEqual(sorted(os.listdir(self.install)), ['installed.json', os.path.basename(target)])
        shell._remove(target)
        self.assertFalse(os.path.lexists(native(target)))

    @unittest.skipUnless(os.name == 'nt', WINDOWS_ONLY)
    def test_this_host_spells_tree_paths_in_the_extended_form(self):
        extended = native(self.tools)
        self.assertTrue(extended.startswith('\\\\?\\'), extended)
        self.assertEqual(connector.logical_path(extended), self.tools)
        top = os.path.join(self.install, 'd' * 60)
        deep = os.path.join(top, *['d' * 60] * 4) + '\\file.txt'
        self.assertGreater(len(deep), 300)
        os.makedirs(native(os.path.dirname(deep)))
        with open(native(deep), 'w') as handle:
            handle.write('x')
        self.assertTrue(os.path.isfile(native(deep)))
        shell._remove(top)
        self.assertFalse(os.path.lexists(native(top)))

    @unittest.skipUnless(os.name == 'nt', WINDOWS_ONLY)
    def test_ordinary_deep_path_fails_and_is_named_when_long_paths_are_off(self):
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\FileSystem') as key:
                enabled = winreg.QueryValueEx(key, 'LongPathsEnabled')[0]
        except OSError:
            enabled = 0  # Absent means the default: off.
        if enabled:
            self.skipTest(LONG_PATHS_ON)
        folder = os.path.join(self.install, 'f' * 120)
        os.makedirs(native(folder))
        deep = os.path.join(folder, 'g' * 120)
        self.assertGreaterEqual(len(deep), 260)
        with self.assertRaises(OSError) as caught:
            os.open(deep, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.assertIn('longer than Windows allows (%d characters). Nothing was installed.' % len(deep),
                      shell._error_text(caught.exception))
        fd = os.open(native(deep), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        shell._remove(folder)
        self.assertFalse(os.path.lexists(native(folder)))



def literal(path):
    """The \\\\?\\ spelling of an absolute drive path, without the trimming of
    trailing periods and spaces that extended_path (GetFullPathNameW) applies."""
    return path if path.startswith('\\\\?\\') else '\\\\?\\' + path


def make_junction(link, target):
    """A directory junction at *link* (any length, any name) to the ordinary
    folder *target*: True when made."""
    try:
        import _winapi
        _winapi.CreateJunction(target, literal(link))
    except (ImportError, AttributeError, OSError):
        cmd = os.path.join(os.environ.get('SYSTEMROOT', r'C:\Windows'), 'System32', 'cmd.exe')
        subprocess.run([cmd, '/c', 'mklink', '/J', literal(link), target], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    try:
        info = os.lstat(literal(link))
    except OSError:
        return False
    return bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def make_link_to(link, target):
    """A directory link at *link* whose final path is exactly *target*, a name
    Windows would otherwise trim (a trailing period or space): a symbolic link
    with an extended target, else mklink /J. True when one resolves there."""
    attempts = [lambda: os.symlink(literal(target), literal(link), target_is_directory=True)]
    cmd = os.path.join(os.environ.get('SYSTEMROOT', r'C:\Windows'), 'System32', 'cmd.exe')
    attempts.append(lambda: subprocess.run([cmd, '/c', 'mklink', '/J', literal(link), literal(target)],
                                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, timeout=30))
    for attempt in attempts:
        try:
            attempt()
            if os.path.normcase(os.path.realpath(literal(link))) == os.path.normcase(literal(target)):
                return True
        except (OSError, subprocess.SubprocessError):
            pass
        shell._remove(link)  # A link that names the twin must not stay (*link* is an ordinary name).
    return False


@unittest.skipUnless(os.name == 'nt', WINDOWS_ONLY)
class WindowsShellLinkTests(unittest.TestCase):
    """Real junctions and links in a Shell tree on the Windows file system."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='myflames-longlink-')
        self.addCleanup(temp.cleanup)
        self.base = os.path.realpath(temp.name)
        self.trusted = os.path.join(self.base, 'trusted')
        self.outside = os.path.join(self.base, 'outside')
        padding = 'p' * max(1, STORE_TOOLS_LENGTH - len(self.trusted) - 1)
        self.prefix = os.path.join(self.trusted, padding, 'mysqlsh-9.7.0-win32-x64')
        # Remove links and deep folders before TemporaryDirectory does.
        self.addCleanup(shell._remove, self.trusted)
        for folder in ('bin', os.path.join('lib', 'mysqlsh'), os.path.join('share', 'mysqlsh')):
            os.makedirs(native(os.path.join(self.prefix, folder)))
        self.binary = os.path.join(self.prefix, 'bin', 'mysqlsh.exe')
        os.makedirs(self.outside)
        self.canary = os.path.join(self.outside, 'canary.txt')
        for path in (self.binary, self.canary):
            with open(native(path), 'wb') as handle:
                handle.write(b'x')
        roots = patch.dict(os.environ, {'MYFLAMES_USER_PROFILE': self.trusted})
        roots.start()
        self.addCleanup(roots.stop)

    def walk(self):
        saved = {key: os.environ.pop(key) for key in WALK_ROOTS if key in os.environ}
        try:
            connector._check_shell_tree_trust(os.path.realpath(self.binary))
        finally:
            os.environ.update(saved)

    def deep_folder(self):
        folder = os.path.join(self.prefix, 'lib', 'mysqlsh', 'plugins', *['d' * 40] * 4)
        os.makedirs(native(folder))
        return folder

    def test_the_tree_passes_without_links(self):
        self.deep_folder()
        self.walk()

    def test_a_deep_junction_out_of_the_trusted_root_is_refused(self):
        link = os.path.join(self.deep_folder(), 'plug')
        self.assertGreater(len(link), 260)
        if not make_junction(link, self.outside):
            self.skipTest(NO_LINK)
        with self.assertRaisesRegex(ValueError, 'outside its trusted installation root'):
            self.walk()

    def test_remove_leaves_a_junction_target_and_its_files_intact(self):
        deep = os.path.join(self.deep_folder(), 'plug')
        shallow = os.path.join(self.prefix, 'lib', 'mysqlsh', 'plug')
        for link in (deep, shallow):
            if not make_junction(link, self.outside):
                self.skipTest(NO_LINK)
        shell._remove(self.prefix)
        self.assertFalse(os.path.lexists(native(self.prefix)))
        self.assertTrue(os.path.isdir(self.outside))
        with open(self.canary, 'rb') as handle:
            self.assertEqual(handle.read(), b'x')

    def test_a_link_to_a_name_windows_would_trim_is_refused(self):
        # Created through \\?\ (Win32 trims these names otherwise); the twin
        # without the period or space is clean, the trimmed name holds a
        # junction out of the trusted root.
        stash = os.path.join(self.trusted, 'stash')
        plug = os.path.join(self.prefix, 'lib', 'mysqlsh', 'plug')
        for trimmed, twin in ((os.path.join(stash, 'foo.'), os.path.join(stash, 'foo')),
                              (os.path.join(stash, 'foo '), os.path.join(stash, 'foo')),
                              (os.path.join(stash, 'bar.', 'sub'), os.path.join(stash, 'bar', 'sub'))):
            with self.subTest(target=trimmed):
                for folder in (trimmed, twin):
                    os.makedirs(literal(folder), exist_ok=True)
                if not make_junction(os.path.join(trimmed, 'inner'), self.outside):
                    self.skipTest(NO_LINK)
                if not make_link_to(plug, trimmed):
                    self.skipTest(NO_LINK)
                with self.assertRaisesRegex(ValueError, 'must be local'):
                    self.walk()
                shell._remove(plug)
                self.walk()  # The same tree without the link passes.

    def test_an_entry_windows_would_trim_is_refused(self):
        folder = os.path.join(self.prefix, 'lib', 'mysqlsh')
        for name in ('foo.', 'foo '):
            with self.subTest(name=name):
                os.makedirs(literal(os.path.join(folder, 'foo')), exist_ok=True)
                os.makedirs(literal(os.path.join(folder, name)))
                with self.assertRaisesRegex(ValueError, 'ends in a period or a space'):
                    self.walk()
                os.rmdir(literal(os.path.join(folder, name)))  # extended_path would name the twin.
                self.walk()


if __name__ == '__main__':
    unittest.main()
