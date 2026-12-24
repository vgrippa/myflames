"""SSH tunnels for saved connections (stdlib, Python 3.7+).

A connection with ``ssh_host`` reaches its database through a local port
forward of the system ``ssh``, with the user's own ``~/.ssh/config``, keys
and agent (no password or passphrase prompt: ``BatchMode=yes``). Every
database client of such a connection (reads, editor sessions, writes and
lifecycle tools) connects over TCP to ``127.0.0.1`` and the tunnel's local
port; the database host and port are what the SSH host connects to.

Contract:

- Fields: ``ssh_host`` (a host name, an IP address or a ``Host`` alias of
  ``~/.ssh/config``), optional ``ssh_user`` and ``ssh_port``; validated by
  :func:`ssh_fields` (strict patterns, never starting with ``-``).
- One ``ssh`` per (SSH host, SSH user, SSH port, database host, database
  port), started as an argument list (never a shell) in its own process
  group: ``ssh -N -T -o BatchMode=yes -o ExitOnForwardFailure=yes
  -o LogLevel=DEBUG1 ... -L 127.0.0.1:LOCAL:DBHOST:DBPORT -- TARGET``. The
  local port is picked by binding 127.0.0.1:0; a forward that fails to bind
  is retried once.
- Ready only on ssh's own words, never on a TCP accept: ssh binds the local
  port after it signed in, and another local program could listen there
  first (the port is visible in ``ps``). ssh logs at DEBUG1 "Local forwarding
  listening on 127.0.0.1 port LOCAL." just before its bind, "channel N: new
  ... [port listener]" after the bind and listen succeeded, and "Entering
  interactive session." after every forward was set up (with
  ExitOnForwardFailure a failed bind ends ssh before that line). All three,
  in that order, within ``READY_TIMEOUT``, while ssh runs: ssh holds the port
  from then on. Otherwise ssh is stopped and its message mapped to plain
  words. Debug lines are only matched, never kept or shown. No probe
  connection is made (it would reach the database as an aborted connect).
- Windows only: myflames checks that the tunnel's own ssh is the only
  listener on its local port. TunnelManager reads the system's TCP listener
  table with owner process ids (:func:`windows_listeners`, iphlpapi.dll from
  System32 by its full path) and requires (a) that the tunnel's local port
  has no listener before ssh starts (else another port is picked), (b) that
  every listener on it, at any address, is the tunnel's own ssh.exe right
  after ssh's readiness line, and (c) the same each time the tunnel is handed
  to a client again. At (b) no client has the port yet: any other listener
  stops the tunnel with ``FOREIGN_LISTENER``. At (c) the tunnel is retired:
  never handed out again (the next use opens a new tunnel on a new port), its
  leases are no longer alive, and its ssh keeps running for the leases
  already held (a client of one may still be connected or reconnect) until
  the last is released, or close_all. A table that cannot be read refuses the
  tunnel the same way (fail closed); a tunnel whose ssh ended while it was
  checked is reported as stopped. POSIX does not read the table.
- Windows only: ssh never reads the machine-wide known_hosts file
  (``%ProgramData%\\ssh\\ssh_known_hosts``): ``GlobalKnownHostsFile=NUL``.
  Host keys come from the user's own known_hosts files.
- On POSIX each ssh is started by a small watchdog (``ssh_watchdog.py``)
  that leads the tunnel's process group and stops ssh when its pipe from
  this process closes, so a tunnel never outlives the process that opened
  it, even one killed with SIGKILL. On Windows each ssh.exe starts
  suspended, joins this process's job object (``win_job``, kill on job
  close) and only then runs, so it ends with this process however that ends
  (``taskkill /F`` included); when Windows refuses the job, ssh is stopped
  and the tunnel refused.
- Shared and reference counted by the code paths that use it (a lease per
  client invocation, per editor session, per lifecycle tool run); closed
  after ``IDLE_SECONDS`` without users, and always on shutdown. A tunnel
  that died is started again on the next use, never replaced under a
  running statement (that statement gets the client's own error).
- The process group of each tunnel is listed in the workspace's
  ``tool-groups-1.0`` file (lifecycle.ToolGroups, as a service group, within
  its ``MAX_GROUPS``), so the desktop app can stop it if it must kill the
  backend.
- ssh gets an allowlisted environment with the user's real home and agent
  socket (``MYFLAMES_SSH_HOME`` and ``MYFLAMES_SSH_AUTH_SOCK`` from the
  desktop app, whose backend runs with an isolated HOME); never a database
  password, which stays in the clients' option files.
"""
import atexit
import collections
import glob
import ntpath
import os
import posixpath
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

from .connector import ConnectorError

SSH_FIELDS = ('ssh_host', 'ssh_user', 'ssh_port')
#: Seconds to wait for the local end of a new tunnel to accept a connection.
READY_TIMEOUT = 15.0
#: Seconds a tunnel without users stays open.
IDLE_SECONDS = 300.0
#: Tunnels open at once. Their process groups count toward
#: lifecycle.ToolGroups.MAX_GROUPS together with dump, restore and clone tools.
MAX_TUNNELS = 8
#: Bytes of ssh's standard error kept for messages.
STDERR_KEEP = 16 * 1024
#: Windows: ports tried for a new tunnel before giving up when each one
#: already has a listener (see the module contract).
PORT_PICKS = 8

#: Windows: what a use of a tunnel is refused with when a listener on its
#: local port is not its own ssh.exe (the tunnel is stopped or retired).
FOREIGN_LISTENER = ("Another program on this computer is also listening on the SSH tunnel's local port %d, so "
                    "myflames stopped using the tunnel. Try again; if it keeps happening, check which program uses that "
                    "port.")
#: Windows: the listener table could not be read (fail closed).
LISTENERS_UNREADABLE = ("Windows did not return its list of listening ports (%s), so myflames could not confirm "
                        "that only the SSH tunnel listens on its local port and did not use the tunnel. Nothing was "
                        "sent. Try again.")
#: Windows: ssh said it listens, but the table does not show its listener.
LISTENER_MISSING = ("Windows does not list the SSH tunnel's own listener on local port %d, so myflames could not "
                    "confirm who receives its connections and stopped using the tunnel. Nothing was sent. Try again.")
#: Windows: every port offered for a new tunnel already had a listener.
PORTS_TAKEN = ("Every local port Windows offered for the SSH tunnel already had a listener (%d tries), so the tunnel "
               "was not opened. Try again; if it keeps happening, check which programs listen on this computer.")
#: A tunnel whose ssh ended before it could be handed out (the SSH host's name).
TUNNEL_STOPPED = 'The SSH tunnel through %s stopped. Try again.'

#: An SSH host name, address or Host alias: no option, user, port, path or
#: token syntax can get through. ``\Z``, not ``$`` (which also matches
#: before a final newline).
_SSH_HOST = re.compile(r'[A-Za-z0-9_][A-Za-z0-9._-]{0,252}\Z')
_SSH_USER = re.compile(r'[A-Za-z0-9_][A-Za-z0-9._@-]{0,127}\Z')
#: The database host as the SSH host resolves it (ssh's -L syntax).
_DB_NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9._-]{0,252}\Z')
_DB_IPV6 = re.compile(r'[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*(%[A-Za-z0-9_.-]+)?\Z')

_SSH_HOST_RULE = ('Enter the SSH host as a host name, an IP address or a Host alias from ~/.ssh/config: '
                  'letters, digits, dots, hyphens and underscores, not starting with a hyphen.')
_SSH_USER_RULE = ('Enter the SSH user as letters, digits, dots, hyphens, underscores or @, not starting with a '
                  'hyphen or @.')

#: Environment ssh may see: what the system needs, never database or cloud secrets.
_SSH_ENV = ('PATH', 'SYSTEMROOT', 'SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT', 'LANG', 'LC_ALL', 'LC_CTYPE',
            'TZ', 'TMPDIR', 'TEMP', 'TMP', 'PROGRAMDATA', 'ALLUSERSPROFILE', 'USERNAME', 'USER', 'LOGNAME')


class TunnelError(ConnectorError):
    """An SSH tunnel could not be opened (the message says why in plain words)."""

    #: True when this use was refused because the tunnel it found is retired
    #: (check (c)): the next acquire() for the spec opens a new tunnel on a
    #: new port, so a caller may try once more.
    retired = False


def _retired_error(error):
    error = TunnelError(str(error))
    error.retired = True
    return error


Spec = collections.namedtuple('Spec', 'ssh_host ssh_user ssh_port db_host db_port')


# ---- validation ------------------------------------------------------------------------

def _given(value):
    return value not in (None, '', 0) and value is not False


def ssh_fields(value):
    """The validated SSH fields of connection settings *value*: ``{}`` without
    SSH, else ``ssh_host`` and, when given, ``ssh_user`` and ``ssh_port``.
    Pasted spaces around the values are dropped, like the host field's;
    anything else outside the patterns is refused with what is allowed."""
    from .live import _blank, integer, trim
    host, user, port = value.get('ssh_host'), value.get('ssh_user'), value.get('ssh_port')
    for name, item in (('ssh_host', host), ('ssh_user', user)):
        if item is not None and not isinstance(item, str):
            raise ValueError('Invalid connection field: ' + name)
    host = trim(host or '')
    user = trim(user or '')
    if not host:
        if user or _given(port):
            raise ValueError('SSH user and SSH port need an SSH host. Enter the SSH host, or clear them.')
        return {}
    if any(_blank(c) for c in host):
        raise ValueError('The SSH host %r has a space in it. %s' % (host, _SSH_HOST_RULE))
    if '@' in host:
        raise ValueError('Enter the SSH user in SSH user, not in SSH host: %r.' % host)
    if ':' in host or '/' in host:
        raise ValueError('Enter only the SSH host name or alias in SSH host, and the port in SSH port: %r.' % host)
    if not _SSH_HOST.match(host):
        raise ValueError('%s Got %r.' % (_SSH_HOST_RULE, host))
    out = {'ssh_host': host}
    if user:
        if not _SSH_USER.match(user):
            raise ValueError('%s Got %r.' % (_SSH_USER_RULE, user))
        out['ssh_user'] = user
    if _given(port):
        number = integer(port, 'SSH port')
        if not 1 <= number <= 65535:
            raise ValueError('SSH port must be between 1 and 65535.')
        out['ssh_port'] = number
    return out


def forward_host(host):
    """The database host as written in ssh's ``-L`` argument: a name or IPv4
    address as is, an IPv6 address in brackets."""
    if isinstance(host, str) and _DB_NAME.match(host):
        return host
    if isinstance(host, str) and _DB_IPV6.match(host):
        return '[' + host + ']'
    raise ValueError('The database host %r cannot be used through SSH. Enter a host name or an IP address, as '
                     'the SSH host reaches the database.' % (host,))


def check_connection(options):
    """Refuse settings that cannot work through SSH, once *options* (validated
    connection fields) name an SSH host."""
    if not options.get('ssh_host'):
        return
    forward_host(options.get('host') or '127.0.0.1')
    if options.get('socket'):
        raise ValueError('A connection through SSH uses TCP; clear the socket path.')
    if str(options.get('ssl_mode') or '').upper() == 'VERIFY_IDENTITY':
        raise ValueError('VERIFY_IDENTITY cannot be used through SSH: the client checks the certificate against '
                         '127.0.0.1, the local end of the tunnel, not the database host. Choose VERIFY_CA.')


def spec_of(value):
    """The tunnel a connection (a dict or a connector object) needs, or None
    without SSH. Validates again, so a connection object built without
    live.connection_options fails closed rather than connecting directly."""
    get = value.get if isinstance(value, dict) else (lambda name: getattr(value, name, None))
    fields = ssh_fields({name: get(name) for name in SSH_FIELDS})
    if not fields:
        return None
    from .live import clean_host
    db_host = clean_host(get('host') or '127.0.0.1')
    forward_host(db_host)
    try:
        db_port = int(get('port') or 3306)
    except (TypeError, ValueError):
        raise ValueError('Port must be between 1 and 65535.')
    if not 1 <= db_port <= 65535:
        raise ValueError('Port must be between 1 and 65535.')
    return Spec(fields['ssh_host'], fields.get('ssh_user', ''), fields.get('ssh_port', 0), db_host, db_port)


def target_text(value):
    """"deploy@bastion:2222", "bastion": the SSH target of connection
    settings for labels and the audit trail, or None without SSH."""
    get = value.get if isinstance(value, dict) else (lambda name: getattr(value, name, None))
    host = get('ssh_host')
    if not isinstance(host, str) or not host.strip():
        return None
    user, port = get('ssh_user'), get('ssh_port')
    text = host.strip()
    if isinstance(user, str) and user.strip():
        text = user.strip() + '@' + text
    if _given(port) and not isinstance(port, bool):
        text += ':%s' % port
    return text


def through_text(value):
    """"Through SSH host bastion" for connection settings with SSH, else None."""
    host = value.get('ssh_host') if isinstance(value, dict) else getattr(value, 'ssh_host', None)
    if not isinstance(host, str) or not host.strip():
        return None
    return 'Through SSH host %s' % host.strip()


# ---- the ssh program and its environment -----------------------------------------------

#: Where ssh usually is on macOS and Linux when PATH does not name it.
_POSIX_FOLDERS = ('/usr/bin', '/usr/local/bin', '/opt/homebrew/bin', '/opt/local/bin')


def _is_program(path):
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _path_folders(path):
    """The absolute folders of a PATH value. Empty, ``.`` and other relative
    entries name the current folder (wherever myflames was started), so they
    are never searched; on Windows a folder needs a drive or a UNC share."""
    windows = os.name == 'nt'
    paths = ntpath if windows else posixpath
    for entry in (path or '').split(';' if windows else ':'):
        entry = entry.strip().strip('"') if windows else entry
        if not entry or not paths.isabs(entry):
            continue
        if windows and not paths.splitdrive(entry)[0]:
            continue
        yield entry


def find_ssh(path=None):
    """The ssh client, as an absolute path. Raises TunnelError.

    Windows: the OpenSSH client Windows ships (System32\\OpenSSH), else an
    ``ssh.exe`` (never ssh.bat, ssh.cmd or another PATHEXT name) in an
    absolute PATH folder. Elsewhere: ``ssh`` in an absolute PATH folder, else
    the usual system folders. *path* replaces the PATH value."""
    path = os.environ.get('PATH', '') if path is None else path
    if os.name == 'nt':
        root = (os.environ.get('SYSTEMROOT') or os.environ.get('SystemRoot') or os.environ.get('WINDIR')
                or 'C:\\Windows')
        candidates = []
        if ntpath.isabs(root) and ntpath.splitdrive(root)[0]:
            # Sysnative: a 32-bit process sees the 64-bit System32 under this name.
            candidates = [ntpath.join(root, 'System32', 'OpenSSH', 'ssh.exe'),
                          ntpath.join(root, 'Sysnative', 'OpenSSH', 'ssh.exe')]
        candidates += [ntpath.join(folder, 'ssh.exe') for folder in _path_folders(path)]
    else:
        folders = list(_path_folders(path))
        folders += [folder for folder in _POSIX_FOLDERS if folder not in folders]
        candidates = [posixpath.join(folder, 'ssh') for folder in folders]
    for candidate in candidates:
        if _is_program(candidate):
            return candidate
    raise TunnelError('ssh was not found. Install the OpenSSH client (on Windows: Settings, Optional features, '
                      'OpenSSH Client) and try again.')


def ssh_home():
    """The user's real home folder, where ~/.ssh lives: MYFLAMES_SSH_HOME
    (set by the desktop app, whose backend has an isolated HOME), else HOME
    (USERPROFILE on Windows)."""
    home = os.environ.get('MYFLAMES_SSH_HOME')
    if home and os.path.isabs(home):
        return home
    if os.name == 'nt':
        return os.environ.get('USERPROFILE') or os.path.expanduser('~')
    home = os.environ.get('HOME')
    if home and os.path.isabs(home):
        return home
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError, OSError):
        return os.path.expanduser('~')


def ssh_environment():
    """The environment of the ssh process: an allowlist plus the real home
    and agent socket. No MYSQL_PWD or other database setting, no cloud or
    vault secrets, no DISPLAY or SSH_ASKPASS (nothing may prompt)."""
    env = {key: os.environ[key] for key in _SSH_ENV if key in os.environ}
    home = ssh_home()
    env['HOME'] = home
    if os.name == 'nt':
        env['USERPROFILE'] = home
    agent = os.environ.get('MYFLAMES_SSH_AUTH_SOCK') or os.environ.get('SSH_AUTH_SOCK')
    if agent:
        env['SSH_AUTH_SOCK'] = agent
    return env


def null_file():
    """The null device as ssh options name it: ``NUL`` on Windows."""
    return 'NUL' if os.name == 'nt' else '/dev/null'


def ssh_argv(binary, spec, local_port):
    """The ssh command line of one tunnel, as a list. ``--`` ends the
    options, so the target is never read as one (it cannot start with ``-``
    anyway)."""
    argv = [binary, '-N', '-T', '-o', 'BatchMode=yes', '-o', 'ExitOnForwardFailure=yes',
            # The readiness signal (see the module contract); a command-line
            # option wins over any LogLevel in ssh_config.
            '-o', 'LogLevel=DEBUG1',
            # myflames never changes known_hosts, and runs no LocalCommand.
            '-o', 'UpdateHostKeys=no', '-o', 'PermitLocalCommand=no',
            # Agent and X11 forwarding stay off whatever ~/.ssh/config says;
            # the SFTP and host-key scan sessions pin the same (sftp.py
            # ssh_options, ssh_connections.py scan).
            '-o', 'ForwardAgent=no', '-o', 'ForwardX11=no',
            '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3']
    if os.name == 'nt':
        # Windows OpenSSH also reads %ProgramData%\ssh\ssh_known_hosts:
        # host keys come only from the user's own known_hosts (POSIX keeps
        # /etc/ssh, which root owns).
        argv += ['-o', 'GlobalKnownHostsFile=' + null_file()]
    if os.name == 'posix':
        # A shared master from the user's ControlMaster settings would own the
        # forward and could outlive this process; every tunnel has its own.
        argv += ['-o', 'ControlMaster=no', '-o', 'ControlPath=none']
    if spec.ssh_port:
        argv += ['-p', str(int(spec.ssh_port))]
    if spec.ssh_user:
        argv += ['-l', spec.ssh_user]
    argv += ['-L', '127.0.0.1:%d:%s:%d' % (int(local_port), forward_host(spec.db_host), int(spec.db_port)),
             '--', spec.ssh_host]
    return argv


def free_port():
    """A free TCP port on 127.0.0.1, as the system hands one out."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]
    finally:
        probe.close()


# ---- Windows: who listens on a local port ----------------------------------------------

#: One listening TCP socket: local address (text), port and owning process id.
Listener = collections.namedtuple('Listener', 'address port pid')

_AF_INET, _AF_INET6 = 2, 23
#: TCP_TABLE_CLASS: listening sockets only, each with its owning process id.
_TCP_TABLE_OWNER_PID_LISTENER = 3
_NO_ERROR, _ERROR_NOT_SUPPORTED, _ERROR_INSUFFICIENT_BUFFER = 0, 50, 122
#: MIB_TCPROW_OWNER_PID (24 bytes): state, local address (network order),
#: local port (network order in the low 16 bits), remote address, remote
#: port, owning pid.
_ROW4 = struct.Struct('<I4s2s2x4s4xI')
#: MIB_TCP6ROW_OWNER_PID (56 bytes): local address, scope id, local port,
#: remote address, remote scope id, remote port, state, owning pid.
_ROW6 = struct.Struct('<16s4x2s2x16s4x4x4xI')


def parse_tcp_table(raw, family):
    """The rows of a MIB_TCPTABLE_OWNER_PID (*family* AF_INET, 2) or
    MIB_TCP6TABLE_OWNER_PID (AF_INET6, 23) as Listener tuples. Raises
    ValueError when *raw* is shorter than its row count says."""
    if len(raw) < 4:
        raise ValueError('the listener table is truncated')
    count = struct.unpack_from('<I', raw, 0)[0]
    row = _ROW4 if family == _AF_INET else _ROW6
    if 4 + count * row.size > len(raw):
        raise ValueError('the listener table is truncated')
    found = []
    for index in range(count):
        fields = row.unpack_from(raw, 4 + index * row.size)
        if family == _AF_INET:
            _state, address, port, _remote, pid = fields
            text = socket.inet_ntoa(address)
        else:
            address, port, _remote, pid = fields
            text = _ipv6_text(address)
        found.append(Listener(text, struct.unpack('!H', port)[0], pid))
    return found


def _ipv6_text(packed):
    if hasattr(socket, 'inet_ntop'):
        try:
            return socket.inet_ntop(socket.AF_INET6, packed)
        except (OSError, ValueError):
            pass
    return ':'.join('%x' % group for group in struct.unpack('!8H', packed))


def iphlpapi_path():
    """iphlpapi.dll in the Windows System32 folder, by its full path: never a
    DLL search by name (which could find a copy in another folder). Raises
    OSError when the Windows folder is not an absolute path or the file is
    not there (the listener checks then fail closed)."""
    root = os.environ.get('SYSTEMROOT') or os.environ.get('SystemRoot') or 'C:\\Windows'
    if not os.path.isabs(root) or (os.name == 'nt' and not ntpath.splitdrive(root)[0]):
        raise OSError('the Windows folder is not an absolute path: %s' % root[:200])
    path = os.path.join(root, 'System32', 'iphlpapi.dll')
    if not os.path.isfile(path):
        raise OSError('%s was not found' % path[:200])
    return path


def windows_listeners():
    """Every listening TCP socket on this computer, IPv4 and IPv6, with the
    process that owns it: [Listener]. Reads iphlpapi's GetExtendedTcpTable
    (TCP_TABLE_OWNER_PID_LISTENER), which needs no administrator rights.
    Raises OSError when Windows cannot say."""
    import ctypes
    function = ctypes.WinDLL(iphlpapi_path()).GetExtendedTcpTable
    function.restype = ctypes.c_uint32
    function.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_int, ctypes.c_uint32,
                         ctypes.c_int, ctypes.c_uint32]
    found = []
    for family in (_AF_INET, _AF_INET6):
        size = ctypes.c_uint32(64 * 1024)
        for _attempt in range(8):
            capacity = size.value + 4096  # Room for listeners opened since the size was given.
            buffer = ctypes.create_string_buffer(capacity)
            size.value = capacity
            status = function(buffer, ctypes.byref(size), 0, family, _TCP_TABLE_OWNER_PID_LISTENER, 0)
            if status == _NO_ERROR:
                try:
                    found += parse_tcp_table(buffer.raw, family)
                except ValueError as exc:
                    raise OSError(str(exc)) from None
                break
            if status == _ERROR_NOT_SUPPORTED and family == _AF_INET6:
                break  # No IPv6 stack: nothing can listen there.
            if status != _ERROR_INSUFFICIENT_BUFFER:
                raise OSError(status, 'GetExtendedTcpTable failed with error %d' % status)
        else:
            raise OSError('the listener table kept growing while it was read')
    return found


# ---- what ssh said ---------------------------------------------------------------------

_FORWARD_FAILED = ('Address already in use', 'cannot listen to port', 'Could not request local forwarding')
#: ssh's debug lines ("debug1: ..."): matched for readiness, never kept or shown.
_DEBUG = re.compile(r'debug\d?:')
#: OpenSSH's DEBUG1 lines around a local forward (channels.c, ssh.c,
#: clientloop.c; checked against OpenSSH 10.3). The channel line reads
#: "channel 0: new port-listener [port listener] (inactive timeout: 0)" in
#: 9.x and later, "channel 0: new [port listener]" before.
_LISTENING = 'Local forwarding listening on 127.0.0.1 port %d.'
_LISTENER = re.compile(r'channel \d+: new (?:[\w-]+ )?\[port listener\]')
_SESSION = 'Entering interactive session.'


def _is_debug(line):
    return bool(_DEBUG.match(line))


def _without_debug(text):
    return '\n'.join(line for line in (text or '').splitlines() if not _is_debug(line.strip()))


def _lines(text):
    from .connector import terminal_text
    out = []
    for line in terminal_text(text or '').splitlines():
        line = line.strip()
        if line and not _is_debug(line) and not line.startswith('@@@') and not line.startswith('Warning: Permanently added'):
            out.append(line)
    return out


def forward_failed(text):
    return any(marker in (text or '') for marker in _FORWARD_FAILED)


def failure_message(text, spec, returncode=None):
    """ssh's standard error at an exit before the tunnel was ready, in plain
    words. Debug lines never decide the message or appear in it. When ssh
    wrote nothing, its exit status (*returncode*, when known) is named: on
    Windows, OpenSSH exits 255 before it logs anything when its environment
    lacks ProgramData."""
    text = _without_debug(text)
    host = spec.ssh_host
    port = ' on port %d' % spec.ssh_port if spec.ssh_port else ''
    lowered = text.lower()
    if 'remote host identification has changed' in lowered:
        return ('The SSH host key of %s has changed since it was saved in known_hosts. Check with the host\'s '
                'administrator before you connect; myflames never changes known_hosts.' % host)
    if 'host key verification failed' in lowered:
        # known_hosts keys a non-default port as [host]:port: check that one.
        command = '-p %d %s' % (spec.ssh_port, host) if spec.ssh_port and spec.ssh_port != 22 else host
        # Windows: the tunnel reads no machine-wide known_hosts (ssh_argv), but
        # ssh run by hand does, and would then connect without saving the key
        # where the tunnel looks: the same option makes it ask and save.
        command = ('ssh -o GlobalKnownHostsFile=%s ' % null_file() if os.name == 'nt' else 'ssh ') + command
        return ('The SSH host key of %s is not known yet. Run `%s` once in Terminal to check and accept it.'
                % (host, command))
    if 'permission denied' in lowered:
        return ('SSH host %s refused the sign-in (Permission denied). myflames signs in only with your SSH keys '
                'or agent, never a password: add the key to your agent (ssh-add), or set User and IdentityFile '
                'for %s in ~/.ssh/config.' % (host, host))
    if 'could not resolve hostname' in lowered:
        return ('Could not resolve the SSH host %s. Check the name, or the Host alias in ~/.ssh/config.' % host)
    connect = [line for line in _lines(text) if 'open failed' not in line]
    joined = '\n'.join(connect).lower()
    if 'connection refused' in joined:
        return ('SSH host %s refused the connection%s. Check the SSH port and that its SSH server is running.'
                % (host, port))
    if 'timed out' in joined:
        return 'Timed out connecting to SSH host %s%s. Check the network, VPN or firewall.' % (host, port)
    if 'no route to host' in joined or 'network is unreachable' in joined:
        return 'SSH host %s cannot be reached from this computer (no route). Check the network or VPN.' % host
    if forward_failed(text):
        return 'Could not open the local end of the SSH tunnel through %s (%s).' % (
            host, next((line for line in connect if forward_failed(line)), 'port in use'))
    if connect:
        detail = connect[-1]
    elif isinstance(returncode, int) and not isinstance(returncode, bool):
        if returncode < 0:
            status = 'signal %d' % -returncode
        elif returncode >= 0xC0000000:
            status = 'exit status 0x%08X' % returncode  # A Windows NTSTATUS, such as 0xC0000135.
        else:
            status = 'exit status %d' % returncode
        detail = 'ssh stopped (%s) without a message' % status
    else:
        detail = 'ssh stopped without a message'
    return 'The SSH tunnel through %s did not open: %s' % (host, detail[:300])


def channel_message(line, spec):
    """A forward that could not reach the database, as ssh logs it
    ("channel 2: open failed: connect failed: Connection refused")."""
    lowered = line.lower()
    where = '%s:%d' % (spec.db_host, spec.db_port)
    if 'administratively prohibited' in lowered:
        return ('SSH host %s does not allow port forwarding for this account (AllowTcpForwarding), so the database '
                'at %s cannot be reached through it.' % (spec.ssh_host, where))
    reason = line.split('connect failed:', 1)[1].strip() if 'connect failed:' in line else line.strip()
    if 'name or service not known' in lowered or 'nodename nor servname' in lowered or 'not known' in lowered:
        return 'SSH host %s could not resolve the database host %s.' % (spec.ssh_host, spec.db_host)
    return 'SSH host %s could not reach the database at %s (%s).' % (spec.ssh_host, where, reason[:200])


# ---- tunnels ---------------------------------------------------------------------------

def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _signal_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


class Announcement(object):
    """What ssh said about one start's forward on *port* (see the module
    contract): step 0 nothing yet, 1 listening line, 2 listener channel. When
    ssh enters its session, ``settled`` is set and ``ready`` tells whether
    that came after step 2. -1: the listening line was not followed by its
    channel (the bind failed), never ready."""

    def __init__(self, port):
        self.port = port
        self.step = 0
        self.ready = False
        self.settled = threading.Event()

    def hear(self, text):
        """One debug message (without its "debug1: " prefix)."""
        if self.settled.is_set():
            return
        if text == _SESSION:
            # Every forward was set up by now. Without this one's listener
            # (ClearAllForwardings in ssh_config, say) it never will be.
            self.ready = self.step == 2
            self.settled.set()
        elif self.step == 0 and text == _LISTENING % self.port:
            self.step = 1
        elif self.step == 1:
            if _LISTENER.match(text):
                self.step = 2
            elif text.startswith('Local forwarding listening on'):
                self.step = -1


class Tunnel(object):
    """One ssh process and the local port it listens on."""

    def __init__(self, spec):
        self.spec = spec
        self.users = 0
        self.process = None
        self.port = None
        self.ready = threading.Event()
        self.error = None
        self.idle_since = None
        self.stderr = bytearray()
        self.failures = collections.deque(maxlen=20)
        self.reader = None
        self.lock = threading.Lock()
        self.recorded = False

    def alive(self):
        process = self.process
        return process is not None and process.poll() is None

    def stderr_text(self):
        """ssh's standard error without its debug lines (the last STDERR_KEEP bytes)."""
        with self.lock:
            return bytes(self.stderr).decode('utf-8', 'replace')

    def _keep(self, raw):
        with self.lock:
            self.stderr.extend(raw + b'\n')
            if len(self.stderr) > STDERR_KEEP:
                del self.stderr[:len(self.stderr) - STDERR_KEEP]

    def _line(self, raw, announcement):
        line = raw.decode('utf-8', 'replace').strip()
        if _is_debug(line):
            # Matched for readiness, then dropped: debug output names key
            # files and fingerprints, and is never kept or shown.
            if announcement is not None:
                announcement.hear(line.split(':', 1)[1].strip())
            return
        self._keep(raw.rstrip(b'\r'))
        if 'open failed' in line:
            self.failures.append((time.monotonic(), line))

    def _read(self, pipe, announcement=None):
        """Drain ssh's standard error until it closes (ssh would block on a
        full pipe): debug lines go to *announcement*, the rest is kept."""
        pending = b''
        try:
            while True:
                chunk = pipe.read1(4096) if hasattr(pipe, 'read1') else pipe.read(4096)
                if not chunk:
                    break
                pending += chunk
                *lines, pending = pending.split(b'\n')
                if len(pending) > 8192:
                    pending = pending[-8192:]  # A line without end: keep its tail.
                for raw in lines:
                    try:
                        self._line(raw, announcement)
                    except Exception:  # pragma: no cover - never stop draining
                        pass
            if pending:
                self._line(pending, announcement)
        except (OSError, ValueError):
            pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass


class Lease(object):
    """One user's hold on a tunnel; release() once (later calls do nothing)."""

    host = '127.0.0.1'

    def __init__(self, manager, tunnel):
        self._manager, self._tunnel = manager, tunnel
        self.port = tunnel.port
        self.spec = tunnel.spec
        self._released = False
        self._lock = threading.Lock()

    def alive(self):
        """Whether its ssh still runs (and so still holds the port). Once it
        ended, another program may listen on that port: never connect to it.
        On Windows also whether its ssh is still the only listener there (a
        caller that reuses the port for a new client checks this first); a
        retired tunnel's lease is never alive again."""
        tunnel = self._tunnel
        if not (tunnel.error is None and tunnel.port == self.port and tunnel.alive()):
            return False
        try:
            self._manager._check_owner(tunnel)
        except TunnelError:
            return False
        return True

    def release(self):
        with self._lock:
            if self._released:
                return
            self._released = True
        self._manager._release(self._tunnel)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()


class TunnelManager(object):
    """The tunnels of this process (see the module contract)."""

    def __init__(self, idle_seconds=IDLE_SECONDS, ready_timeout=READY_TIMEOUT, max_tunnels=MAX_TUNNELS,
                 clock=time.monotonic, binary=None, listeners=None):
        self.idle_seconds = idle_seconds
        self.ready_timeout = ready_timeout
        self.max_tunnels = max_tunnels
        self.clock = clock
        self.binary = binary
        #: A function returning [Listener] for this computer (the listener
        #: owner checks of the module contract): windows_listeners on
        #: Windows, none elsewhere; tests pass their own rows.
        self.listeners = listeners if listeners is not None else (windows_listeners if os.name == 'nt' else None)
        self.lock = threading.Lock()
        self.tunnels = {}
        #: Tunnels retired at check (c) whose ssh still runs for the leases
        #: held on them: stopped by the last release, or close_all.
        self.retired = set()
        self.groups = None
        self._reaper = None
        self._wake = threading.Event()
        self._closing = threading.Lock()

    # -- process groups -------------------------------------------------------------

    def attach_groups(self, groups):
        """List tunnel process groups in *groups* (lifecycle.ToolGroups) from now on."""
        with self.lock:
            self.groups = groups

    def detach_groups(self, groups):
        with self.lock:
            if self.groups is groups:
                self.groups = None

    # -- leases ---------------------------------------------------------------------

    def acquire(self, spec):
        """A Lease on the tunnel for *spec*, started when needed. Raises TunnelError."""
        stale, evicted = [], []
        with self.lock:
            tunnel = self.tunnels.get(spec)
            if tunnel is not None and tunnel.ready.is_set() and (tunnel.error is not None or not tunnel.alive()):
                # Died (or failed to start): never reused. Its own users keep
                # their client's error; the next use starts a new one.
                del self.tunnels[spec]
                stale.append(tunnel)
                tunnel = None
            starter = tunnel is None
            if starter:
                # A retired tunnel's ssh still runs (and holds its process group).
                running = len(self.tunnels) + len(self.retired)
                if running >= self.max_tunnels:
                    idle = sorted((t for t in self.tunnels.values() if t.users == 0 and t.ready.is_set()),
                                  key=lambda t: t.idle_since or 0)
                    if len(idle) < running - self.max_tunnels + 1:
                        raise TunnelError('%d SSH tunnels are in use. Close a Query editor tab or wait for a '
                                          'running read to finish, then try again.' % self.max_tunnels)
                    for t in idle[:running - self.max_tunnels + 1]:
                        del self.tunnels[t.spec]
                        evicted.append(t)
                tunnel = Tunnel(spec)
                self.tunnels[spec] = tunnel
            tunnel.users += 1
            tunnel.idle_since = None
        for old in stale + evicted:
            self._stop(old)
        if starter:
            try:
                self._open(tunnel)
            except BaseException as exc:
                tunnel.error = exc if isinstance(exc, TunnelError) else TunnelError(str(exc) or type(exc).__name__)
                with self.lock:
                    if self.tunnels.get(spec) is tunnel:
                        del self.tunnels[spec]
                    tunnel.users -= 1
                tunnel.ready.set()
                self._stop(tunnel)
                if isinstance(exc, TunnelError):
                    raise
                if isinstance(exc, Exception):
                    raise tunnel.error from None
                raise
            with self.lock:
                kept = self.tunnels.get(spec) is tunnel
                if not kept:
                    tunnel.users -= 1
            if not kept:
                # close_all() ran while it opened (the workspace is closing):
                # never hand out a tunnel nothing would close.
                tunnel.error = TunnelError('The SSH tunnel through %s was closed while it opened; nothing was '
                                           'sent.' % spec.ssh_host)
                tunnel.ready.set()
                self._stop(tunnel)
                raise tunnel.error
            tunnel.ready.set()
            self._ensure_reaper()
        else:
            tunnel.ready.wait(self.ready_timeout * 2 + 10)
            if tunnel.error is not None or not tunnel.ready.is_set() or not tunnel.alive():
                self._release(tunnel)
                if tunnel.error is not None:
                    raise TunnelError(str(tunnel.error))
                raise TunnelError(TUNNEL_STOPPED % spec.ssh_host)
            try:
                # Check (c), Windows: handed to another client only while its
                # ssh is still the only listener on the port.
                self._check_owner(tunnel)
            except TunnelError as exc:
                self._retire(tunnel, exc)
                raise _retired_error(tunnel.error) from None
            with self.lock:
                error = tunnel.error
            if error is not None:
                # Retired by another use while this one checked it.
                self._release(tunnel)
                raise _retired_error(error)
        return Lease(self, tunnel)

    def lease(self, spec):
        """acquire() for a with statement."""
        return self.acquire(spec)

    def _release(self, tunnel):
        stop = False
        with self.lock:
            tunnel.users = max(0, tunnel.users - 1)
            if tunnel.users == 0:
                tunnel.idle_since = self.clock()
                if tunnel in self.retired:
                    # The last lease on a retired tunnel: its ssh stops now.
                    self.retired.discard(tunnel)
                    stop = True
        if stop:
            self._stop(tunnel)
        self._wake.set()

    # -- Windows: listeners on a tunnel's port ----------------------------------------

    def _port_listeners(self, port):
        """[Listener] on *port* at any address. Raises TunnelError when the
        table cannot be read: never a tunnel whose port could not be checked."""
        try:
            rows = list(self.listeners())
        except Exception as exc:
            reason = (getattr(exc, 'strerror', None) or str(exc) or type(exc).__name__).strip().rstrip('.')
            raise TunnelError(LISTENERS_UNREADABLE % reason[:200]) from None
        return [row for row in rows if row[1] == port]

    def _pick_port(self):
        """A local port for a new tunnel. Windows: one without any listener
        (including one this process's bind test cannot see), at most
        PORT_PICKS tries."""
        if self.listeners is None:
            return free_port()
        for _attempt in range(PORT_PICKS):
            port = free_port()
            if not self._port_listeners(port):
                return port
        raise TunnelError(PORTS_TAKEN % PORT_PICKS)

    def _check_owner(self, tunnel):
        """Windows: every listener on the tunnel's port is its own ssh.exe
        (there is no watchdog on Windows: the process is ssh itself), and
        that listener is there. A tunnel whose ssh ended before or while the
        table was read (close_all, another use's refusal, or ssh on its own)
        raises TUNNEL_STOPPED: its listener is gone for that reason, not
        another program's. Raises TunnelError; elsewhere does nothing."""
        if self.listeners is None:
            return
        process, port = tunnel.process, tunnel.port
        rows = self._port_listeners(port) if process is not None else []
        if process is None or tunnel.process is not process or process.poll() is not None:
            raise TunnelError(TUNNEL_STOPPED % tunnel.spec.ssh_host)
        pid = getattr(process, 'pid', None)
        if pid is None or any(row[2] != pid for row in rows):
            raise TunnelError(FOREIGN_LISTENER % port)
        if not rows:
            raise TunnelError(LISTENER_MISSING % port)

    def _retire(self, tunnel, error):
        """A running tunnel that failed check (c) when it was handed out
        again: never handed out again (it leaves self.tunnels, so the next use
        opens a new tunnel on a new port through check (a)), and its leases
        are no longer alive. Its ssh keeps running while other users hold it
        (stopping it would leave the port their clients use to the other
        listener) and stops when the last is released (_release) or at
        close_all; at once when nobody else holds it. Releases the caller's
        own use."""
        with self.lock:
            tunnel.users = max(0, tunnel.users - 1)
            if tunnel.error is None:
                tunnel.error = error
            if self.tunnels.get(tunnel.spec) is tunnel:
                del self.tunnels[tunnel.spec]
                self.retired.add(tunnel)
            # Else another use retired it already, or what dropped it
            # (close_all, a dead tunnel's replacement) stops it.
            stop = tunnel in self.retired and not tunnel.users
            if stop:
                self.retired.discard(tunnel)
        if stop:
            self._stop(tunnel)
        self._wake.set()

    def channel_problem(self, spec, since):
        """What ssh said about a forward that could not reach the database
        since *since* (time.monotonic()), in plain words, or None."""
        with self.lock:
            tunnel = self.tunnels.get(spec)
        if tunnel is None:
            return None
        lines = [line for at, line in list(tunnel.failures) if at >= since]
        return channel_message(lines[-1], spec) if lines else None

    # -- starting and stopping ------------------------------------------------------

    def _spawn(self, argv):
        kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                      env=ssh_environment())
        if os.name == 'posix':
            # Its own process group: a Ctrl+C in the terminal, or a signal to
            # the workspace's group, never ends the tunnel under a KILL QUERY.
            kwargs['start_new_session'] = True
            watchdog = watchdog_argv()
            if watchdog:
                # The watchdog leads the group and starts ssh in it; its
                # standard input is a pipe only this process writes to (and
                # never does): it closes when this process ends, however.
                argv = watchdog + ['--'] + list(argv)
                kwargs['stdin'] = subprocess.PIPE
        else:
            kwargs['creationflags'] = (getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
                                       | getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if os.name == 'nt':
                # Suspended until it is in this process's job (_join_job).
                from .win_job import CREATE_SUSPENDED
                kwargs['creationflags'] |= CREATE_SUSPENDED

        def spawn():
            return subprocess.Popen(argv, **kwargs)
        with self.lock:
            groups = self.groups
        if groups is None or os.name != 'posix':
            process = spawn()
            if os.name == 'nt':
                _join_job(process)
            return process, False
        try:
            process, recorded = groups.start(spawn, service=True)
        except ConnectorError as exc:
            if getattr(exc, 'limit', False):
                raise TunnelError(str(exc)) from None
            raise TunnelError('The workspace is closing; the SSH tunnel was not opened.') from None
        if not recorded:
            _signal_group(process.pid, 9)
            process.wait()
            _close_pipes(process)
            groups.settle(process.pid)
            raise TunnelError('Could not record the SSH tunnel for a safe shutdown, so it was stopped right after '
                              'it started.')
        return process, True

    def _open(self, tunnel):
        spec = tunnel.spec
        binary = self.binary or find_ssh()
        for attempt in (1, 2):
            port = self._pick_port()
            try:
                process, recorded = self._spawn(ssh_argv(binary, spec, port))
            except OSError as exc:
                raise TunnelError('Could not start ssh (%s): %s' % (binary, exc)) from None
            tunnel.process, tunnel.port, tunnel.recorded = process, port, recorded
            with tunnel.lock:
                tunnel.stderr = bytearray()
            announcement = Announcement(port)
            tunnel.reader = threading.Thread(target=tunnel._read, args=(process.stderr, announcement),
                                             name='ssh-tunnel-stderr', daemon=True)
            tunnel.reader.start()
            state = self._wait_ready(tunnel, announcement)
            if state == 'ready':
                # Check (b), Windows: its own ssh is the only listener on the
                # port; acquire() stops the tunnel when this raises (no client
                # has the port yet).
                self._check_owner(tunnel)
                return
            self._stop(tunnel, keep_state=True)
            text = tunnel.stderr_text()
            if state == 'exited' and attempt == 1 and forward_failed(text):
                continue  # Another program took the port first: once more with a new one.
            if state == 'no-forward':
                raise TunnelError('ssh signed in to %s but did not open the local end of the tunnel. Check '
                                  '~/.ssh/config for a setting such as ClearAllForwardings on that host.'
                                  % spec.ssh_host)
            if state == 'timeout':
                lines = _lines(text)
                raise TunnelError('The SSH tunnel through %s did not open within %d seconds.%s' % (
                    spec.ssh_host, int(self.ready_timeout),
                    (' ssh said: ' + lines[-1][:300]) if lines else ' Check the SSH host and the network.'))
            raise TunnelError(failure_message(text, spec, _exit_status(tunnel)))
        raise TunnelError(failure_message(tunnel.stderr_text(), spec, _exit_status(tunnel)))

    def _wait_ready(self, tunnel, announcement):
        """'ready', 'exited', 'no-forward' (ssh signed in without setting up
        this forward) or 'timeout' (real time, whatever the idle clock).

        Ready only once ssh itself said it listens on this start's port and
        entered its session (Announcement), while it still runs. A TCP
        connection to the port proves nothing: another local program may have
        taken it before ssh's bind, and a probe would reach the database as
        an aborted connect."""
        deadline = time.monotonic() + self.ready_timeout
        process = tunnel.process
        while True:
            settled = announcement.settled.wait(0.05)
            if process.poll() is not None:
                if tunnel.reader is not None:
                    tunnel.reader.join(2)
                return 'exited'
            if settled:
                return 'ready' if announcement.ready else 'no-forward'
            if time.monotonic() >= deadline:
                return 'timeout'

    def _stop(self, tunnel, keep_state=False):
        process = tunnel.process
        if process is None:
            return
        try:
            if process.poll() is None:
                if os.name == 'posix':
                    # The whole group: the watchdog and ssh (and a ProxyCommand).
                    _signal_group(process.pid, signal.SIGTERM)
                else:
                    process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    if os.name == 'posix':
                        _signal_group(process.pid, 9)
                    else:
                        process.kill()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
            else:
                process.wait()
            # A ProxyCommand child can outlive ssh in its group; the group id
            # cannot be reused while any member is left.
            if os.name == 'posix' and _group_alive(process.pid):
                _signal_group(process.pid, 9)
        finally:
            if tunnel.reader is not None:
                tunnel.reader.join(2)
            if process.stdin:
                try:
                    process.stdin.close()  # The watchdog's pipe.
                except OSError:
                    pass
            with self.lock:
                groups = self.groups
            if tunnel.recorded and groups is not None:
                # Unlisted once the group is confirmed gone (ToolGroups.settle).
                groups.settle(process.pid)
            tunnel.recorded = False
            if not keep_state:
                tunnel.process = None

    # -- idle close and shutdown ----------------------------------------------------

    def _ensure_reaper(self):
        with self.lock:
            if self._reaper is not None and self._reaper.is_alive():
                return
            self._reaper = threading.Thread(target=self._reap_loop, name='ssh-tunnel-idle', daemon=True)
            self._reaper.start()

    def _reap_loop(self):
        while True:
            self._wake.wait(min(max(self.idle_seconds / 4.0, 1.0), 30.0))
            self._wake.clear()
            self.reap()
            with self.lock:
                if not self.tunnels:
                    self._reaper = None
                    return

    def reap(self):
        """Stop tunnels idle for idle_seconds, and dead ones nobody uses."""
        now = self.clock()
        done = []
        with self.lock:
            for spec, tunnel in list(self.tunnels.items()):
                if not tunnel.ready.is_set() or tunnel.users:
                    continue
                if not tunnel.alive() or (tunnel.idle_since is not None and now - tunnel.idle_since >= self.idle_seconds):
                    del self.tunnels[spec]
                    done.append(tunnel)
        for tunnel in done:
            self._stop(tunnel)
        return len(done)

    def close_all(self):
        """Stop every tunnel now (shutdown). Leases still held keep their
        client's errors; a later acquire starts a new tunnel. Signals every
        tunnel first, then waits for each; a second caller (the workspace's
        shutdown deadline and its final close) waits for the first."""
        with self._closing:
            with self.lock:
                tunnels = list(self.tunnels.values()) + list(self.retired)
                self.tunnels.clear()
                self.retired.clear()
            for tunnel in tunnels:
                process = tunnel.process
                if os.name == 'posix' and process is not None and process.poll() is None:
                    _signal_group(process.pid, signal.SIGTERM)
            for tunnel in tunnels:
                # One still starting is stopped too: its starter then sees ssh
                # exit and reports the tunnel as not opened.
                self._stop(tunnel, keep_state=not tunnel.ready.is_set())

    def owned_groups(self):
        """Process groups to kill when this process must end at once (the
        desktop backend after a hung shutdown, backend-entry.py): every
        tunnel's, and every group listed in the attached ToolGroups (dump,
        restore and clone tools too). POSIX only; never waits on a lock for
        more than a moment."""
        found = set()
        locked = self.lock.acquire(timeout=0.5)
        try:
            tunnels, groups = list(self.tunnels.values()) + list(self.retired), self.groups
        finally:
            if locked:
                self.lock.release()
        for tunnel in tunnels:
            process = tunnel.process
            if process is not None and process.poll() is None:
                found.add(process.pid)
        if groups is not None:
            found.update(groups.snapshot(timeout=0.5))
        return sorted(found)

    def snapshot(self):
        """[(spec, users, port, alive)] for tests and diagnostics."""
        with self.lock:
            return [(t.spec, t.users, t.port, t.alive()) for t in self.tunnels.values()]


def watchdog_argv():
    """The command that starts ssh_watchdog.py, which the tunnel's ssh
    argument list follows (after ``--``), or None to start ssh directly."""
    from . import ssh_watchdog
    if getattr(sys, 'frozen', False):
        # The packaged backend (apps/desktop/scripts/backend-entry.py).
        return [sys.executable, ssh_watchdog.ARG] if sys.executable else None
    script = getattr(ssh_watchdog, '__file__', None)
    if not sys.executable or not script or not os.path.isfile(script):
        return None
    # -I: no PYTHON* variables, user site or script folder on sys.path.
    return [sys.executable, '-I', os.path.abspath(script)]


def _exit_status(tunnel):
    """The exit status of a tunnel's stopped ssh (or of the watchdog, which
    exits with ssh's), or None when it is not known."""
    return getattr(tunnel.process, 'returncode', None)


def _close_pipes(process):
    for pipe in (process.stdin, process.stderr):
        if pipe:
            try:
                pipe.close()
            except OSError:
                pass


def _join_job(process):
    """Windows: put *process* (an ssh.exe started suspended) in this
    process's job object and let it run, so it ends with this process however
    that ends (win_job). When Windows refuses, ssh is stopped before it ran
    and the tunnel is refused: never an ssh nothing would end."""
    from . import win_job
    try:
        win_job.JOB.adopt(process)
    except BaseException as exc:  # OSError from Windows, what ctypes raised, or Ctrl+C.
        # Nothing else knows this process yet (_spawn has not returned), so it
        # is stopped here whatever interrupted the adoption.
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        _close_pipes(process)
        if not isinstance(exc, Exception):
            raise
        reason = (getattr(exc, 'strerror', None) or str(exc) or type(exc).__name__).strip().rstrip('.')
        raise TunnelError('Windows could not tie the SSH tunnel to myflames (job object: %s), so ssh was stopped '
                          'before it connected. Nothing was sent.' % reason) from None


#: The tunnels of this process. The workspace attaches its ToolGroups and
#: closes them on shutdown; atexit closes them at a normal exit; the watchdog
#: (POSIX) or the job object (Windows) covers an exit without either.
TUNNELS = TunnelManager()
atexit.register(TUNNELS.close_all)


def channel_note(value, since):
    """" SSH host x could not reach ..." for a failed client invocation of
    connection *value* that started at *since*, or ''."""
    try:
        spec = spec_of(value)
    except ValueError:
        return ''
    if spec is None:
        return ''
    note = TUNNELS.channel_problem(spec, since)
    return ('; ' + note) if note else ''


# ---- ~/.ssh/config Host aliases --------------------------------------------------------

_MAX_CONFIG_FILES = 32
_MAX_CONFIG_BYTES = 256 * 1024
_MAX_HOSTS = 500


def _config_words(line):
    """Keyword and arguments of one ssh_config line ("Host a b", "Include=x", quoted words)."""
    line = line.strip()
    if not line or line.startswith('#'):
        return None, []
    match = re.match(r'^([A-Za-z]+)\s*(?:=\s*|\s+)(.*)$', line)
    if not match:
        return None, []
    words, rest = [], match.group(2)
    for quoted, plain in re.findall(r'"([^"]*)"|(\S+)', rest):
        word = quoted if quoted else plain
        if word.startswith('#') and not quoted:
            break
        words.append(word)
    return match.group(1).lower(), words


def config_hosts(home=None):
    """Host aliases of ~/.ssh/config and the files it Includes, sorted: the
    names a Host line gives, without patterns (``*``, ``?``), negations
    (``!``) or anything the SSH host field would refuse. Bounded: at most 32
    files of 256 KiB, 500 names."""
    home = home or ssh_home()
    base = os.path.join(home, '.ssh')
    seen_files, names = set(), {}

    def read(path, depth):
        if depth > 4 or len(seen_files) >= _MAX_CONFIG_FILES:
            return
        real = os.path.realpath(path)
        if real in seen_files or not os.path.isfile(real):
            return
        seen_files.add(real)
        try:
            with open(real, 'rb') as handle:
                data = handle.read(_MAX_CONFIG_BYTES)
        except OSError:
            return
        for line in data.decode('utf-8', 'replace').splitlines():
            keyword, words = _config_words(line)
            if keyword == 'host':
                for word in words:
                    if len(names) >= _MAX_HOSTS:
                        return
                    if any(c in word for c in '*?!') or not _SSH_HOST.match(word):
                        continue
                    names.setdefault(word.lower(), word)
            elif keyword == 'include':
                for word in words:
                    if word.startswith('~/') or word.startswith('~\\'):
                        pattern = os.path.join(home, word[2:])
                    elif word.startswith('~'):
                        continue  # Another user's home: not this user's configuration.
                    else:
                        # ssh reads a relative Include of a user file from ~/.ssh.
                        pattern = word if os.path.isabs(word) else os.path.join(base, word)
                    for match in sorted(glob.glob(pattern))[:_MAX_CONFIG_FILES]:
                        read(match, depth + 1)

    read(os.path.join(base, 'config'), 0)
    return sorted(names.values(), key=lambda name: name.lower())


def hosts_response():
    """``ssh-hosts-1.0``: the Host aliases for the connection form's SSH host
    pick list, and whether ssh is installed (with what to do when not)."""
    result = {'schema_version': 'ssh-hosts-1.0', 'hosts': [], 'ssh_found': True, 'message': ''}
    try:
        find_ssh()
    except TunnelError as exc:
        result.update(ssh_found=False, message=str(exc))
    try:
        result['hosts'] = config_hosts()
    except (OSError, ValueError):
        result['hosts'] = []
    return result
