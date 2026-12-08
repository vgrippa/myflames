# Copyright 2026 Vinicius Grippa / myflames contributors
# SPDX-License-Identifier: Apache-2.0
"""On-demand, read-only service evidence for one saved database connection.

The only host commands are a fixed systemctl show and a sudo permission
listing. The latter names restart or start --no-block (for Galera restart_all)
for sudoers matching but never executes them.
All files are read through the bounded regular-file SFTP reader. Nothing in
this module starts, stops, restarts, probes in the background or trusts a key.
"""
import datetime
import ipaddress
import math
import re

from . import dbops, galera_host, read_cancel, request_secrets, secret_store, sftp, ssh_connections, ssh_tunnel
from .connector import ConnectorError, terminal_text
from .workspace_store import ENDPOINT_FIELDS, _endpoint_fingerprint, _remote_key, remote_unit

SCHEMA = 'remote-service-1.0'
PATHS = tuple('/api/remote/' + suffix for suffix in
              ('access/list', 'access/get', 'access/save', 'access/delete', 'service', 'check'))
SQL_IDENTITY = 'SELECT @@pid_file, @@hostname, UNIX_TIMESTAMP(), @@version'
SQL_UPTIME = "SHOW GLOBAL STATUS LIKE 'Uptime'"
SQL_MAIN_PID = "SELECT THREAD_OS_ID FROM performance_schema.threads WHERE NAME = 'thread/sql/main'"
TIMEOUT = 20
OUTPUT_CAP = 65536


def _safe(text, *secrets):
    for secret in secrets:
        text = dbops.redact(text, secret)
    return terminal_text(text)


def _finite(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def _integer(value):
    if not isinstance(value, str) or re.fullmatch(r'[0-9]{1,20}', value) is None:
        return None
    return int(value)


def _positive_pid(value):
    if type(value) is int:
        return value if value > 0 else None
    pid = _integer(value)
    return pid if pid is not None and pid > 0 else None


def _epoch(value):
    """Never infer a remote timezone from this computer's local timezone."""
    if not isinstance(value, str) or not value:
        return None
    if re.fullmatch(r'@?[0-9]+(?:\.[0-9]+)?', value):
        number = _finite(value.lstrip('@'))
        return number if number is not None and number > 0 else None
    # Text fallback on older systemd. Strip systemd's C-locale weekday so
    # parsing does not depend on LC_TIME. Unknown timezone abbreviations remain
    # unknown, since e.g. CST has several meanings on different hosts.
    text = re.sub(r'^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) ', '', value)
    for suffix in (' UTC', ' GMT'):
        if text.endswith(suffix):
            text = text[:-len(suffix)] + ' +0000'
            break
    else:
        text = re.sub(r' ([+-][0-9]{2})\Z', r' \g<1>00', text)
    try:
        return datetime.datetime.strptime(text, '%Y-%m-%d %H:%M:%S %z').timestamp()
    except (ValueError, OverflowError):
        pass
    try:
        parsed = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _iso(epoch):
    if epoch is None:
        return None
    try:
        return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _duration(value):
    if not isinstance(value, str) or not value or value == 'infinity':
        return None
    if re.fullmatch(r'[0-9]+', value):
        number = _finite(value)
        return number / 1000000 if number is not None else None
    factors = {'us': 0.000001, 'ms': 0.001, 's': 1, 'min': 60, 'h': 3600, 'd': 86400, 'w': 604800}
    total = 0.0
    for token in value.split():
        match = re.fullmatch(r'([0-9]+(?:\.[0-9]+)?)(us|ms|s|min|h|d|w)', token)
        if match is None:
            return None
        number = _finite(match.group(1))
        if number is None:
            return None
        total += number * factors[match.group(2)]
    return total if math.isfinite(total) else None


def parse_show(text, units):
    """Parse systemd blocks, deduplicated by canonical Id; malformed facts stay null.

    systemctl prints properties in systemd's own order with a blank line
    between units, and reports the canonical Id for aliases (for example
    mariadb.service for mysql.service and mysqld.service). A repeated Id also
    starts a block so missing separators cannot merge two services' process
    evidence. Duplicate keys invalidate that fact instead of taking the last
    value, and inconsistent duplicate blocks for the same Id provide no
    evidence.
    """
    requested = tuple(units)
    if not requested:
        raise ValueError('Expected at least one service unit.')
    for unit in requested:
        if not isinstance(unit, str):
            raise ValueError('Expected a service unit name.')
        remote_unit(unit)
    blocks, order, block, duplicates = {}, [], {}, set()
    keys = set(galera_host.SERVICE_PROPERTIES.split(','))

    def finish():
        unit = block.get('Id')
        if not isinstance(unit, str):
            return
        try:
            remote_unit(unit)
        except ValueError:
            return
        if unit not in blocks and len(blocks) >= len(requested):
            return
        facts = dict(block)
        if unit not in blocks:
            blocks[unit] = facts
            order.append(unit)
        elif blocks[unit] != facts:
            blocks[unit] = None

    for line in str(text).splitlines() + ['']:
        if not line:
            finish()
            block, duplicates = {}, set()
            continue
        key, separator, value = line.partition('=')
        if not separator or key not in keys:
            continue
        if key == 'Id' and key in block:
            finish()
            block, duplicates = {}, set()
        if key in block:
            duplicates.add(key)
        block[key] = None if key in duplicates else value
    result = []
    for unit in order:
        facts = blocks.get(unit)
        if not facts:
            continue
        state = lambda key: facts.get(key) if re.fullmatch(r'[a-z][a-z-]{0,63}', facts.get(key) or '') else None
        result.append({'unit': unit, 'load_state': state('LoadState'), 'active_state': state('ActiveState'),
                       'sub_state': state('SubState'), 'main_pid': _integer(facts.get('MainPID')),
                       'started_at': _iso(_epoch(facts.get('ExecMainStartTimestamp'))),
                       'restarts': _integer(facts.get('NRestarts')), 'fragment_path': facts.get('FragmentPath') or None,
                       'timeout_stop_s': _duration(facts.get('TimeoutStopUSec')),
                       'timeout_start_s': _duration(facts.get('TimeoutStartUSec'))})
    return result


def parse_pid(data):
    if (not isinstance(data, bytes) or len(data) > 64
            or re.fullmatch(rb'[0-9]+\n?', data) is None):
        return None
    # PID 0 is not the service's process and cannot establish host identity.
    pid = int(data)
    return pid if pid > 0 else None


def choose_unit(saved, services, pid):
    if saved is not None:
        remote_unit(saved)
        exact = next((item for item in services if item['unit'] == saved), None)
        if exact is not None:
            return exact
        # A single queried alias resolves to its canonical Id (for example
        # mysql.service -> mariadb.service).
        return services[0] if len(services) == 1 else None
    if pid is not None and pid > 0:
        matches = [item for item in services if item['main_pid'] == pid]
        if len(matches) == 1:
            return matches[0]
    active = [item for item in services if item['active_state'] == 'active']
    return active[0] if len(active) == 1 else None


def prove(sql, service, pid, host_hostname, pid_source=None, ssh_user=None):
    service = service or {}
    if type(pid) is not int or pid <= 0:
        pid = None
    main_pid = service.get('main_pid')
    pid_ok = pid == main_pid if pid is not None and main_pid is not None else None
    # MainPID=0 explicitly means no process, never a matching PID.
    if main_pid == 0 and pid is not None:
        pid_ok = False
    started = _epoch(service.get('started_at'))
    now, uptime = _finite(sql.get('now')), _finite(sql.get('uptime'))
    time_ok = abs(started - (now - uptime)) <= 10 if None not in (started, now, uptime) else None

    def label(value):
        return value.strip().split('.')[0].casefold() if isinstance(value, str) and value.strip() else None

    sql_host, ssh_host = label(sql.get('hostname')), label(host_hostname)
    hostname_ok = sql_host == ssh_host if sql_host is not None and ssh_host is not None else None
    active_state = service.get('active_state')
    not_active = bool(sql.get('answered')) and active_state is not None and active_state != 'active'

    if pid_ok is False or time_ok is False or (pid_ok is None and hostname_ok is False) or not_active:
        status = 'failed'
        if not_active:
            detail = 'The unit is not active while the SQL server answers.'
        elif pid_ok is False:
            detail = 'The SQL process ID differs from the service MainPID.'
        elif time_ok is False:
            detail = 'The service start time differs by more than 10 seconds from SQL time minus Uptime.'
        else:
            detail = 'SSH /etc/hostname differs from SQL @@hostname while the process ID is unavailable.'
    elif pid_ok is True and time_ok is True and hostname_ok is False:
        status = 'warning'
        detail = 'The process ID and service start time match, but SSH /etc/hostname differs from SQL @@hostname.'
    elif pid_ok is True and time_ok is True and (pid_source == 'performance_schema' or hostname_ok is True):
        status = 'proved'
        detail = 'The process ID and service start time identify the SQL server on this host.'
    elif pid is None and time_ok is True and hostname_ok is True:
        status = 'warning'
        user_text = ssh_user or '<ssh user>'
        pid_file = sql.get('pid_file')
        pid_file_text = pid_file if _safe_path(pid_file, max_len=255) else 'the pid file'
        detail = 'Enable performance_schema, or add %s to the group that can read %s.' % (user_text, pid_file_text)
    else:
        status = 'unknown'
        detail = 'The process ID and service start time could not identify this SQL server.'

    main_pid_text = main_pid if main_pid is not None else 'unknown'
    if pid is not None:
        if pid_source in ('performance_schema', 'pid_file'):
            pid_detail = 'PID %d (%s); service MainPID %s.' % (pid, pid_source, main_pid_text)
        else:
            pid_detail = 'PID %d; service MainPID %s.' % (pid, main_pid_text)
    else:
        pid_detail = 'PID unavailable (neither performance_schema nor pid_file provided a process ID); service MainPID %s.' % main_pid_text

    return {'status': status, 'detail': detail, 'checks': [
        {'id': 'pid', 'ok': pid_ok, 'detail': pid_detail},
        {'id': 'start_time', 'ok': time_ok, 'detail':
         'Service start is within 10 seconds of SQL time minus Uptime.' if time_ok is True else
         'Service start differs by more than 10 seconds from SQL time minus Uptime.' if time_ok is False else
         'The service start time or SQL time and Uptime are unknown.'},
        {'id': 'hostname', 'ok': hostname_ok, 'detail':
         'SSH /etc/hostname matches SQL @@hostname.' if hostname_ok is True else
         'SSH /etc/hostname differs from SQL @@hostname.' if hostname_ok is False else
         'SSH /etc/hostname or SQL @@hostname is unavailable.'}]}


_HOSTILE_SUDO = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\ufffd]')
_SUDO_PLAIN_USER = re.compile(r'[a-z_][a-z0-9_-]*\Z')
_SUDO_OPTION_TOKEN = re.compile(r'!?[A-Za-z0-9_]+\Z')
_SUDO_DEFAULTS_HDR = re.compile(r'Matching Defaults entries for \S+ on \S+:\Z')
_SUDO_USER_HDR = re.compile(r'User \S+ may run the following commands on \S+:\Z')


_SUDO_ACTION_ARGS = {
    'restart': ('restart',),
    'restart_all': ('start', '--no-block'),
}
_SUDO_COMPANION_ARGS = (
    ('restart',),
    ('start',),
    ('stop',),
    ('start', '--no-block'),
)


def _sudo_action_args(unit, action='restart'):
    if action not in _SUDO_ACTION_ARGS:
        raise ValueError('Unsupported sudo check action.')
    if not isinstance(unit, str):
        raise ValueError('A systemd service unit is required.')
    remote_unit(unit)
    if unit == galera_host.BOOTSTRAP_UNIT:
        raise ValueError('Restart and restart_all sudo checks do not apply to the bootstrap unit.')
    return _SUDO_ACTION_ARGS[action]


def sudo_check_argv(unit, action='restart'):
    """Return the exact read-only sudo -l -l argv for one systemd action."""
    args = _sudo_action_args(unit, action)
    return ['sudo', '-n', '-l', '-l', '--', 'systemctl'] + list(args) + [unit]


def _is_all_user(user):
    return isinstance(user, str) and user.casefold() == 'all'


def _sudoers_line(user, unit, systemctl_path='/usr/bin/systemctl'):
    if _is_all_user(user):
        return None
    if not user:
        subject = '<ssh user>'
    elif not isinstance(user, str) or ssh_tunnel._SSH_USER.fullmatch(user) is None:
        return None
    elif _SUDO_PLAIN_USER.fullmatch(user) is not None:
        subject = user
    else:
        subject = '"%s"' % user
    if systemctl_path not in ('/usr/bin/systemctl', '/bin/systemctl'):
        systemctl_path = '/usr/bin/systemctl'
    if unit == galera_host.BOOTSTRAP_UNIT:
        return '%s ALL=(root) NOPASSWD: %s start %s, %s stop %s' % (
            subject, systemctl_path, unit, systemctl_path, unit)
    return '%s ALL=(root) NOPASSWD: %s restart %s, %s start %s, %s stop %s, %s start --no-block %s' % (
        subject, systemctl_path, unit, systemctl_path, unit, systemctl_path, unit, systemctl_path, unit)


def _sudo_command_suffix(unit, action='restart'):
    return ' '.join(_sudo_action_args(unit, action)) + ' ' + unit


def _expected_sudo_commands(unit, action='restart'):
    suffix = _sudo_command_suffix(unit, action)
    return ('/usr/bin/systemctl ' + suffix, '/bin/systemctl ' + suffix)


def _systemctl_path(command, unit, action='restart'):
    if command == '/bin/systemctl ' + _sudo_command_suffix(unit, action):
        return '/bin/systemctl'
    return '/usr/bin/systemctl'


def _clean_sudo_lines(output):
    if not isinstance(output, str) or len(output) > OUTPUT_CAP or _HOSTILE_SUDO.search(output) is not None:
        return None
    return output.split('\n')


def _sudo_printed_command(result, unit, action='restart'):
    """Return the single resolved command line older sudo printed, or None."""
    if not isinstance(result, dict):
        return None
    if result.get('truncated') or result.get('outcome') == 'unknown' or result.get('exit_code') != 0:
        return None
    lines = _clean_sudo_lines(result.get('output', ''))
    if lines is None:
        return None
    index = 0
    while index < len(lines) and (lines[index] == '' or lines[index].startswith('sudo: ')):
        index += 1
    remaining = [line for line in lines[index:] if line != '']
    if len(remaining) == 1 and remaining[0] in _expected_sudo_commands(unit, action):
        return remaining[0]
    return None


def sudo_needs_listing(result, unit, action='restart'):
    """True when older sudo exited 0 printing only the resolved command path."""
    return _sudo_printed_command(result, unit, action=action) is not None


def _parse_sudo_options(raw):
    if not raw or raw != raw.strip():
        return None
    tokens = [part.strip() for part in raw.split(',')]
    if any(_SUDO_OPTION_TOKEN.fullmatch(token) is None for token in tokens):
        return None
    if '!authenticate' in tokens and 'authenticate' in tokens:
        return None
    return set(tokens)


def _parse_matched_entry(lines, unit, action='restart'):
    """Parse sudo 1.9.15+ single Sudoers entry output from -l -l -- <cmd>."""
    index = 0
    while index < len(lines) and (lines[index] == '' or lines[index].startswith('sudo: ')):
        index += 1
    if index >= len(lines):
        return 'unknown', 'This sudo version did not show which rule matched.', None
    first = lines[index]
    if not (first == 'Sudoers entry:' or (first.startswith('Sudoers entry: ') and len(first) > len('Sudoers entry: '))):
        return 'unknown', 'This sudo version did not show which rule matched.', None
    index += 1
    seen = set()
    run_as_users = None
    options_raw = None
    in_commands = False
    command_count = 0
    matched = None
    while index < len(lines):
        line = lines[index]
        index += 1
        if line == '':
            if any(rest != '' for rest in lines[index:]):
                return 'unknown', 'This sudo version did not show which rule matched.', None
            break
        if matched is not None:
            return 'unknown', 'The sudo permission listing used a format myflames does not evaluate.', None
        if not in_commands:
            if line == '    Commands:':
                in_commands = True
                continue
            if line.startswith('    RunAsUsers: ') and 'RunAsUsers' not in seen:
                seen.add('RunAsUsers')
                run_as_users = line[len('    RunAsUsers: '):]
                continue
            if line.startswith('    RunAsGroups: ') and 'RunAsGroups' not in seen:
                seen.add('RunAsGroups')
                continue
            if line.startswith('    Options: ') and 'Options' not in seen:
                seen.add('Options')
                options_raw = line[len('    Options: '):]
                continue
            return 'unknown', 'The sudo permission listing used a format myflames does not evaluate.', None
        if line.startswith('\t') and len(line) > 1:
            command_count += 1
            continue
        if line.startswith('    Matched: ') and command_count > 0:
            matched = line[len('    Matched: '):]
            continue
        return 'unknown', 'The sudo permission listing used a format myflames does not evaluate.', None
    if matched not in _expected_sudo_commands(unit, action):
        return 'unknown', 'This sudo version did not show which rule matched.', None
    if _eval_runas_users(run_as_users) != 'applies':
        return 'unknown', 'The sudo rules use run-as specifications myflames does not evaluate.', matched
    if options_raw is None:
        return 'denied', None, matched
    options = _parse_sudo_options(options_raw)
    if options is None:
        return 'unknown', 'The sudo rules use Defaults or options myflames does not evaluate.', matched
    return ('ok', None, matched) if '!authenticate' in options else ('denied', None, matched)


def _parse_defaults_tokens(lines):
    tokens = []
    for line in lines:
        current = []
        in_quote = False
        escaped = False
        for ch in line:
            if escaped:
                current.append(ch)
                escaped = False
            elif ch == '\\':
                current.append(ch)
                escaped = True
            elif ch == '"':
                in_quote = not in_quote
                current.append(ch)
            elif ch == ',' and not in_quote:
                token = ''.join(current).strip()
                if not token:
                    return None
                tokens.append(token)
                current = []
            else:
                current.append(ch)
        if in_quote or escaped:
            return None
        token = ''.join(current).strip()
        if token:
            tokens.append(token)
    return tokens


def _eval_runas_users(raw):
    """Return 'applies', 'irrelevant', or 'unknown' for a RunAsUsers value."""
    if raw is None or not raw.strip():
        return 'unknown'
    tokens = [part.strip() for part in raw.split(',')]
    if any(not token or re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]*', token) is None for token in tokens):
        return 'unknown'
    if 'root' in tokens or 'ALL' in tokens:
        return 'applies'
    # Plain lowercase user names only; uppercase names could be an unexpanded Runas_Alias.
    if all(re.fullmatch(r'[a-z_][a-z0-9_.-]*', token) is not None for token in tokens):
        return 'irrelevant'
    return 'unknown'


def _classify_sudo_command(cmd, unit, printed=None, action='restart'):
    """Return 'exact', 'possible', 'irrelevant', or 'unknown' for one Commands entry line."""
    target_args = _sudo_action_args(unit, action)
    if not cmd or cmd[0].isspace() or cmd[-1].isspace():
        return 'unknown'
    if cmd == 'ALL' or (printed is not None and cmd == printed):
        return 'exact'
    if cmd in _expected_sudo_commands(unit, action):
        return 'possible'
    companions = tuple(
        path + ' ' + ' '.join(parts) + ' ' + unit
        for parts in _SUDO_COMPANION_ARGS if parts != target_args
        for path in ('/usr/bin/systemctl', '/bin/systemctl')
    )
    if cmd in companions:
        return 'irrelevant'
    if not cmd.startswith('/') or any(ch in cmd for ch in '*?[\\^$!\t'):
        return 'unknown'
    exe, _sep, _args = cmd.partition(' ')
    if (exe.endswith('/') or '//' in exe or '..' in exe.split('/')
            or re.fullmatch(r'/[A-Za-z0-9_./+-]+', exe) is None):
        return 'unknown'
    if exe.rsplit('/', 1)[-1] == 'systemctl':
        return 'unknown'
    return 'irrelevant'


def _parse_sudo_listing(lines, unit, printed=None, action='restart'):
    """Allowlist parser for older sudo `sudo -n -l -l` output (fail closed)."""
    state = 'header'
    seen_defaults = False
    defaults_lines = []
    entries = []
    current = None

    def finish_entry():
        nonlocal current
        if current is None:
            return True
        if not current['in_commands'] or not current['commands']:
            return False
        entries.append(current)
        current = None
        return True

    for line in lines:
        if state == 'header':
            if line == '' or line.startswith('sudo: '):
                continue
            if not seen_defaults and _SUDO_DEFAULTS_HDR.fullmatch(line) is not None:
                seen_defaults = True
                state = 'defaults'
                continue
            if _SUDO_USER_HDR.fullmatch(line) is not None:
                state = 'entries'
                continue
            return 'unknown', 'The sudo permission listing used a format myflames does not evaluate.'
        if state == 'defaults':
            if line.startswith('    ') and line[4:].strip():
                defaults_lines.append(line[4:])
                continue
            if line == '':
                state = 'after_defaults'
                continue
            if _SUDO_USER_HDR.fullmatch(line) is not None:
                state = 'entries'
                continue
            return 'unknown', 'The sudo permission listing used a format myflames does not evaluate.'
        if state == 'after_defaults':
            if line == '':
                continue
            if _SUDO_USER_HDR.fullmatch(line) is not None:
                state = 'entries'
                continue
            return 'unknown', 'The sudo permission listing used a format myflames does not evaluate.'
        if line == '':
            if not finish_entry():
                return 'unknown', 'The sudo permission listing used a format myflames does not evaluate.'
            continue
        if line == 'Sudoers entry:' or (line.startswith('Sudoers entry: ') and len(line) > len('Sudoers entry: ')):
            if not finish_entry():
                return 'unknown', 'The sudo permission listing used a format myflames does not evaluate.'
            current = {'run_as_users': None, 'run_as_groups': None, 'options': None,
                       'commands': [], 'in_commands': False, 'seen': set()}
            continue
        if current is None:
            return 'unknown', 'The sudo permission listing used a format myflames does not evaluate.'
        if not current['in_commands']:
            if line == '    Commands:':
                current['in_commands'] = True
                continue
            if line.startswith('    RunAsUsers: ') and 'RunAsUsers' not in current['seen']:
                current['seen'].add('RunAsUsers')
                current['run_as_users'] = line[len('    RunAsUsers: '):]
                continue
            if line.startswith('    RunAsGroups: ') and 'RunAsGroups' not in current['seen']:
                current['seen'].add('RunAsGroups')
                current['run_as_groups'] = line[len('    RunAsGroups: '):]
                continue
            if line.startswith('    Options: ') and 'Options' not in current['seen']:
                current['seen'].add('Options')
                current['options'] = line[len('    Options: '):]
                continue
            return 'unknown', 'The sudo permission listing used a format myflames does not evaluate.'
        if line.startswith('\t') and len(line) > 1:
            current['commands'].append(line[1:])
            continue
        return 'unknown', 'The sudo permission listing used a format myflames does not evaluate.'

    if state != 'entries' or not finish_entry():
        return 'unknown', 'The sudo permission listing used a format myflames does not evaluate.'

    defaults_tokens = _parse_defaults_tokens(defaults_lines)
    if defaults_tokens is None:
        return 'unknown', 'The sudo rules use Defaults or options myflames does not evaluate.'
    for token in defaults_tokens:
        if token.startswith('runas_default='):
            val = token[len('runas_default='):].strip().strip('"')
            if val != 'root':
                return 'unknown', 'The sudo rules use Defaults or options myflames does not evaluate.'

    last_definite_nopasswd = None
    possible_after_definite = set()
    for entry in entries:
        runas = _eval_runas_users(entry['run_as_users'])
        if runas == 'irrelevant':
            continue
        kinds = [_classify_sudo_command(cmd, unit, printed, action=action) for cmd in entry['commands']]
        if all(kind == 'irrelevant' for kind in kinds):
            continue
        if runas == 'unknown':
            return 'unknown', 'The sudo rules use run-as specifications myflames does not evaluate.'
        if 'unknown' in kinds:
            return 'unknown', 'The sudo rules use patterns myflames does not evaluate.'
        if entry['options'] is None:
            nopasswd = False
        else:
            options = _parse_sudo_options(entry['options'])
            if options is None:
                return 'unknown', 'The sudo rules use Defaults or options myflames does not evaluate.'
            nopasswd = '!authenticate' in options
        if 'exact' in kinds:
            last_definite_nopasswd = nopasswd
            possible_after_definite.clear()
        else:
            possible_after_definite.add(nopasswd)

    if last_definite_nopasswd is None:
        if not possible_after_definite:
            return 'denied', None
        if len(possible_after_definite) > 1:
            return 'unknown', 'The sudo rules list another systemctl path and myflames cannot tell whether it matches on this host.'
        deciding_nopasswd = next(iter(possible_after_definite))
    else:
        if any(tag != last_definite_nopasswd for tag in possible_after_definite):
            return 'unknown', 'The sudo rules list another systemctl path and myflames cannot tell whether it matches on this host.'
        deciding_nopasswd = last_definite_nopasswd

    if 'authenticate' in defaults_tokens:
        return 'unknown', 'The sudo rules use Defaults or options myflames does not evaluate.'
    if deciding_nopasswd:
        return 'ok', None
    if '!authenticate' in defaults_tokens:
        return 'unknown', 'The sudo rules use Defaults or options myflames does not evaluate.'
    return 'denied', None


def sudo_result(result, user, unit, listing=None, action='restart'):
    suffix = _sudo_command_suffix(unit, action)
    if _is_all_user(user):
        return {
            'status': 'unknown',
            'detail': 'A user named ALL conflicts with the sudoers ALL keyword. Use another SSH user name.',
            'sudoers_line': None,
        }
    user_text = user or '<ssh user>'
    line = _sudoers_line(user, unit)
    if line is None:
        return {
            'status': 'unknown',
            'detail': 'The SSH user name cannot be used in a sudoers rule.',
            'sudoers_line': None,
        }
    denied_detail = '%s cannot run systemctl %s through sudo without a password on this host.' % (user_text, suffix)
    ok_detail = '%s can run systemctl %s through sudo without a password on this host.' % (user_text, suffix)
    if not isinstance(result, dict):
        return {'status': 'unknown', 'detail': 'The sudo permission check did not finish.', 'sudoers_line': line}
    if result.get('truncated'):
        return {'status': 'unknown',
                'detail': 'The sudo permission listing exceeded the size limit and could not be checked.',
                'sudoers_line': line}
    exit_code = result.get('exit_code')
    if exit_code is None or result.get('outcome') == 'unknown':
        return {'status': 'unknown', 'detail': 'The sudo permission check did not finish.', 'sudoers_line': line}
    output = result.get('output', '')
    if not isinstance(output, str) or len(output) > OUTPUT_CAP:
        return {'status': 'unknown',
                'detail': 'The sudo permission listing exceeded the size limit and could not be checked.',
                'sudoers_line': line}
    if exit_code != 0:
        lower = output.lower()
        if exit_code == 127 and (re.search(r'sudo(?:\s*:\s*|\s+)(?:(?:command\s+)?not found|no such file)', lower)
                                 or re.search(r'(?:command\s+)?not found\s*:\s*sudo', lower)
                                 or 'command not found' in lower):
            return {'status': 'missing', 'detail': 'sudo is not installed on the SSH host.', 'sudoers_line': line}
        if ('a password is required' in lower or 'may not run' in lower or 'not allowed' in lower
                or (exit_code == 1 and not output.strip())):
            return {'status': 'denied', 'detail': denied_detail, 'sudoers_line': line}
        return {'status': 'unknown',
                'detail': 'The sudo permission check returned an unexpected error.',
                'sudoers_line': line}

    lines = _clean_sudo_lines(output)
    if lines is None:
        return {'status': 'unknown',
                'detail': 'The sudo permission listing used a format myflames does not evaluate.',
                'sudoers_line': line}
    printed = _sudo_printed_command(result, unit, action=action)
    if printed is not None:
        line = _sudoers_line(user, unit, _systemctl_path(printed, unit, action=action))
        if not isinstance(listing, dict):
            return {'status': 'unknown',
                    'detail': 'This sudo version did not show which rule matched.',
                    'sudoers_line': line}
        if listing.get('truncated'):
            return {'status': 'unknown',
                    'detail': 'The sudo permission listing exceeded the size limit and could not be checked.',
                    'sudoers_line': line}
        listing_code = listing.get('exit_code')
        if listing_code is None or listing.get('outcome') == 'unknown':
            return {'status': 'unknown', 'detail': 'The sudo permission check did not finish.', 'sudoers_line': line}
        listing_output = listing.get('output', '')
        if not isinstance(listing_output, str) or len(listing_output) > OUTPUT_CAP:
            return {'status': 'unknown',
                    'detail': 'The sudo permission listing exceeded the size limit and could not be checked.',
                    'sudoers_line': line}
        if listing_code != 0:
            return {'status': 'unknown',
                    'detail': 'The sudo permission listing could not be read.',
                    'sudoers_line': line}
        listing_lines = _clean_sudo_lines(listing_output)
        if listing_lines is None:
            return {'status': 'unknown',
                    'detail': 'The sudo permission listing used a format myflames does not evaluate.',
                    'sudoers_line': line}
        status, detail = _parse_sudo_listing(listing_lines, unit, printed=printed, action=action)
    else:
        status, detail, matched = _parse_matched_entry(lines, unit, action=action)
        if matched is not None:
            line = _sudoers_line(user, unit, _systemctl_path(matched, unit, action=action))
    if status == 'ok':
        return {'status': 'ok', 'detail': ok_detail, 'sudoers_line': line}
    if status == 'denied':
        return {'status': 'denied', 'detail': denied_detail, 'sudoers_line': line}
    return {'status': 'unknown', 'detail': detail, 'sudoers_line': line}


def check_sudo(run, user, unit, action='restart'):
    """Run the read-only one- or two-step sudo check for one systemd action."""
    _sudo_action_args(unit, action)
    if _is_all_user(user):
        return sudo_result(None, user, unit, action=action)
    result = run(sudo_check_argv(unit, action=action), allow_truncated=True)
    listing = None
    if sudo_needs_listing(result, unit, action=action):
        listing = run(['sudo', '-n', '-l', '-l'], allow_truncated=True)
    return sudo_result(result, user, unit, listing=listing, action=action)


def access(store, profile_id):
    value = store.remote_access_get(profile_id)
    if value is None:
        return None
    ssh = store.get('ssh_connection', value['ssh_connection_id']) if value['ssh_connection_id'] else None
    profile = store.get('profile', profile_id)
    return dict(
        ((key, value[key]) for key in ('profile_id', 'ssh_connection_id', 'unit', 'revision')),
        ssh_name=ssh.get('name') if ssh else None,
        valid=bool(profile and value['bound'] == {'endpoint_fingerprint': _endpoint_fingerprint(profile)}))


def suggestions(store, profile):
    host = (profile.get('host') or '').casefold()
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host in ('localhost', 'localhost.localdomain')
    tunnel_host = (profile.get('ssh_host') or '').casefold() if loopback else ''
    result = []
    for ssh in store.list('ssh_connection'):
        ssh_host = ssh['host'].casefold()
        reason = 'same_host' if ssh_host == host else 'tunnel_host' if tunnel_host and ssh_host == tunnel_host else None
        if reason:
            result.append({'ssh_connection_id': ssh['id'], 'name': ssh['name'], 'reason': reason})
    return sorted(result, key=lambda item: (item['name'].casefold(), item['ssh_connection_id']))


def base_report(store, profile_id):
    """Preflight contains no SQL/SSH or secret lookup, including missing links."""
    value = store.remote_access_get(profile_id) if profile_id else None
    report = {'schema': SCHEMA, 'profile_id': profile_id, 'revision': value['revision'] if value else None,
              'read_at': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'ssh': None,
              'unit': value['unit'] if value else None, 'units': [], 'service': None,
              'proof': prove({}, None, None, None),
              'sudo': {'status': 'unknown', 'detail': 'No service permission check has run.', 'sudoers_line': None},
              'systemd': None, 'state': 'no_link', 'reason': 'Link an SSH connection in Remote management.', 'notes': []}
    if value is None:
        return report
    if store.remote_access_effective(profile_id) is None:
        report.update(state='invalid_link', reason='The saved database endpoint changed. Save the SSH link again.')
    elif value['ssh_connection_id']:
        report.update(state='ready', reason=None)
    return report


def _ssh_failure(result, record):
    """Use the same classified sentences as the SFTP transport."""
    text = result.get('output', '')
    lower = text.lower()
    target = ssh_tunnel.target_text(ssh_connections.session_spec(record)['spec'])
    if 'remote host identification has changed' in lower or re.search(r'host key for .* has changed', lower):
        return sftp.SftpHostKeyChanged('%s has a different host key from the trusted one. '
                                       'Verify the change with the host administrator.' % target)
    if re.search(r'no .* host key is known for', lower) or 'host key verification failed' in lower:
        return sftp.SftpHostKeyUnknown('%s is not a trusted host yet.' % target)
    if 'permission denied' in lower or 'authentication failed' in lower:
        method = {'agent': 'your keys or agent', 'key': 'the selected key or its passphrase',
                  'password': 'the saved password'}[record['auth']]
        return sftp.SftpAuthError('SSH sign-in failed for %s: the server did not accept %s.' % (target, method))
    return sftp.SftpError('The SSH connection to %s was lost.' % target)


def _secret(record):
    if not record.get('secret_ref'):
        return None
    if not ssh_connections._bound(record):
        raise sftp.SftpAuthError('The saved SSH secret belongs to different connection details.')
    try:
        secret = secret_store.get_secret(record['secret_ref'], record.get('secret_backend'))
    except Exception:
        raise sftp.SftpAuthError('The saved SSH secret could not be read from the credential store.') from None
    if secret is None:
        raise sftp.SftpAuthError('The saved SSH secret is missing. Save it again or forget the saved secret.')
    request_secrets.capture(secret)
    return secret


def _safe_path(path, max_len=4096):
    return (isinstance(path, str) and path.startswith('/') and '..' not in path
            and len(path) <= max_len
            and re.fullmatch(r'[A-Za-z0-9_./-]{1,4096}', path) is not None)


def _file(remote, path, limit, notes):
    # Match read_small's path restriction before calling it so an invalid SQL
    # path is an unavailable file, while protocol/transport IO still aborts.
    if not _safe_path(path):
        notes.append('The SQL pid file path is not a safe absolute SFTP path.')
        return None
    try:
        return remote.read_small(path, limit=limit)
    except sftp.SftpError as exc:
        reason = getattr(exc, 'reason', None)
        if reason not in ('missing', 'permission', 'not_regular', 'too_large', 'changed'):
            raise
        # These refusals establish no process identity; they never authorize a
        # larger read, a sudo file command, or a different path.
        notes.append('%s: %s' % (path, str(exc)))
        return None


def read_service(store, profile_id, conn, guard=None, database_password=None):
    report = base_report(store, profile_id)
    if report['state'] != 'ready':
        return report
    link = store.remote_access_effective(profile_id)
    secret = None
    try:
        ssh = ssh_connections.get(store, link['ssh_connection_id'])
        report['ssh'] = {'id': ssh['id'], 'name': ssh['name'],
                         'target': ssh_tunnel.target_text(ssh_connections.session_spec(ssh)['spec']), 'host_key': 'unknown'}

        def current():
            read_cancel.check()
            if guard is not None:
                guard()
            if store.remote_access_effective(profile_id) != link:
                raise ValueError('Remote management changed. Refresh before reading the host again.')
            if ssh_connections.get(store, ssh['id']) != ssh:
                raise ValueError('The SSH connection changed. Refresh before reading the host again.')

        current()
        secret = _secret(ssh)
        sql = {'answered': False}
        pid, pid_source, hostname = None, None, None
        try:
            rows = conn.query_rows(SQL_IDENTITY)
            if rows and len(rows[0]) == 4:
                sql.update(pid_file=rows[0][0], hostname=rows[0][1], now=rows[0][2], answered=True)
        except ConnectorError as exc:
            report['notes'].append('SQL identity could not be read: ' + str(exc))
        read_cancel.check()
        try:
            rows = conn.query_rows(SQL_UPTIME)
            if rows and len(rows[0]) >= 2 and str(rows[0][0]).casefold() == 'uptime':
                sql['uptime'] = rows[0][1]
        except ConnectorError as exc:
            report['notes'].append('SQL Uptime could not be read: ' + str(exc))
        read_cancel.check()
        try:
            rows = conn.query_rows(SQL_MAIN_PID)
            if len(rows) == 1 and len(rows[0]) == 1:
                found = _positive_pid(rows[0][0])
                if found is not None:
                    pid, pid_source = found, 'performance_schema'
        except ConnectorError:
            pass

        def run(argv, allow_truncated=False):
            current()
            result = galera_host.run(argv, ssh, secret, TIMEOUT, cancel=read_cancel.current(),
                                     cap=OUTPUT_CAP, host_key_alias=_host_key_alias(ssh),
                                     read_only=True, before_login=current)
            read_cancel.check()
            if result.get('truncated') and allow_truncated:
                return result
            if result.get('exit_code') in (None, 255) or result.get('outcome') == 'unknown' or result.get('truncated'):
                raise _ssh_failure(result, ssh)
            report['ssh']['host_key'] = 'trusted'
            return result

        units = (link['unit'],) if link['unit'] else galera_host.SERVICE_CANDIDATES
        argv = ['systemctl', 'show', '--property=' + galera_host.SERVICE_PROPERTIES, '--timestamp=unix', '--'] + list(units)
        result = run(argv)
        output = result.get('output', '')
        if result['exit_code'] != 0 and 'timestamp' in output.lower() and re.search(
                r'(?:unrecognized|unknown|invalid|unsupported|not supported)', output, re.I):
            argv.remove('--timestamp=unix')
            result = run(argv)
            output = result.get('output', '')
        lower = output.lower()
        if (result['exit_code'] == 127 or 'system has not been booted with systemd' in lower
                or 'failed to connect to bus' in lower and 'host is down' in lower
                or re.search(r'systemctl: (?:command )?not found', lower)):
            report.update(systemd=False, state='not_systemd', reason='This SSH host does not run Linux with systemd.')
            return report
        # "not-found" units commonly make systemctl exit nonzero. Keep their
        # structured properties and distinguish absence from transport errors.
        services = parse_show(output, units)
        report['systemd'] = True if any(item['load_state'] is not None for item in services) else None
        report['units'] = [{key: item[key] for key in ('unit', 'load_state', 'active_state')} for item in services]
        if report['systemd'] is None:
            report['notes'].append('systemctl did not return readable service properties.')
        current()
        with sftp.SftpSession(secret=secret, before_login=current, host_key_alias=_host_key_alias(ssh),
                              pin_known_hosts=True, packet_timeout=TIMEOUT, **ssh_connections.session_spec(ssh)) as remote:
            current()
            if pid is None and isinstance(sql.get('pid_file'), str) and sql['pid_file'] not in ('', 'NULL'):
                raw = _file(remote, sql['pid_file'], 64, report['notes'])
                found = parse_pid(raw)
                if found is not None:
                    pid, pid_source = found, 'pid_file'
                elif raw is not None:
                    report['notes'].append('The pid file must contain only a process number and an optional newline (64 bytes maximum).')
            current()
            raw = _file(remote, '/etc/hostname', 255, report['notes'])
            if raw is not None:
                try:
                    hostname = raw.decode('utf-8').strip()
                except UnicodeError:
                    report['notes'].append('/etc/hostname is not UTF-8 text.')
        chosen = choose_unit(link['unit'], services, pid)
        report['service'] = chosen
        report['unit'] = chosen['unit'] if chosen else None
        report['proof'] = prove(sql, chosen, pid, hostname, pid_source=pid_source, ssh_user=ssh['user'])
        if chosen:
            report['sudo'] = check_sudo(run, ssh['user'], chosen['unit'])
        else:
            report['notes'].append('No single service unit could be selected. Save the service unit in Remote management.')
        current()
    except sftp.SftpError as exc:
        reason = getattr(exc, 'reason', None)
        if report['ssh'] is not None:
            report['ssh']['host_key'] = ('changed' if reason == 'host_key_changed' else 'unknown'
                                         if reason == 'host_key_unknown' else report['ssh']['host_key'])
        report.update(state='ssh_error', reason=_safe(str(exc), secret, database_password))
    finally:
        # Redact only untrusted text (notes, FragmentPath and SSH error text).
        # App-built sentences and sudoers_line use validated user/unit only.
        report['notes'] = [_safe(note, secret, database_password) for note in report['notes']]
        if report['service'] is not None and report['service']['fragment_path'] is not None:
            report['service']['fragment_path'] = _safe(report['service']['fragment_path'], secret, database_password)
    return report


def _host_key_alias(record):
    # Same lookup name as galera_host, pinned to the workspace trust file.
    port = record.get('port') or 22
    host = record['host'].lower()
    return '[%s]:%s' % (host, port) if port != 22 else host
