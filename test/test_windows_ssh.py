"""ssh on Windows: the tunnel's listener check and the known_hosts files.

- myflames checks that the tunnel's own ssh is the only listener on its
  local port: ssh_tunnel reads the system's TCP listener table with owner
  process ids (``windows_listeners``, iphlpapi.dll from System32 by its full
  path) and uses a tunnel only while its own ssh.exe is the sole listener on
  that port, at any address (the checks themselves run with rows a test
  chooses in test_ssh_tunnel.TestListenerOwner).
- Every ssh myflames starts that verifies a host key reads host keys only
  from the user's own known_hosts files and myflames' own file, not from
  %ProgramData%\\ssh\\ssh_known_hosts.

Most tests here run on any system (table parsing, a stand-in for the
iphlpapi call, command lines under a Windows-shaped ``os.name``); the
WindowsListenerTableTest class reads the real table on Windows. Run with a
throwaway HOME and USERPROFILE (run-tests.sh, the Windows desktop workflow).
"""
import ctypes
import os
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from myflames import sftp, ssh_tunnel  # noqa: E402
from myflames.ssh_tunnel import Listener, Spec, TunnelError, TunnelManager  # noqa: E402

AF_INET, AF_INET6 = 2, 23
LISTEN = 2  # MIB_TCP_STATE_LISTEN
#: A process id that is not the tunnel's ssh.
OTHER_PID = 2 ** 31 - 7


class RunningProcess(object):
    """A tunnel's ssh as the listener check sees it: a process id, still running."""

    def __init__(self, pid):
        self.pid = pid

    def poll(self):
        return None


def tunnel_on(port, pid):
    """A tunnel whose ssh (process *pid*) listens on local *port*."""
    tunnel = ssh_tunnel.Tunnel(Spec('bastion', '', 0, '127.0.0.1', 3306))
    tunnel.port, tunnel.process = port, RunningProcess(pid)
    return tunnel


def system_root(test):
    """A Windows folder stand-in with System32\\iphlpapi.dll, as SYSTEMROOT
    for the rest of *test*: its path."""
    temp = tempfile.TemporaryDirectory()
    test.addCleanup(temp.cleanup)
    root = os.path.realpath(temp.name)
    os.mkdir(os.path.join(root, 'System32'))
    with open(os.path.join(root, 'System32', 'iphlpapi.dll'), 'wb'):
        pass
    patch = mock.patch.dict(os.environ, {'SYSTEMROOT': root})
    patch.start()
    test.addCleanup(patch.stop)
    return root


def table_v4(rows):
    """A MIB_TCPTABLE_OWNER_PID, laid out from the Windows header: dwState,
    dwLocalAddr, dwLocalPort, dwRemoteAddr, dwRemotePort, dwOwningPid."""
    raw = struct.pack('<I', len(rows))
    for address, port, pid in rows:
        raw += struct.pack('<I4s2s2x4sII', LISTEN, socket.inet_aton(address), struct.pack('!H', port),
                           b'\0' * 4, 0, pid)
    return raw


def table_v6(rows):
    """A MIB_TCP6TABLE_OWNER_PID: ucLocalAddr[16], dwLocalScopeId,
    dwLocalPort, ucRemoteAddr[16], dwRemoteScopeId, dwRemotePort, dwState,
    dwOwningPid."""
    raw = struct.pack('<I', len(rows))
    for address, port, pid in rows:
        raw += struct.pack('<16sI2s2x16sIIII', socket.inet_pton(socket.AF_INET6, address), 0,
                           struct.pack('!H', port), b'\0' * 16, 0, 0, LISTEN, pid)
    return raw


class ListenerTableParsingTest(unittest.TestCase):

    def test_rows_read_address_port_and_owner(self):
        self.assertEqual(ssh_tunnel.parse_tcp_table(table_v4([('127.0.0.1', 56992, 2528), ('0.0.0.0', 445, 4)]),
                                                    AF_INET),
                         [Listener('127.0.0.1', 56992, 2528), Listener('0.0.0.0', 445, 4)])
        self.assertEqual(ssh_tunnel.parse_tcp_table(table_v6([('::', 45555, 8180), ('::1', 3306, 77)]), AF_INET6),
                         [Listener('::', 45555, 8180), Listener('::1', 3306, 77)])
        self.assertEqual(ssh_tunnel.parse_tcp_table(table_v4([]), AF_INET), [])
        self.assertEqual((ssh_tunnel._ROW4.size, ssh_tunnel._ROW6.size), (24, 56))

    def test_a_short_table_is_an_error_not_fewer_rows(self):
        raw = table_v4([('127.0.0.1', 1, 2), ('127.0.0.1', 3, 4)])
        for cut in (raw[:2], raw[:-1]):
            with self.assertRaises(ValueError):
                ssh_tunnel.parse_tcp_table(cut, AF_INET)


class FakeIphlpapi(object):
    """GetExtendedTcpTable as ctypes calls it: each family answers from a list
    of (status, required size, table bytes)."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []
        self.restype = self.argtypes = None

    def __call__(self, buffer, size, order, family, table_class, reserved):
        self.calls.append((family, table_class, order, reserved))
        status, required, raw = self.answers[family].pop(0)
        if status == 0:
            ctypes.memmove(buffer, raw, len(raw))
        elif status == 122:
            size._obj.value = required
        return status


class WindowsListenersReaderTest(unittest.TestCase):
    """windows_listeners() through a stand-in for iphlpapi."""

    def setUp(self):
        self.root = system_root(self)

    def read(self, answers):
        fake = FakeIphlpapi(answers)
        library = mock.Mock(GetExtendedTcpTable=fake)
        with mock.patch.object(ctypes, 'WinDLL', create=True, return_value=library) as load:
            try:
                return ssh_tunnel.windows_listeners(), fake
            finally:
                # By its full path in System32, never by name.
                load.assert_called_once_with(os.path.join(self.root, 'System32', 'iphlpapi.dll'))

    def test_iphlpapi_is_loaded_only_from_system32(self):
        self.assertEqual(ssh_tunnel.iphlpapi_path(), os.path.join(self.root, 'System32', 'iphlpapi.dll'))
        # A Windows folder that is not an absolute path (even one that has
        # the file from the current folder), or the file missing there:
        # nothing is loaded and the tunnel is refused (fail closed).
        cwd = os.getcwd()
        os.chdir(os.path.dirname(self.root))
        self.addCleanup(os.chdir, cwd)
        self.check_refused(os.path.basename(self.root))
        os.remove(os.path.join(self.root, 'System32', 'iphlpapi.dll'))
        self.check_refused(self.root)

    def check_refused(self, *roots):
        for root in roots:
            with self.subTest(root=root), mock.patch.dict(os.environ, {'SYSTEMROOT': root}), \
                    mock.patch.object(ctypes, 'WinDLL', create=True) as load:
                with self.assertRaises(OSError):
                    ssh_tunnel.windows_listeners()
                load.assert_not_called()
                with self.assertRaises(TunnelError) as caught:
                    TunnelManager(listeners=ssh_tunnel.windows_listeners)._pick_port()
                self.assertTrue(str(caught.exception).startswith('Windows did not return its list of listening '
                                                                 'ports ('), caught.exception)
                load.assert_not_called()

    def test_both_families_listeners_only_and_a_grown_table_is_read_again(self):
        v4 = table_v4([('127.0.0.1', 50000, 10)])
        rows, fake = self.read({AF_INET: [(122, 200000, b''), (0, 0, v4)],
                                AF_INET6: [(0, 0, table_v6([('::', 50000, 11)]))]})
        self.assertEqual(rows, [Listener('127.0.0.1', 50000, 10), Listener('::', 50000, 11)])
        # TCP_TABLE_OWNER_PID_LISTENER for AF_INET, then AF_INET6; unsorted.
        self.assertEqual(fake.calls, [(AF_INET, 3, 0, 0), (AF_INET, 3, 0, 0), (AF_INET6, 3, 0, 0)])

    def test_any_other_answer_is_an_error(self):
        for answers in ({AF_INET: [(87, 0, b'')], AF_INET6: []},
                        {AF_INET: [(0, 0, table_v4([]))], AF_INET6: [(87, 0, b'')]},
                        {AF_INET: [(50, 0, b'')], AF_INET6: []},
                        {AF_INET: [(122, 100000, b'')] * 8, AF_INET6: []}):
            with self.subTest(answers=answers), self.assertRaises(OSError):
                self.read(answers)

    def test_no_ipv6_stack_means_no_ipv6_listeners(self):
        rows, _ = self.read({AF_INET: [(0, 0, table_v4([('127.0.0.1', 1, 2)]))], AF_INET6: [(50, 0, b'')]})
        self.assertEqual(rows, [Listener('127.0.0.1', 1, 2)])

    def test_an_unreadable_table_refuses_the_tunnel_with_the_reason(self):
        manager = TunnelManager(listeners=mock.Mock(side_effect=OSError(5, 'Access is denied')))
        with self.assertRaises(TunnelError) as caught:
            manager._pick_port()
        self.assertEqual(str(caught.exception), ssh_tunnel.LISTENERS_UNREADABLE % 'Access is denied')
        self.assertIn('did not use the tunnel', str(caught.exception))


@unittest.skipUnless(os.name == 'nt', 'Windows only: reads the real TCP listener table')
class WindowsListenerTableTest(unittest.TestCase):
    """The real GetExtendedTcpTable, without administrator rights."""

    def listen(self, family, address):
        return self.listen_on(family, address, 0)

    def listen_on(self, family, address, port, dual_stack=False):
        sock = socket.socket(family, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        # SO_REUSEADDR: a second socket can bind the same port.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if dual_stack:
            sock.setsockopt(getattr(socket, 'IPPROTO_IPV6', 41), getattr(socket, 'IPV6_V6ONLY', 27), 0)
        sock.bind((address, port))
        sock.listen(1)
        return sock.getsockname()[1]

    def test_a_listener_is_reported_with_this_process_id(self):
        port = self.listen(socket.AF_INET, '127.0.0.1')
        rows = ssh_tunnel.windows_listeners()
        self.assertIn(Listener('127.0.0.1', port, os.getpid()), rows)
        # The tunnel checks see it: this process's listener is "the tunnel's
        # own" only for this process id, another id is refused.
        manager = TunnelManager()
        self.assertIs(manager.listeners, ssh_tunnel.windows_listeners)
        manager._check_owner(tunnel_on(port, os.getpid()))
        with self.assertRaises(TunnelError) as caught:
            manager._check_owner(tunnel_on(port, OTHER_PID))
        self.assertEqual(str(caught.exception), ssh_tunnel.FOREIGN_LISTENER % port)

    def test_two_listeners_on_one_port_are_both_listed_and_refused(self):
        port = self.listen(socket.AF_INET, '127.0.0.1')
        self.listen_on(socket.AF_INET, '127.0.0.1', port)
        rows = [row for row in ssh_tunnel.windows_listeners() if row.port == port]
        self.assertEqual(rows, [Listener('127.0.0.1', port, os.getpid())] * 2)
        # Neither is the (stand-in) tunnel's ssh: refused.
        with self.assertRaises(TunnelError) as caught:
            TunnelManager()._check_owner(tunnel_on(port, OTHER_PID))
        self.assertEqual(str(caught.exception), ssh_tunnel.FOREIGN_LISTENER % port)

    def test_an_ipv6_listener_is_reported_too(self):
        try:
            port = self.listen(socket.AF_INET6, '::1')
        except OSError:
            self.skipTest('no IPv6 loopback on this computer')
        self.assertIn(Listener('::1', port, os.getpid()), ssh_tunnel.windows_listeners())

    def test_a_dual_stack_listener_is_reported_and_refused(self):
        try:
            port = self.listen_on(socket.AF_INET6, '::', 0, dual_stack=True)
        except OSError:
            self.skipTest('no IPv6 loopback on this computer')
        self.assertIn(Listener('::', port, os.getpid()), ssh_tunnel.windows_listeners())
        with self.assertRaises(TunnelError) as caught:
            TunnelManager()._check_owner(tunnel_on(port, OTHER_PID))
        self.assertEqual(str(caught.exception), ssh_tunnel.FOREIGN_LISTENER % port)


class WindowsKnownHostsTest(unittest.TestCase):
    """Every ssh that verifies a host key ignores the machine-wide known_hosts
    on Windows; POSIX keeps /etc/ssh (root-owned)."""

    #: What Windows OpenSSH 9.5 printed for ``ssh -G`` on the lab computer.
    WINDOWS_G = ('user tester\n'
                 'userknownhostsfile C:\\Users\\tester/.ssh/known_hosts C:\\Users\\tester/.ssh/known_hosts2\n'
                 'globalknownhostsfile __PROGRAMDATA__\\ssh/ssh_known_hosts __PROGRAMDATA__\\ssh/ssh_known_hosts2\n')

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace_file = os.path.join(os.path.realpath(temp.name), 'ssh_known_hosts')
        for patch in (mock.patch.object(sftp, '_session_option_keys', return_value=frozenset()),
                      mock.patch.object(sftp, '_knows_transport_option', return_value=False),
                      mock.patch.object(sftp, '_knows_use_keychain', return_value=False)):
            patch.start()
            self.addCleanup(patch.stop)

    def record(self, known_hosts):
        return dict(host='db.example', user='lab', port=2222, auth='agent', key_path='', _known_hosts=known_hosts)

    @staticmethod
    def global_options(options):
        return [value for value in options if value.startswith('GlobalKnownHostsFile=')]

    def test_null_device_names(self):
        for platform, null in (('nt', 'NUL'), ('posix', '/dev/null')):
            with self.subTest(platform=platform), mock.patch.object(os, 'name', platform):
                self.assertEqual(ssh_tunnel.null_file(), null)

    def test_the_tunnel_ignores_the_machine_wide_file_on_windows_only(self):
        spec = Spec('bastion', 'lab', 2222, 'db.internal', 3306)
        with mock.patch.object(os, 'name', 'nt'):
            argv = ssh_tunnel.ssh_argv('C:\\Windows\\System32\\OpenSSH\\ssh.exe', spec, 50123)
        self.assertEqual(self.global_options(argv), ['GlobalKnownHostsFile=NUL'])
        self.assertEqual(argv[argv.index('GlobalKnownHostsFile=NUL') - 1], '-o')
        self.assertEqual(argv[-4:], ['-L', '127.0.0.1:50123:db.internal:3306', '--', 'bastion'])
        with mock.patch.object(os, 'name', 'posix'):
            posix = ssh_tunnel.ssh_argv('/usr/bin/ssh', spec, 50123)
        self.assertEqual(self.global_options(posix), [])  # POSIX unchanged: /etc/ssh is root-owned.

    def test_known_hosts_config_drops_the_programdata_files_on_windows(self):
        with self.subTest('the defaults ssh -G prints'):
            done = subprocess.CompletedProcess([], 0, self.WINDOWS_G.encode(), b'')
            with mock.patch.object(os, 'name', 'nt'), mock.patch.object(sftp.subprocess, 'run', return_value=done):
                user, global_files = sftp.known_hosts_config('ssh.exe', {'ssh_host': 'db.example'})
            self.assertEqual(global_files, [])
            self.assertEqual([path.replace('\\', '/').rsplit('/', 1)[-1] for path in user],
                             ['known_hosts', 'known_hosts2'])
        with self.subTest('a GlobalKnownHostsFile from ssh_config, no user files printed'):
            # ssh -G prints a configured file expanded, and only that line:
            # still no global file, and the user's own files by default.
            done = subprocess.CompletedProcess(
                [], 0, b'globalknownhostsfile C:\\ProgramData\\ssh\\ssh_known_hosts\n', b'')
            with mock.patch.object(os, 'name', 'nt'), mock.patch.object(sftp.subprocess, 'run', return_value=done):
                user, global_files = sftp.known_hosts_config('ssh.exe', {'ssh_host': 'db.example'})
            self.assertEqual(global_files, [])
            self.assertEqual([os.path.basename(path) for path in user], ['known_hosts', 'known_hosts2'])
            # Without an ssh -G answer, still none.
            with mock.patch.object(os, 'name', 'nt'), \
                    mock.patch.object(sftp.subprocess, 'run', side_effect=OSError()):
                self.assertEqual(sftp.known_hosts_config('ssh.exe', {'ssh_host': 'db.example'})[1], [])

    def test_the_unknown_host_key_advice_uses_the_tunnels_known_hosts_files(self):
        # Interactive ssh on Windows also trusts the machine-wide file the
        # tunnel ignores; the advice names the same choice, so the key is
        # checked and saved where the tunnel looks.
        unknown = 'Host key verification failed.\r\n'
        spec = Spec('bastion', 'deploy', 0, 'db.internal', 3306)
        expected = {('nt', 0): 'ssh -o GlobalKnownHostsFile=NUL bastion',
                    ('nt', 2222): 'ssh -o GlobalKnownHostsFile=NUL -p 2222 bastion',
                    ('posix', 0): 'ssh bastion', ('posix', 2222): 'ssh -p 2222 bastion'}
        for (platform, port), command in expected.items():
            with self.subTest(platform=platform, port=port), mock.patch.object(os, 'name', platform):
                self.assertEqual(ssh_tunnel.failure_message(unknown, spec._replace(ssh_port=port)),
                                 'The SSH host key of bastion is not known yet. Run `%s` once in Terminal to '
                                 'check and accept it.' % command)

    @unittest.skipUnless(os.name == 'posix', 'POSIX paths')
    def test_known_hosts_config_keeps_global_files_on_posix(self):
        done = subprocess.CompletedProcess(
            [], 0, b'globalknownhostsfile /etc/ssh/ssh_known_hosts /etc/ssh/ssh_known_hosts2\n', b'')
        with mock.patch.object(sftp.subprocess, 'run', return_value=done):
            self.assertEqual(sftp.known_hosts_config('/usr/bin/ssh', {'ssh_host': 'db.example'})[1],
                             ['/etc/ssh/ssh_known_hosts', '/etc/ssh/ssh_known_hosts2'])

    def test_file_transfer_trusts_only_the_workspace_file_beside_the_users_own_on_windows(self):
        machine_wide = ['C:\\ProgramData\\ssh\\ssh_known_hosts']
        with mock.patch.object(os, 'name', 'nt'), \
                mock.patch.object(sftp, 'known_hosts_config', return_value=([], machine_wide)) as config:
            options = sftp.ssh_options(self.record(self.workspace_file), binary='ssh.exe')
        self.assertEqual(self.global_options(options), ['GlobalKnownHostsFile="%s"' % self.workspace_file])
        self.assertFalse(any(value.startswith('UserKnownHostsFile=') for value in options))
        config.assert_not_called()

    def test_every_ssh_options_branch_names_no_machine_wide_file_on_windows(self):
        with mock.patch.object(os, 'name', 'nt'):
            unpinned = sftp.ssh_options(self.record(None), binary='ssh.exe')
            pinned = sftp.ssh_options(self.record(self.workspace_file), binary='ssh.exe', pin_known_hosts=True,
                                      host_key_alias='[db.example]:2222')
        self.assertEqual(self.global_options(unpinned), ['GlobalKnownHostsFile=NUL'])
        self.assertEqual(self.global_options(pinned), ['GlobalKnownHostsFile=NUL'])
        self.assertIn('UserKnownHostsFile="%s"' % self.workspace_file, pinned)

    @unittest.skipUnless(os.name == 'posix', 'POSIX paths')
    def test_posix_ssh_options_are_unchanged(self):
        with mock.patch.object(sftp, 'known_hosts_config', return_value=([], ['/etc/ssh/ssh_known_hosts'])):
            options = sftp.ssh_options(self.record(self.workspace_file), binary='/usr/bin/ssh')
            bare = sftp.ssh_options(self.record(None), binary='/usr/bin/ssh')
        self.assertEqual(self.global_options(options),
                         ['GlobalKnownHostsFile="/etc/ssh/ssh_known_hosts" "%s"' % self.workspace_file])
        self.assertEqual(self.global_options(bare), [])

    def test_a_pinned_null_device_stays_nul_when_read_back(self):
        # Run over SSH compares ssh -G's pinned GlobalKnownHostsFile with the
        # null device (cluster_recovery); abspath would make it \\.\NUL.
        with mock.patch.object(os, 'name', 'nt'):
            self.assertEqual(sftp._paths_of('NUL'), ['NUL'])
        if os.name == 'posix':
            self.assertEqual(sftp._paths_of('/dev/null'), ['/dev/null'])


if __name__ == '__main__':
    unittest.main()
