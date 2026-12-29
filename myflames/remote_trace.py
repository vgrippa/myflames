# Copyright 2026 Vinicius Grippa / myflames contributors
# SPDX-License-Identifier: Apache-2.0
"""Reviewed, bounded host recordings. Programs come only from ebpf_catalog.

Plans and results belong to one workspace. Only explicit Host, readiness
and Record clicks may open SFTP; automatic reads use an existing session.
Host commands use the pinned SSH transport; a review never authorizes replacement program text.
"""
import contextlib
import copy
import datetime
import hashlib
import itertools
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time

from . import (dbops, galera_host, read_cancel, remote_actions, remote_service, review_tokens,
               secret_store, sftp, ssh_connections)
from .connector import ConnectorError, terminal_text

OPERATION = 'remote_trace'
OUTPUT_CAP = galera_host.TRACE_OUTPUT_CAP
MAX_RESULTS = 64
# 3600 s at 2 s per sample, with room for a limit timer that fires late.
MAX_SAVED_POINTS = 1900
MAX_SAVED_SCAN = 512  # Saved files of every connection, newest first.
SPAWN_WINDOW_S = 30
STOP_TIMEOUT_S = 15
SHUTDOWN_STOP_TIMEOUT_S = 3
STOP_REPEAT_DELAYS_S = (1, 2, 3, 5, 8, 13, 21, 34, 60)
TERMINAL = frozenset(('done', 'failed'))
FIELDS = {
    '/api/remote/host': frozenset(('connection', 'interval', 'open')),
    '/api/remote/trace/readiness': frozenset(('connection', 'open')),
    '/api/remote/trace/plan': frozenset(('connection', 'os', 'recordings', 'limit_s', 'interval_s')),
    '/api/remote/trace/run': frozenset(('token',)),
    '/api/remote/trace/list': frozenset(('connection',)),
}
for _operation in ('stop', 'save', 'delete'):
    FIELDS['/api/remote/trace/' + _operation] = frozenset(('collection_id',))
FIELDS['/api/remote/trace/get'] = frozenset(('collection_id', 'after'))
FIELDS['/api/remote/trace/result'] = frozenset(('collection_id', 'catalog_id'))
PATHS = tuple(FIELDS)
OPTIONAL_FIELDS = {'/api/remote/trace/readiness': frozenset(('open',))}
_LOCK = threading.RLock()
# Taken after _LOCK, never before it: Windows cannot delete a file that is being read.
_FILE_LOCK = threading.Lock()
# Across workspaces in this process as well as across profiles on one host.
_BUSY = {}
_CONNECTION_BUSY = {}


def _iso(value=None):
    return datetime.datetime.fromtimestamp(time.time() if value is None else value,
                                           datetime.timezone.utc).isoformat()


def _refuse(message, code='review'):
    raise remote_actions.RemoteActionRefusal(message, code=code)


def validate_request(path, payload):
    """Shared HTTP/direct-call validation, before credentials or host access."""
    optional = OPTIONAL_FIELDS.get(path, frozenset())
    required = FIELDS[path] - optional
    if not isinstance(payload, dict) or not required <= set(payload) or set(payload) - FIELDS[path]:
        if optional:
            _refuse('Send connection and optionally open.', 'invalid_request')
        _refuse('Send exactly these fields: %s.' % ', '.join(sorted(FIELDS[path])), 'invalid_request')
    if 'open' in FIELDS[path] and type(payload.get('open', False)) is not bool:
        _refuse('open must be true or false.', 'invalid_request')


def _check(payload, operation):
    path = '/api/remote/' + ('host' if operation == 'host' else 'trace/' + operation)
    validate_request(path, payload)


def _registry(workspace):
    if workspace is None or getattr(workspace, 'store', None) is None:
        raise ValueError('This operation requires a running workspace.')
    with _LOCK:
        value = getattr(workspace, 'remote_traces', None)
        if value is None:
            value = {'tokens': review_tokens.ReviewTokens(), 'plans': {}, 'jobs': {}, 'proofs': {}, 'closed': False}
            workspace.remote_traces = value
        return value


def _target(workspace, connection):
    from . import cluster_recovery
    if not isinstance(connection, dict):
        _refuse('Enter saved connection settings.', 'invalid_request')
    profile_id = remote_actions._check_profile_id(connection.get('profile_id'))
    ctx = remote_actions._resolve_target(workspace.store, connection, profile_id)
    link = workspace.store.remote_access_effective(profile_id)
    if not link or not link.get('ssh_connection_id'):
        _refuse('Link an SSH host in Remote management.', 'no_link')
    ssh = ssh_connections.get(workspace.store, link['ssh_connection_id'])
    trust = cluster_recovery._host_keys(ssh)
    return {'connection': copy.deepcopy(connection), 'profile_id': profile_id, 'ctx': ctx,
            'link': link, 'link_core': remote_service._link_core(link), 'ssh': ssh, 'trust': trust,
            'identity': dbops.connection_identity(ctx['route'], ctx['safety']),
            'host_key': (ssh['host'].lower(), ssh.get('port') or 22)}


def _current(workspace, target):
    from . import cluster_recovery
    remote_actions._recheck_consent(workspace.store, target['connection'], target['profile_id'], target['ctx'])
    if remote_service._link_core(workspace.store.remote_access_effective(target['profile_id'])) != target['link_core']:
        _refuse('The Remote management link changed. Review again; nothing was run.', 'link_changed')
    ssh = ssh_connections.get(workspace.store, target['ssh']['id'])
    if ssh != target['ssh']:
        _refuse('The SSH connection changed. Review again; nothing was run.', 'ssh_changed')
    if cluster_recovery._host_keys(ssh) != target['trust']:
        _refuse('The SSH host key changed. Review again; nothing was run.', 'host_key_changed')


def _runner(workspace, target, secret, cancel=None):
    def run_read(argv):
        return galera_host.run(argv, target['ssh'], secret, remote_service.TIMEOUT,
                               cancel=cancel, cap=65536, read_only=True,
                               host_key_alias=remote_service._host_key_alias(target['ssh']),
                               before_login=lambda: _current(workspace, target))
    return run_read


def _secrets_tuple(values):
    if values is None:
        return ()
    if isinstance(values, str):
        return (values,) if values else ()
    seen = []
    for item in values:
        if isinstance(item, str) and item and item not in seen:
            seen.append(item)
    return tuple(seen)


_PARSER_TRUNCATED_CAPS = {
    'error': 400,
    'notes': 400,
    'frames': 256,
    'file': 256,
    'label': 128,
    'peer': 128,
    'comm': 64,
    'reason': 64,
    'syscall': 64,
    'direction': 32,
    'op': 16,
    'port': 16,
}


def _redact_text(text, secrets=(), truncated=False):
    if not isinstance(text, str):
        return text
    return remote_actions._redact_text(text, *_secrets_tuple(secrets), truncated=truncated)


def _utf8_exceeds(text, limit):
    """Return True when *text*'s UTF-8 encoding exceeds *limit* bytes, without copying all of it."""
    if not text:
        return limit < 0
    if len(text) > limit:
        return True
    if len(text) * 4 <= limit or text.isascii():
        return False
    total = 0
    for start in range(0, len(text), 65536):
        total += len(text[start:start + 65536].encode('utf-8'))
        if total > limit:
            return True
    return False


def _redact_value(value, secrets=(), depth=0, strict=False, truncated_caps=None, parent_key=None):
    """Keep typed facts intact while redacting every free-text field."""
    if depth > 64:
        raise ValueError('Recording nesting exceeds the result limit.')
    if isinstance(value, str):
        cap = truncated_caps.get(parent_key) if truncated_caps and parent_key else None
        return _redact_text(value, secrets, truncated=(cap is not None and len(value) >= cap))
    if isinstance(value, dict):
        return {key: _redact_value(item, secrets, depth + 1, strict=strict,
                                   truncated_caps=truncated_caps, parent_key=key)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_value(item, secrets, depth + 1, strict=strict,
                              truncated_caps=truncated_caps, parent_key=parent_key)
                for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item, secrets, depth + 1, strict=strict,
                                   truncated_caps=truncated_caps, parent_key=parent_key)
                     for item in value)
    if value is None or type(value) in (int, bool) or (type(value) is float and math.isfinite(value)):
        return value
    if strict:
        raise ValueError('The recording parser returned an invalid result.')
    return value


def _reraise_redacted(exc, secrets):
    if isinstance(exc, remote_actions.RemoteActionRefusal):
        raise remote_actions.RemoteActionRefusal(
            _redact_text(str(exc), secrets), code=exc.code,
            fix=_redact_text(exc.fix, secrets) if exc.fix is not None else None,
            sudoers_line=_redact_text(exc.sudoers_line, secrets) if exc.sudoers_line is not None else None
        ) from None
    raise ValueError(_redact_text(str(exc), secrets)) from None


@contextlib.contextmanager
def _sql(workspace, target, secrets_out=None, extra_secrets=()):
    all_secrets = list(_secrets_tuple(extra_secrets))
    session_pw = target['connection'].get('password')
    if isinstance(session_pw, str) and session_pw and session_pw not in all_secrets:
        all_secrets.append(session_pw)
    try:
        cm, password = remote_actions._open_sql(
            workspace, target['ctx']['route'], guard=lambda: _current(workspace, target),
            session_password=session_pw)
        if isinstance(password, str) and password:
            if secrets_out is not None and password not in secrets_out:
                secrets_out.append(password)
            if password not in all_secrets:
                all_secrets.append(password)
        with cm as conn:
            yield conn
    except (remote_actions.RemoteActionRefusal, ValueError, ConnectorError) as exc:
        # A refusal raised inside the SQL context keeps its code (the UI
        # acts on no_session and no_link); only its text is redacted.
        _reraise_redacted(exc, all_secrets)


def _sql_pid(conn):
    """Read the server's main OS thread ID from SQL only (no SFTP @@pid_file read)."""
    try:
        rows = conn.query_rows(remote_service.SQL_MAIN_PID)
        if len(rows) == 1 and len(rows[0]) == 1:
            return remote_service._positive_pid(rows[0][0])
    except ConnectorError:
        pass
    return None


def _thread_snapshot(conn, pid):
    """One bounded, window-local P_S snapshot on the already proved SQL route.

    Never retain this map in the proof cache: OS IDs can be reused. Matching
    the main thread is required even when a pid-file proof was sufficient
    to authorize the host read (containers may expose another PID namespace).
    """
    prefix = 'Thread kinds come from OS thread names only: '
    # Column names and main-thread NAME: ../mysql-server/storage/perfschema/
    # table_threads.cc:54-70; ../mariadb-server/storage/perfschema/table_threads.cc:50-65.
    # Both return SQL NULL for background PROCESSLIST_ID: MariaDB:225-230,
    # MySQL:369-374. Connector.query_rows represents SQL NULL as the string "NULL".
    try:
        rows = conn.query_rows(
            'SELECT THREAD_OS_ID, NAME, TYPE, PROCESSLIST_ID FROM performance_schema.threads '
            'WHERE THREAD_OS_ID IS NOT NULL LIMIT 4096')[:4096]
        if not rows:
            # Read-only global switch: ../mysql-server/sql/sys_vars.cc:570-574;
            # ../mariadb-server/sql/sys_vars.cc:89-92. An empty table alone does
            # not prove that instrumentation is disabled.
            enabled = conn.query_rows('SELECT @@performance_schema')
            if enabled and enabled[0] and str(enabled[0][0]).upper() in ('0', 'OFF'):
                return {'threads': {}, 'note': prefix + 'Performance Schema is off.'}
        indexed, main = {}, []
        for row in rows:
            if len(row) != 4:
                continue
            tid = remote_service._positive_pid(row[0])
            if row[1] == 'thread/sql/main':
                main.append(tid)
            if tid is not None:
                indexed[str(tid)] = {'NAME': row[1], 'TYPE': row[2],
                                     'PROCESSLIST_ID': None if str(row[3]).upper() in ('NULL', '0')
                                     else row[3]}
        if not main:
            return {'threads': {}, 'note': prefix + 'Performance Schema main thread is unavailable; '
                    'the PID namespace cannot be verified.'}
        if main != [pid]:
            return {'threads': {}, 'note': prefix + 'PID namespace differs from the proved mysqld PID.'}
        note = ('Performance Schema thread kinds are limited to 4096 rows; '
                'unmatched threads use OS thread names.') if len(rows) == 4096 else None
        return {'threads': indexed, 'note': note}
    except (ValueError, ConnectorError):
        # Do not expose server errors or make optional labels affect proof or
        # recording authorization. Cancellation still propagates to the caller.
        return {'threads': {}, 'note': prefix + 'Performance Schema read failed.'}


def _pid(conn, remote, sql=None):
    pid = _sql_pid(conn)
    if pid:
        return pid, 'performance_schema'
    if sql is None:
        rows = conn.query_rows(remote_service.SQL_IDENTITY)
        sql = {'pid_file': rows[0][0]} if rows and len(rows[0]) == 4 else {}
    notes = []
    raw = remote_service._file(remote, sql.get('pid_file'), 128, notes)
    return remote_service.parse_pid(raw), 'pid_file'


def _start_time(remote, pid):
    # https://man7.org/linux/man-pages/man5/proc_pid_stat.5.html
    # proc_pid_stat(5), field 22 is starttime in ticks since boot. The comm
    # (field 2) may contain spaces and ')', so split after its final ')'.
    raw = remote.read_pseudo('/proc/%d/stat' % pid, limit=65536)
    try:
        text = raw.decode('utf-8', 'strict') if isinstance(raw, bytes) else raw
        lead, tail = text.rsplit(')', 1)
        if int(lead.split(' ', 1)[0]) != pid or '(' not in lead:
            raise ValueError()
        fields = tail.split()  # field 3 starts at index 0
        if len(fields) < 20 or re.fullmatch(r'[0-9]{1,20}', fields[19]) is None:
            raise ValueError()
        return int(fields[19])
    except (AttributeError, UnicodeError, ValueError, IndexError):
        _refuse('The process start time could not be read. Nothing was run.', 'pid_unreadable')


def _prove(workspace, target, remote, conn, run_read, hide=()):
    rows = conn.query_rows(remote_service.SQL_IDENTITY)
    if not rows or len(rows[0]) != 4:
        _refuse('SQL server identity is unavailable.', 'unproved')
    sql = dict(zip(('pid_file', 'hostname', 'now', 'version'), rows[0]))
    sql['answered'] = True
    rows = conn.query_rows(remote_service.SQL_UPTIME)
    sql['uptime'] = rows[0][1] if rows and len(rows[0]) >= 2 and rows[0][0].lower() == 'uptime' else None
    pid, source = _pid(conn, remote, sql)
    units = (target['link']['unit'],) if target['link'].get('unit') else galera_host.SERVICE_CANDIDATES
    result = remote_service.read_systemd_show(run_read, units)
    if result.get('outcome') != 'ok' or result.get('truncated'):
        _refuse('The service identity could not be read.', 'unproved')
    service = remote_service.choose_unit(target['link'].get('unit'),
                                         remote_service.parse_show(galera_host.parse_text(result), units, hide=hide), pid)
    hostname = remote.read_small('/etc/hostname', limit=4096).decode('utf-8', 'replace').strip()
    proof = remote_service.prove(sql, service, pid, hostname, pid_source=source,
                                 ssh_user=target['ssh'].get('user'))
    if proof['status'] != 'proved':
        _refuse('Remote management must prove this SQL server runs on this host. ' + _redact_text(proof['detail'], hide),
                'unproved')
    proved = {'status': 'proved', 'pid': pid, 'unit': service['unit'],
              'start_time': _start_time(remote, pid), 'pid_source': source}
    if source == 'pid_file':
        # Without Performance Schema a refresh cannot ask SQL for the PID, so
        # it re-checks what SQL reported at this proof: the full @@hostname,
        # @@version and @@pid_file value (one digest; the file is never read
        # again) and SQL now minus Uptime (the server's start), see
        # _cached_readiness.
        proved['sql_boot'] = _sql_boot(sql)
        proved['sql_identity'] = _sql_identity(sql)
    return proved


def _sql_identity(sql):
    """Digest of the full SQL @@hostname (case-folded), the exact @@version and
    the @@pid_file value SQL reports (never the file), or None."""
    host, version, pid_file = sql.get('hostname'), sql.get('version'), sql.get('pid_file')
    if any(not isinstance(v, str) or not v.strip() for v in (host, version, pid_file)):
        return None
    return hashlib.sha256(json.dumps([host.strip().casefold(), version.strip(), pid_file.strip()])
                          .encode('utf-8')).hexdigest()


def _sql_boot(sql):
    now, uptime = remote_service._finite(sql.get('now')), remote_service._finite(sql.get('uptime'))
    return None if now is None or uptime is None else now - uptime


def _sql_still_proved(conn, proof):
    """True when SQL still reports the full hostname, the exact version, the
    same @@pid_file value and the start time a pid-file proof saw. Both
    engines compute Uptime as the statement start minus the fixed server start
    (mysql-server sql/mysqld.cc show_starttime, mariadb-server sql/mysqld.cc
    show_starttime), so now minus Uptime moves only by the second between the
    two statements: 2 s, as plan and run allow (_same_proof). Never reads
    files."""
    if proof.get('sql_boot') is None or proof.get('sql_identity') is None:
        return False
    try:
        rows = conn.query_rows(remote_service.SQL_IDENTITY)
        uptime_rows = conn.query_rows(remote_service.SQL_UPTIME)
    except ConnectorError:
        return False
    if not rows or len(rows[0]) != 4:
        return False
    sql = dict(zip(('pid_file', 'hostname', 'now', 'version'), rows[0]))
    sql['uptime'] = (uptime_rows[0][1] if uptime_rows and len(uptime_rows[0]) >= 2
                     and str(uptime_rows[0][0]).lower() == 'uptime' else None)
    boot = _sql_boot(sql)
    return (boot is not None and abs(boot - proof['sql_boot']) <= 2
            and _sql_identity(sql) == proof['sql_identity'])


def _refresh_pid(conn, proof):
    """The PID an automatic read (Refresh all, Health, the report) checks
    against the proof: SQL's main PID from Performance Schema, or, for a proof
    the click made from @@pid_file while Performance Schema answers nothing,
    the proved PID while SQL still reports the proved identity
    (_sql_still_proved). Never reads the pid file."""
    pid = _sql_pid(conn)
    if (pid is None and isinstance(proof, dict) and proof.get('pid_source') == 'pid_file'
            and _sql_still_proved(conn, proof)):
        pid = proof.get('pid')
    return pid


def _paths(conn):
    # SHOW filters safely omit variables absent on an engine/version.
    # mysql-server/sql/sys_vars.cc and mariadb-server/sql/sys_vars.cc define
    # datadir, tmpdir, log_bin_basename; InnoDB defines log_group_home_dir.
    rows = conn.query_rows("SHOW GLOBAL VARIABLES WHERE Variable_name IN "
                          "('datadir', 'innodb_log_group_home_dir', 'log_bin_basename', 'tmpdir', 'port')")
    values = {str(row[0]).lower(): row[1] for row in rows if len(row) == 2}
    # Both Sys_port definitions allow 0..65535: mysql-server/sql/sys_vars.cc:3479
    # and mariadb-server/sql/sys_vars.cc:3156. Preserve zero (no TCP listener),
    # rather than substituting the client default for the server's actual port.
    port = values.get('port')
    port = int(port) if type(port) is int or (isinstance(port, str) and re.fullmatch(r'[0-9]{1,5}', port)) else None
    if port is not None and not 0 <= port <= 65535:
        port = None
    # Keep the file prefix intact; host_metrics._role_paths owns dirname.
    # rpl_make_log_name: mysql-server/sql/mysqld.cc:4840-4868 and
    # mariadb-server/sql/mysqld.cc:3906-3928. fn_format keeps a supplied
    # relative directory without MY_RELATIVE_PATH (mysys/mf_format.cc:85-96
    # and mysys/mf_format.c:38-52 respectively); _role_paths resolves it.
    result = {'datadir': values.get('datadir'), 'redo': values.get('innodb_log_group_home_dir'),
              'binlog': values.get('log_bin_basename'), 'tmpdir': values.get('tmpdir'), 'port': port}
    return result


def _busy_until(host, fingerprint=None):
    with _LOCK:
        now = time.monotonic()
        for key in list(_BUSY):
            entry = _BUSY[key]
            if not entry['active'] and now >= entry['until']:
                del _BUSY[key]
        matches = []
        entry = _BUSY.get(host)
        if entry is not None:
            matches.append(entry['wall_until'])
        query_claims = set(remote_actions._host_key_claims(fingerprint))
        if query_claims:
            for entry in _BUSY.values():
                entry_claims = entry.get('host_key_claims')
                if entry_claims is None:
                    entry_claims = remote_actions._host_key_claims(entry.get('fingerprint'))
                if query_claims.intersection(entry_claims):
                    matches.append(entry['wall_until'])
        return max(matches) if matches else None


def _readiness_dict(target, proof, ebpf, checked_at):
    from . import ebpf_catalog
    ebpf = copy.deepcopy(ebpf)
    root = target['ssh'].get('user') == 'root'
    ebpf['root_login'] = root
    version = (ebpf.get('bpftrace') or {}).get('version')
    path = (ebpf.get('bpftrace') or {}).get('path')
    ready = bool(path and version and (root or (ebpf.get('sudo') or {}).get('status') == 'allowed'))
    busy = _busy_until(target['host_key'], target['trust']['fingerprint'])
    return {'state': 'busy' if busy else 'ready' if ready else 'unavailable',
            'reason': 'A recording is still active on this SSH host.' if busy else None if ready else
                      'bpftrace and passwordless sudo must be ready before recording.',
            'proof': copy.deepcopy(proof),
            'ssh': {'connection_id': target['ssh']['id'],
                    'user': target['ssh'].get('user'), 'root': root},
            'ebpf': ebpf, 'busy_until': _iso(busy) if busy else None,
            'catalog': ebpf_catalog.entries(version, ebpf),
            'checked_at': checked_at}


_READINESS_STATES = frozenset(('ready', 'unavailable', 'busy'))
_EBPF_ARCHES = frozenset(('x86_64', 'aarch64'))
_LOCKDOWN_MODES = frozenset(('none', 'integrity', 'confidentiality'))
_SUDO_STATUSES = frozenset(('allowed', 'not_allowed', 'password_required', 'unknown'))
_SUDO_ENV_KEEP = frozenset(('present', 'missing', 'unknown', 'not_needed'))
_CATALOG_KINDS = frozenset(('stacks', 'histogram', 'events', 'table'))
_CATALOG_OVERHEADS = frozenset(('low', 'medium', 'high'))
_PROOF_STATUSES = frozenset(('proved',))
_PROOF_PID_SOURCES = frozenset(('performance_schema', 'pid_file'))
_FAMILY_STATUSES = frozenset(('ok', 'watch', 'problem', 'info', 'unknown'))


def _holds_secret(text, secrets):
    """True when any spelling of a known secret occurs in *text*."""
    forms = remote_actions._secret_forms(_secrets_tuple(secrets))
    return any(form in text for form in forms)


def _restore_bpftrace_facts(redacted, original, secrets=None):
    """Restore only validated capability facts after redacting display text.

    The bpftrace version is text the host reports: for a shown response
    (*secrets* given) it is restored only when no known secret spells part of
    it, so a password equal to a version string never comes back. The fixed
    codes below are this module's own words and are always restored.
    """
    from . import host_metrics
    if not isinstance(redacted, dict) or not isinstance(original, dict):
        return
    raw = original.get('bpftrace') or {}
    view = redacted.get('bpftrace') or {}
    if isinstance(raw, dict) and isinstance(view, dict):
        version = raw.get('version')
        path = raw.get('path')
        if (isinstance(version, str) and re.fullmatch(r'[0-9]+\.[0-9]+(?:\.[0-9]+)?', version)
                and (secrets is None or not _holds_secret(version, secrets))):
            view['version'] = version
        if isinstance(path, str) and path in getattr(host_metrics, 'BPFTRACE_PATHS', ()):
            view['path'] = path
    arch = original.get('arch')
    if isinstance(arch, str) and arch in _EBPF_ARCHES:
        redacted['arch'] = arch
    lockdown = original.get('lockdown')
    if isinstance(lockdown, str) and lockdown in _LOCKDOWN_MODES:
        redacted['lockdown'] = lockdown
    raw_sudo = original.get('sudo')
    view_sudo = redacted.get('sudo')
    if isinstance(raw_sudo, dict) and isinstance(view_sudo, dict):
        status = raw_sudo.get('status')
        if isinstance(status, str) and status in _SUDO_STATUSES:
            view_sudo['status'] = status
        env_keep = raw_sudo.get('env_keep')
        if isinstance(env_keep, str) and env_keep in _SUDO_ENV_KEEP:
            view_sudo['env_keep'] = env_keep


def _restore_readiness_facts(redacted, original, secrets=()):
    """Restore validated readiness states, eBPF facts, and catalog codes after
    redacting a shown response (*secrets*: the ones it was redacted with)."""
    if not isinstance(redacted, dict) or not isinstance(original, dict):
        return
    state = original.get('state')
    if isinstance(state, str) and state in _READINESS_STATES:
        redacted['state'] = state
    if isinstance(redacted.get('ebpf'), dict) and isinstance(original.get('ebpf'), dict):
        _restore_bpftrace_facts(redacted['ebpf'], original['ebpf'], secrets)
    raw_proof = original.get('proof')
    view_proof = redacted.get('proof')
    if isinstance(raw_proof, dict) and isinstance(view_proof, dict):
        if raw_proof.get('status') in _PROOF_STATUSES:
            view_proof['status'] = raw_proof['status']
        if raw_proof.get('pid_source') in _PROOF_PID_SOURCES:
            view_proof['pid_source'] = raw_proof['pid_source']
        digest = raw_proof.get('sql_identity')
        if isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest):
            view_proof['sql_identity'] = digest
    raw_catalog = original.get('catalog')
    view_catalog = redacted.get('catalog')
    if (isinstance(raw_catalog, list) and isinstance(view_catalog, list)
            and len(raw_catalog) == len(view_catalog)):
        from . import ebpf_catalog
        known_ids = frozenset(
            e.id for e in getattr(ebpf_catalog, 'CATALOG', ())
            if isinstance(getattr(e, 'id', None), str)
        )
        for red_item, raw_item in zip(view_catalog, raw_catalog):
            if not isinstance(red_item, dict) or not isinstance(raw_item, dict):
                continue
            if raw_item.get('id') in known_ids:
                red_item['id'] = raw_item['id']
            if raw_item.get('kind') in _CATALOG_KINDS:
                red_item['kind'] = raw_item['kind']
            if raw_item.get('overhead') in _CATALOG_OVERHEADS:
                red_item['overhead'] = raw_item['overhead']


def _restore_host_family_facts(redacted, original):
    """Restore fixed host-family enum codes after redacting display text."""
    if not isinstance(redacted, dict) or not isinstance(original, dict):
        return
    if original.get('family') == 'host':
        redacted['family'] = 'host'
    if original.get('status') in _FAMILY_STATUSES:
        redacted['status'] = original['status']
    raw_diags = original.get('diagnostics')
    view_diags = redacted.get('diagnostics')
    if isinstance(raw_diags, list) and isinstance(view_diags, list) and len(raw_diags) == len(view_diags):
        for red_diag, raw_diag in zip(view_diags, raw_diags):
            if isinstance(red_diag, dict) and isinstance(raw_diag, dict):
                if raw_diag.get('status') in _FAMILY_STATUSES:
                    red_diag['status'] = raw_diag['status']
    raw_metrics = original.get('metrics')
    view_metrics = redacted.get('metrics')
    if isinstance(raw_metrics, list) and isinstance(view_metrics, list) and len(raw_metrics) == len(view_metrics):
        for red_metric, raw_metric in zip(view_metrics, raw_metrics):
            if isinstance(red_metric, dict) and isinstance(raw_metric, dict):
                if raw_metric.get('status') in _FAMILY_STATUSES:
                    red_metric['status'] = raw_metric['status']
                if raw_metric.get('group') == 'host':
                    red_metric['group'] = 'host'


def _redacted_proof(raw, secrets):
    """Redact a proof's text, then restore its fixed codes (status,
    pid_source) and SQL identity digest (64 hex characters): this module's
    own words, never host text, so a short secret cannot change what the
    refresh, Health and report checks compare."""
    proof = _redact_value(raw, secrets)
    if not isinstance(raw, dict):
        return proof
    digest = raw.get('sql_identity')
    if isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest):
        proof['sql_identity'] = digest
    if raw.get('status') in _PROOF_STATUSES:
        proof['status'] = raw['status']
    if raw.get('pid_source') in _PROOF_PID_SOURCES:
        proof['pid_source'] = raw['pid_source']
    return proof


def _same_proof(planned, current):
    """Plan and run must prove the same process; the SQL server start (now
    minus Uptime, whole seconds read by two statements) may move by 2 s."""
    if not isinstance(planned, dict) or not isinstance(current, dict):
        return False
    if ({k: v for k, v in planned.items() if k != 'sql_boot'}
            != {k: v for k, v in current.items() if k != 'sql_boot'}):
        return False
    a, b = planned.get('sql_boot'), current.get('sql_boot')
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= 2


def _readiness(workspace, target, remote, conn, secret, extra_secrets=(), shown=True, capabilities_optional=False):
    """Prove the process and read eBPF readiness. The shown answer (default)
    is redacted for display; plan passes shown=False to use the validated
    facts (bpftrace version) that display text may hide, never to show them."""
    from . import host_metrics
    all_secrets = _secrets_tuple(extra_secrets) + _secrets_tuple(secret)
    proof = _redacted_proof(_prove(workspace, target, remote, conn, _runner(workspace, target, secret),
                                   hide=all_secrets),
                            all_secrets)
    _current(workspace, target)
    try:
        raw_ebpf = host_metrics.readiness(remote, _runner(workspace, target, secret), user=target['ssh'].get('user'))
    except (ValueError, ConnectorError) as exc:
        if not capabilities_optional:
            raise
        # The proof above is mandatory. Optional eBPF capabilities never gate
        # an OS-only collection, including a failed capability command.
        raw_ebpf = {'bpftrace': {'path': None, 'version': None},
                    'notes': [_redact_text('eBPF readiness could not be read: ' + str(exc), all_secrets)]}
    ebpf = _redact_value(raw_ebpf, all_secrets)
    _restore_bpftrace_facts(ebpf, raw_ebpf)
    root = target['ssh'].get('user') == 'root'
    ebpf['root_login'] = root
    checked_at = _iso()
    with _LOCK:
        _registry(workspace)['proofs'][target['profile_id']] = {
            'proof': copy.deepcopy(proof), 'link_core': copy.deepcopy(target['link_core']),
            'trust': copy.deepcopy(target['trust']), 'identity': target['identity'],
            'ebpf': copy.deepcopy(ebpf), 'checked_at': checked_at}
    raw_ready = _readiness_dict(target, proof, ebpf, checked_at)
    if not shown:
        return raw_ready
    ready = _redact_value(raw_ready, all_secrets)
    _restore_readiness_facts(ready, raw_ready, all_secrets)
    return ready


def _readiness_proof(workspace, target):
    """Check the in-memory proof before a passive read opens SQL or a tunnel."""
    with _LOCK:
        cached = copy.deepcopy(_registry(workspace)['proofs'].get(target['profile_id']))
    if (not isinstance(cached, dict)
            or cached.get('link_core') != target['link_core']
            or cached.get('trust') != target['trust']
            or cached.get('identity') != target['identity']
            or not isinstance(cached.get('proof'), dict)
            or cached['proof'].get('status') != 'proved'
            or cached['proof'].get('pid') is None
            or cached['proof'].get('start_time') is None
            or not isinstance(cached.get('ebpf'), dict)
            or not isinstance(cached.get('checked_at'), str)
            or not cached['checked_at']):
        _refuse('Start a collection in Workload > OS and eBPF to check this host again.', 'needs_check')
    return cached


def _cached_readiness(workspace, target, remote, conn, extra_secrets=()):
    """Reuse the proof and eBPF readiness from the last explicit check without
    calling galera_host.run. Rechecks PID from SQL and start time over SFTP."""
    cached = _readiness_proof(workspace, target)
    _current(workspace, target)
    # With Performance Schema off the click proved the PID from the server's
    # pid file; a refresh never reads that server-chosen path again (see
    # _refresh_pid), and the /proc start time below still pins the process.
    pid = _refresh_pid(conn, cached['proof'])
    _current(workspace, target)
    if pid is None or pid != cached['proof']['pid']:
        _refuse('Start a collection in Workload > OS and eBPF to check this host again.', 'needs_check')
    try:
        start_time = _start_time(remote, pid)
    except remote_actions.RemoteActionRefusal as exc:
        if exc.code == 'pid_unreadable':
            _current(workspace, target)
            _refuse('Start a collection in Workload > OS and eBPF to check this host again.', 'needs_check')
        raise
    if start_time != cached['proof']['start_time']:
        _current(workspace, target)
        _refuse('Start a collection in Workload > OS and eBPF to check this host again.', 'needs_check')
    raw_ready = _readiness_dict(target, cached['proof'], cached['ebpf'], cached['checked_at'])
    ready = _redact_value(raw_ready, extra_secrets)
    _restore_readiness_facts(ready, raw_ready, extra_secrets)
    _current(workspace, target)
    return ready


def readiness(payload, workspace):
    _check(payload, 'readiness')
    open_new = payload.get('open', False)
    known = []
    if isinstance(payload.get('connection'), dict):
        session_pw = payload['connection'].get('password')
        if isinstance(session_pw, str) and session_pw:
            known.append(session_pw)
    try:
        target = _target(workspace, payload['connection'])
        if not open_new:
            try:
                _readiness_proof(workspace, target)
            except remote_actions.RemoteActionRefusal:
                _refuse('Check this host to open SSH and verify recording readiness.', 'no_session')
        # Capture the SSH secret before an explicit sign-in so failures are
        # redacted too. Automatic checks keep their look-only session lease.
        secret = remote_service._secret(target['ssh']) if open_new else None
        if secret:
            known.append(secret)
        session = (_plan_session(workspace, target) if open_new else
                   _look_session(workspace, target))
        with session as remote:
            if remote is None:
                return {'state': 'no_session', 'reason': 'The SSH session for this host is not open. myflames opens SSH only when you ask.',
                        'proof': None, 'ssh': None, 'ebpf': None, 'busy_until': None, 'catalog': []}
            refusal = None
            try:
                with _sql(workspace, target, secrets_out=known, extra_secrets=known) as conn:
                    if open_new:
                        ready = _readiness(workspace, target, remote, conn, secret, known)
                    else:
                        ready = _cached_readiness(workspace, target, remote, conn, known)
            except remote_actions.RemoteActionRefusal as exc:
                if open_new:
                    raise
                # A stale proof is not a broken transport. Release the lease
                # normally so another reader keeps its live session.
                refusal = exc
        if refusal is not None:
            if refusal.code == 'needs_check':
                _refuse('Check this host to open SSH and verify recording readiness.', 'no_session')
            raise refusal
        shown = _redact_value(ready, known)
        _restore_readiness_facts(shown, ready, known)
        return shown
    except remote_actions.RemoteActionRefusal as exc:
        return {'state': exc.code, 'reason': _redact_text(str(exc), known), 'proof': None, 'ssh': None,
                'ebpf': None, 'busy_until': None, 'catalog': []}
    except (ValueError, ConnectorError) as exc:
        _reraise_redacted(exc, known)


def host(payload, workspace):
    """Read the host over one window (Tier A: no bpftrace, no sudo).

    ``open`` is true only for a user's own click, which may sign in;
    Refresh all sends false and uses only the cached SFTP session and cached
    proof/readiness from the last explicit read, never calling galera_host.run.
    """
    from . import health, host_metrics, host_rules
    from .health import _check_interval
    _check(payload, 'host')
    interval = _check_interval(payload['interval'])
    known = []
    if isinstance(payload.get('connection'), dict):
        session_pw = payload['connection'].get('password')
        if isinstance(session_pw, str) and session_pw:
            known.append(session_pw)
    # Each host sample takes its own SSH lease and the wait holds none, so
    # File transfer on the same SSH connection is never blocked for the
    # window. The SQL context spans the window, as Health's does.
    try:
        target = _target(workspace, payload['connection'])
        secret = remote_service._secret(target['ssh'])
        if secret:
            known.append(secret)
        _current(workspace, target)
        with _sql(workspace, target, secrets_out=known, extra_secrets=known) as conn:
            session = (_plan_session(workspace, target) if payload['open'] else
                       _look_session(workspace, target))
            with session as remote:
                if remote is None:
                    if payload['open']:
                        _refuse('Link an SSH connection in Remote management.', 'no_link')
                    _refuse('Start a collection in Workload > OS and eBPF to open its SSH session.', 'no_session')
                if payload['open']:
                    # Host metrics need no bpftrace or sudo: only the proved PID
                    # matters (_prove refuses an unproved link), so eBPF readiness
                    # never blocks this read.
                    ready = _readiness(workspace, target, remote, conn, secret, known)
                else:
                    ready = _cached_readiness(workspace, target, remote, conn, known)
                pid, start_time, paths = ready['proof']['pid'], ready['proof']['start_time'], _paths(conn)
                variables = _sql_variables(conn)
                sql_first = health.take_sample(conn)
                _current(workspace, target)
                first = host_metrics.take_sample(remote, pid, paths=paths)
            remaining = interval - (time.time() - first['t'])
            if remaining > 0:
                read_cancel.wait(remaining)
            read_cancel.check()
            with _look_session(workspace, target) as remote:
                if remote is None:
                    _refuse('The SSH session closed during the reading. Start a collection in Workload > OS and eBPF '
                            'to read the host again.', 'no_session')
                _current(workspace, target)
                if _start_time(remote, pid) != start_time:
                    _refuse('The database process restarted during the reading. Start a collection in Workload > OS and eBPF '
                            'to read the host again.', 'pid_changed')
                # Bracket the SQL map with proc snapshots. Matching thread
                # start times then exclude IDs reused around this read.
                thread_snapshot = _thread_snapshot(conn, pid)
                _current(workspace, target)
                second = host_metrics.take_sample(remote, pid, paths=paths)
            sql_second = health.take_sample(conn)
        report = host_metrics.compare(first, second, threads=thread_snapshot['threads'],
                                      thread_note=thread_snapshot['note'])
        report['ebpf'] = ready['ebpf']
        sql = {'variables': variables, 'status': sql_second['status'],
               'status_rates': _status_rates(sql_first, sql_second)}
        family = host_rules.host_family(report, sql)
        shown = _redact_value({'host': report, 'family': family, 'readiness': ready}, known)
        if isinstance(shown.get('host'), dict) and isinstance(shown['host'].get('ebpf'), dict):
            _restore_bpftrace_facts(shown['host']['ebpf'], report['ebpf'], known)
        _restore_host_family_facts(shown.get('family'), family)
        _restore_readiness_facts(shown.get('readiness'), ready, known)
        return shown
    except (remote_actions.RemoteActionRefusal, ValueError, ConnectorError) as exc:
        _reraise_redacted(exc, known)


def _sql_variables(conn, variables=None):
    """Health's variables plus the ones the host checks read
    (host_rules.SQL_VARIABLES), in one more statement on the same connection."""
    from . import health, host_rules
    variables = dict(health.read_variables(conn) if variables is None else variables)
    wanted = [name for name in host_rules.SQL_VARIABLES if name not in variables]
    if wanted:
        variables.update(health._pairs(health._rows(
            conn, "SHOW GLOBAL VARIABLES WHERE Variable_name IN (%s)" % ", ".join("'%s'" % v for v in wanted))))
    return variables


def _status_rates(first, second):
    """Per-second SQL status rates between two Health samples; a counter
    that went backwards (a restart or a reset) is left out."""
    from . import health
    span = second['t'] - first['t']
    rates = {}
    for name, value in second['status'].items():
        try:
            before, after = float(first['status'][name]), float(value)
            rate = (after - before) / span
            if span > 0 and after >= before and health._number(rate) is not None:
                rates[name] = rate
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            pass
    return rates


def _options(entry, options):
    if not isinstance(options, dict) or set(options) - set(entry['options']):
        _refuse('Unknown recording options.', 'invalid_options')
    result = {}
    for name, spec in entry['options'].items():
        if spec.get('type') == 'bool':
            value = options.get(name, False)
            if type(value) is not bool or (spec.get('required') and value is not True):
                _refuse('Explicitly acknowledge this recording overhead.', 'invalid_options')
        else:
            value = options.get(name, spec.get('default'))
            if type(value) is not int or not spec['min'] <= value <= spec['max']:
                _refuse('Recording option %s is outside its allowed range.' % name, 'invalid_options')
        result[name] = value
    return result


@contextlib.contextmanager
def _plan_session(workspace, target):
    from . import host_metrics, sftp_api
    # Host, Record and explicit readiness clicks share the checked opener.
    # Keep the snapshot and recheck it at the final pre-authentication boundary.
    _current(workspace, target)
    try:
        with host_metrics.session_for(
                workspace.store, target['profile_id'], open_new=True, expected_ssh=target['ssh'],
                before_login=lambda: _current(workspace, target),
                host_key_alias=remote_service._host_key_alias(target['ssh'])) as remote:
            if remote is None:
                _refuse('Link an SSH connection in Remote management.', 'no_link')
            yield remote
    except sftp_api.SessionChanged as exc:
        _refuse(str(exc), 'ssh_changed')


@contextlib.contextmanager
def _look_session(workspace, target):
    """Lease only an already-open session still bound to this target."""
    from . import host_metrics, sftp_api
    refusals = []
    checked = []

    def check_current():
        if checked:
            return
        checked.append(True)
        try:
            _current(workspace, target)
        except remote_actions.RemoteActionRefusal as exc:
            # Let the SFTP lease exit normally before reporting topology drift,
            # so a still-open session is not torn down as a failed transport.
            refusals.append(exc)

    try:
        _current(workspace, target)
        with host_metrics.session_for(
                workspace.store, target['profile_id'], open_new=False,
                expected_ssh=target['ssh'], before_login=check_current,
                host_key_alias=remote_service._host_key_alias(target['ssh'])) as remote:
            if not checked:
                check_current()
            if not refusals:
                yield remote
        if refusals:
            raise refusals[0]
    except sftp_api.SessionChanged as exc:
        _refuse(str(exc), 'ssh_changed')


def _selection(payload):
    """Reject malformed selections before credentials, SQL or SSH are touched."""
    from . import ebpf_catalog, host_metrics
    sections, recordings = payload['os'], payload['recordings']
    if (not isinstance(sections, list) or any(not isinstance(v, str) or v not in host_metrics.SECTIONS
                                             for v in sections) or len(set(sections)) != len(sections)):
        _refuse('Choose each OS statistics section at most once.', 'invalid_request')
    if type(payload['limit_s']) is not int or not 10 <= payload['limit_s'] <= 3600:
        _refuse('The collection limit must be an integer from 10 to 3600 seconds.', 'invalid_request')
    if type(payload['interval_s']) is not int or payload['interval_s'] not in (2, 5, 10, 30):
        _refuse('The sample interval must be 2, 5, 10 or 30 seconds.', 'invalid_request')
    if not isinstance(recordings, list) or len(recordings) > 10 or not (sections or recordings):
        _refuse('Choose OS statistics or one to ten recordings.', 'invalid_request')
    entries = {entry['id']: entry for entry in ebpf_catalog.entries(None)}
    selected = []
    seen = set()
    for item in recordings:
        if not isinstance(item, dict) or set(item) != {'catalog_id', 'options'}:
            _refuse('Each recording needs catalog_id and options.', 'invalid_request')
        ident = item['catalog_id']
        if not isinstance(ident, str) or ident not in entries or ident in seen:
            _refuse('Choose each catalog recording at most once.', 'invalid_catalog')
        if not isinstance(item['options'], dict) or 'seconds' in item['options']:
            _refuse('Recording seconds come from the collection limit, not options.', 'invalid_options')
        entry = entries[ident]
        seconds = min(payload['limit_s'], entry['options']['seconds']['max'])
        options = _options(entry, dict(item['options'], seconds=seconds))
        selected.append({'catalog_id': ident, 'options': options, 'seconds': seconds})
        seen.add(ident)
    return [name for name in host_metrics.SECTIONS if name in sections], selected


def _memory_check(remote, count):
    from . import host_metrics
    if not count:
        return None
    needed = count * (64 << 20)
    try:
        raw = remote.read_pseudo('/proc/meminfo', limit=65536)
        text = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else raw
        info = host_metrics.parse_meminfo(text)
        available, total = info.get('MemAvailable'), info.get('MemTotal')
        if type(available) not in (int, float) or type(total) not in (int, float) or total <= 0:
            available = None
    except (ValueError, OSError, ConnectorError):
        available, total = None, None
    if available is None:
        if count > 3:
            _refuse('These recordings need %d MiB; available memory could not be read. '
                    'Untick some recordings to select at most three.' % (needed >> 20), 'memory')
    elif available - needed < max(256 << 20, total * .05):
        _refuse('These recordings need %d MiB; only %.1f MiB is available before reserving '
                '256 MiB or 5 percent of total memory. Untick some recordings.'
                % (needed >> 20, available / (1 << 20)), 'memory')
    return {'needed_bytes': needed, 'available_bytes': available}


def _recording_plan(entry, selection, ready, stop_number):
    from . import ebpf_catalog
    if entry is None or entry.get('enabled') is not True:
        sudo = (ready.get('ebpf') or {}).get('sudo') or {}
        # Only a stack recording under sudo needs the env_keep line.
        needs_line = (entry or {}).get('kind') == 'stacks' and not (ready.get('ssh') or {}).get('root')
        raise remote_actions.RemoteActionRefusal(
            (entry or {}).get('why_not') or 'This recording is unavailable.', code='unavailable',
            sudoers_line=sudo.get('defaults_line') if needs_line else None)
    version = ready['ebpf']['bpftrace']['version']
    path = ready['ebpf']['bpftrace']['path']
    env_names, note = galera_host.trace_env_names(version), None
    if env_names and not ready['ssh']['root']:
        sudo = ready['ebpf'].get('sudo') or {}
        if sudo.get('env_keep') != 'present':
            defaults = sudo.get('defaults_line') or galera_host.trace_defaults_line(path, version)
            if entry.get('kind') == 'stacks' or entry['id'] in ('cpu_profile', 'off_cpu'):
                raise remote_actions.RemoteActionRefusal(
                    'Stack recordings under sudo require sudoers env_keep. Add %s and check this host again.'
                    % defaults, code='unavailable', sudoers_line=defaults)
            note = ('sudoers does not confirm env_keep for %s, so maps are limited to 4096 keys '
                    'and symbols resolve slowly until you add %s.' % (' and '.join(env_names), defaults))
    early = ebpf_catalog.supports_early_stop(version, ready['ebpf'].get('btf'))
    program = ebpf_catalog.program(entry['id'], selection['options'], version, ready['proof']['pid'],
                                   stop_number=stop_number if early else None)
    if not isinstance(program, str) or _utf8_exceeds(program, galera_host.TRACE_STDIN_CAP):
        _refuse('The catalog program exceeds the stdin limit.', 'invalid_program')
    argv = galera_host.trace_argv(path, version=version, sudo=not ready['ssh']['root'])
    command = galera_host._command(argv, trace=True)
    budget = ebpf_catalog.kill_budget(entry['id'], selection['options'], version)
    if type(budget) not in (int, float) or not math.isfinite(budget) or not selection['seconds'] <= budget <= 660:
        _refuse('The catalog returned an invalid timeout.', 'invalid_program')
    details = dict(selection, program_sha256=hashlib.sha256(program.encode('utf-8')).hexdigest(),
                   argv=argv, early_stop=early, kill_budget_s=budget)
    view = {'catalog_id': entry['id'], 'title': entry.get('title', entry['id']), 'program': program,
            'command': command, 'seconds': selection['seconds'], 'kill_budget_s': budget,
            'overhead': entry['overhead'], 'early_stop': early, 'note': note}
    return details, view


def _connection_available(target):
    if target['identity'] in _CONNECTION_BUSY:
        _refuse('A collection is already active for this connection.', 'busy')


def _collection_secrets(workspace, target):
    """Include the saved password even when a session password overrides it."""
    known = list(_secrets_tuple(target['connection'].get('password')))
    try:
        saved = workspace.store.connection_with_saved_password(target['ctx']['route']).get('password')
        if isinstance(saved, str) and saved and saved not in known:
            known.append(saved)
    except (ValueError, OSError):
        pass  # The SQL opener still reports a missing credential if it needs it.
    return known


def plan(payload, workspace):
    from . import ebpf_catalog
    _check(payload, 'plan')
    sections, selections = _selection(payload)
    registry = _registry(workspace)
    known = list(_secrets_tuple((payload.get('connection') or {}).get('password'))) if isinstance(payload.get('connection'), dict) else []
    try:
        target = _target(workspace, payload['connection'])
        known.extend(value for value in _collection_secrets(workspace, target) if value not in known)
        with _LOCK:
            _connection_available(target)
        secret = remote_service._secret(target['ssh'])
        if secret:
            known.append(secret)
        with _plan_session(workspace, target) as remote, \
                _sql(workspace, target, secrets_out=known, extra_secrets=known) as conn:
            ready = _readiness(workspace, target, remote, conn, secret, known, shown=False,
                               capabilities_optional=not selections)
            if selections and ready['state'] != 'ready':
                _refuse(ready['reason'] or 'Recordings are unavailable on this host.', ready['state'])
            memory = _memory_check(remote, len(selections))
        stop_number = secrets.randbelow(ebpf_catalog.STOP_MAX - ebpf_catalog.STOP_MIN + 1) + ebpf_catalog.STOP_MIN if selections else None
        items, views = [], []
        for selection in selections:
            entry = next((entry for entry in ready['catalog'] if entry['id'] == selection['catalog_id']), None)
            item, view = _recording_plan(entry, selection, ready, stop_number)
            items.append(item)
            views.append(view)
        stop_argv = galera_host.STOP_ARGV(stop_number) if any(item['early_stop'] for item in items) else None
        stop_command = galera_host._command(stop_argv, trace_stop=True) if stop_argv else None
        version = (ready.get('ebpf', {}).get('bpftrace') or {}).get('version') if selections else None
        details = {'recordings': items, 'os': sections, 'limit_s': payload['limit_s'],
                   'interval_s': payload['interval_s'], 'stop_number': stop_number,
                   'stop_argv': stop_argv, 'stop_command': stop_command,
                   'pid': ready['proof']['pid'], 'pid_start_time': ready['proof']['start_time'],
                   'host_key_fingerprint': target['trust']['fingerprint'], 'link_revision': target['link']['revision'],
                   'sign_in': _sign_in(target), 'proof': ready['proof'], 'version': version, 'arch': ready.get('ebpf', {}).get('arch'),
                   'kill_budget_s': min(660, max((item['kill_budget_s'] for item in items), default=0) + SPAWN_WINDOW_S)}
        _current(workspace, target)
        # Programs and commands are shown exactly as the token authorizes them.
        # They hold only this module's own words and validated options, so a
        # password such as "mysql" that also occurs there is no leak.
        # galera_host.run still refuses a command holding the SSH secret.
    except (remote_actions.RemoteActionRefusal, ValueError, ConnectorError) as exc:
        _reraise_redacted(exc, known)
    with _LOCK:
        if registry['closed']:
            _refuse('The workspace is closing.', 'closed')
        _connection_available(target)
        tokens = registry['tokens']
        tokens._prune()
        for old in tuple(registry['plans']):
            if old not in tokens.entries:
                registry['plans'].pop(old)
        while len(registry['plans']) >= tokens.capacity:
            old = next(iter(registry['plans']))
            tokens.revoke(old)
            registry['plans'].pop(old)
        token = tokens.issue(OPERATION, target['identity'], details)
        registry['plans'][token] = {'target': target, 'details': details,
                                   'programs': {v['catalog_id']: v['program'] for v in views},
                                   'command': '\n'.join(v['command'] for v in views),
                                   'audit_version': _redact_text(version, known)}
    shown_views = []
    for view in views:
        shown = dict(view)
        for key in ('title', 'note'):
            shown[key] = _redact_text(shown[key], known)
        shown_views.append(shown)
    return {'token': token, 'os': sections, 'limit_s': details['limit_s'], 'interval_s': details['interval_s'],
            'needs_review': bool(items), 'recordings': shown_views, 'stop_command': stop_command,
            'memory': memory, 'expires_at': _iso(time.time() + tokens.ttl)}


# Orders the answers a view receives: they can arrive in another order than they
# were made. It starts at the clock so that a restarted app stays ahead.
_ANSWERS = itertools.count(int(time.time() * 1000))


def _view(job, after=0, summary=False, seq=None):
    # A running collection's caller holds _LOCK, so a higher seq is a later state.
    public = job['public']
    view = copy.deepcopy({key: value for key, value in public.items() if key not in ('items', 'os')})
    view['seq'] = next(_ANSWERS) if seq is None else seq
    view['items'] = [copy.deepcopy({key: value for key, value in item.items() if key != 'result'})
                     for item in public['items']]
    part = public['os']
    view['os'] = None if part is None else copy.deepcopy({key: value for key, value in part.items() if key != 'points'})
    if part is not None and not summary:
        view['os']['points'] = copy.deepcopy(part['points'][after:])
    if summary:
        view.pop('context', None)
        if view['os'] is not None:
            view['os'].pop('report', None)
            view['os'].pop('family', None)
    return view


def _job(payload, workspace, operation):
    _check(payload, operation)
    key = payload['collection_id']
    if not isinstance(key, str) or re.fullmatch('[0-9a-f]{32}', key) is None:
        _refuse('No such collection.', 'not_found')
    registry = _registry(workspace)
    job = registry['jobs'].get(key) or _read_saved(workspace, key)
    if job is None:
        _refuse('No such collection.', 'not_found')
    return job


def _new_public(key, details):
    return {'collection_id': key, 'state': 'planned', 'ended_by': None, 'created_at': _iso(),
            'started_at': None, 'finished_at': None, 'limit_s': details['limit_s'], 'interval_s': details['interval_s'],
            'stop': {'requested_at': None, 'signal': None, 'message': None, 'ends_by': None},
            'os': ({'state': 'waiting', 'sections': list(details['os']), 'points': [], 'next': 0,
                    'report': None, 'family': None, 'message': None, 'late_samples': 0} if details['os'] else None),
            'items': [{'catalog_id': item['catalog_id'], 'options': {k: v for k, v in item['options'].items() if k != 'seconds'},
                       'seconds': item['seconds'], 'state': 'planned', 'started_at': None, 'ended_at': None,
                       'message': None, 'has_result': False, 'result': None} for item in details['recordings']],
            'context': None, 'saved': False, 'audit_id': None}


def _sign_in(target):
    """Who signs in, and where: part of what the review token covers."""
    return dict({name: target['ssh'].get(name) for name in ('id', 'host', 'port', 'user', 'auth', 'key_path')},
                profile_id=target['profile_id'])


def _verify_material(job):
    details, target = job['pre']['details'], job['pre']['target']
    if (review_tokens.ReviewTokens.fingerprint(OPERATION, target['identity'], details) != job['fingerprint']
            or details['sign_in'] != _sign_in(target)):
        _refuse('The reviewed collection changed; nothing further was run.')
    programs = job['pre']['programs']
    if set(programs) != {item['catalog_id'] for item in details['recordings']}:
        _refuse('The reviewed programs changed; nothing further was run.')
    for item in details['recordings']:
        program = programs[item['catalog_id']]
        if (not isinstance(program, str) or _utf8_exceeds(program, galera_host.TRACE_STDIN_CAP)
                or hashlib.sha256(program.encode('utf-8')).hexdigest() != item['program_sha256']):
            _refuse('The reviewed program changed; nothing further was run.')
        galera_host._command(item['argv'], trace=True)
    if details['stop_command'] is not None:
        argv = galera_host.STOP_ARGV(details['stop_number'])
        if tuple(details['stop_argv']) != argv or galera_host._command(argv, trace_stop=True) != details['stop_command']:
            _refuse('The reviewed stop command changed; nothing was sent.')


def run(payload, workspace):
    _check(payload, 'run')
    registry, token, audit, job, target = _registry(workspace), payload['token'], None, None, None

    def reviewed():
        # Caller holds _LOCK.
        pre = registry['plans'].get(token) if isinstance(token, str) and len(token) <= 128 else None
        if pre is None or registry['closed']:
            _refuse('This review expired or was already used. Review again; nothing was run.')
        target, details = pre['target'], pre['details']
        try:
            registry['tokens'].check(token, OPERATION, target['identity'], details)
        except ValueError as exc:
            _refuse(str(exc))
        _connection_available(target)
        if details['recordings'] and (_busy_until(target['host_key'], target['trust']['fingerprint']) is not None or len(_BUSY) >= 2):
            _refuse('A recording is already active on this host, or two hosts are active.', 'busy')
        if len(registry['jobs']) >= MAX_RESULTS:
            _refuse('Delete an old collection before starting another.', 'capacity')
        return pre

    try:
        with _LOCK:
            pre = reviewed()
            target, details = pre['target'], pre['details']
        # Reads, and may write, the workspace database. A spawning recording
        # holds that database's write lock while it waits for _LOCK.
        _current(workspace, target)
        with _LOCK:
            if reviewed() is not pre:
                _refuse('This review expired or was already used. Review again; nothing was run.')
            registry['tokens'].check(token, OPERATION, target['identity'], details, consume=True)
            registry['plans'].pop(token)
            pre = copy.deepcopy(pre)
            key = secrets.token_hex(16)
            job = {'pre': pre, 'event': threading.Event(), 'stop_event': threading.Event(),
                   'wake': threading.Event(), 'starter_wake': threading.Event(),
                   'context_wake': threading.Event(), 'first_os_done': threading.Event(),
                   'spawn_lock': threading.Lock(), 'signal_lock': threading.Lock(),
                   'spawned': False, 'full_proved': False, 'context_worker': None,
                   'closing': False, 'runners': [], 'timer': None, 'starter': None,
                   'first_spawn': None, 'clock_started': None, 'known': [], 'secret': None,
                   'stop_tried_at': None,
                   'fingerprint': review_tokens.ReviewTokens.fingerprint(OPERATION, target['identity'], details),
                   'public': _new_public(key, details)}
            _verify_material(job)
            if details['recordings']:
                _BUSY[target['host_key']] = {'active': True, 'until': 0, 'wall_until': time.time(),
                    'owner': key, 'fingerprint': target['trust']['fingerprint'],
                    'host_key_claims': remote_actions._host_key_claims(target['trust']['fingerprint'])}
            _CONNECTION_BUSY[target['identity']] = key
            registry['jobs'][key] = job
            # Before the worker starts: another read may already show a later state.
            answer = {'collection_id': key, 'state': 'planned', 'seq': next(_ANSWERS)}
        if details['recordings']:
            audit = dbops.AuditTrail(workspace.store, OPERATION, 'ui')
            audit.connection = {k: v for k, v in target['ctx']['route'].items() if k != 'password'}
            audit.safety = target['ctx']['safety']
            audit.password = remote_service._secret(target['ssh'])
            reviewed_details = {name: value for name, value in details.items() if name != 'sign_in'}
            remote_actions._claim_attempt(audit, target['profile_id'], target['ssh']['id'], details['proof']['unit'],
                workspace, pre['command'], dict(reviewed_details, profile_id=target['profile_id'], ssh_id=target['ssh']['id'],
                    unit=details['proof']['unit'], spawned_at=None, version=pre['audit_version']), {'proof': details['proof']})
            job['public']['audit_id'] = audit.id
        worker = threading.Thread(target=_execute, args=(workspace, job, audit), name='host-collection', daemon=True)
        with _LOCK:
            # shutdown() joins the workers it sees; it must see this one.
            if registry['closed']:
                _refuse('The workspace is closing.', 'closed')
            job['worker'] = worker
            worker.start()
        return answer
    except Exception as exc:
        if job is not None:
            with _LOCK:
                key, target = job['public']['collection_id'], job['pre']['target']
                claim = _BUSY.get(target['host_key'])
                if claim and claim.get('owner') == key:
                    _BUSY.pop(target['host_key'], None)
                if _CONNECTION_BUSY.get(target['identity']) == key:
                    _CONNECTION_BUSY.pop(target['identity'], None)
                registry['jobs'].pop(key, None)
        if audit is not None and audit.id is not None:
            audit.complete('refused', outcome='not_sent', message='Collection refused before spawn.')
        if target is not None and isinstance(exc, (ValueError, ConnectorError)):
            known = _collection_secrets(workspace, target)
            _reraise_redacted(exc, known + list(_secrets_tuple(audit.password if audit is not None else None)))
        raise


def _context_sample(conn):
    from . import discover, waits
    started, at = time.monotonic(), _iso()
    reader = waits.Reader(conn, waits.WAITS_TAG)
    server = waits.preflight(reader)
    return {'top': discover.top_report(conn, limit=200, server_context=False, with_identity=True),
            'waits': waits._take(reader)(time.monotonic), 'server': server, 't': started, 'at': at}


def _collect_context(job, conn, starter_done, finishing):
    """Read two SQL snapshots without occupying the sampling or spawn lanes."""
    value = {'state': 'unavailable', 'reason': 'SQL context could not be sampled.'}
    baseline_ready = False
    try:
        # Stop may abandon a partial baseline only between statements. The
        # connector invokes this thread-local guard before each client login;
        # only shutdown cancels a statement already in flight.
        with read_cancel.scope(job['event'], guard=lambda: read_cancel.check(job['stop_event'])):
            read_cancel.check(job['stop_event'])
            first = _context_sample(conn)
            read_cancel.check(job['stop_event'])
        baseline_ready = True
        while not finishing.is_set():
            job['context_wake'].clear()
            read_cancel.check(job['event'])
            with _LOCK:
                closing = job['closing']
                ended = starter_done.is_set() and all(r['exited'].is_set() for r in job['runners'])
                signalled = job['public']['stop']['signal'] == 'sent'
            if closing:
                raise read_cancel.CancelledRead()
            if ended or signalled or finishing.is_set():
                break
            job['context_wake'].wait(.05)
        read_cancel.check(job['event'])
        with _LOCK:
            closing = job['closing']
        if closing:
            raise read_cancel.CancelledRead()
        if job['spawned']:
            with read_cancel.scope(job['event']):
                second = _context_sample(conn)
                value = _context_value(first, second)
    except (Exception, read_cancel.CancelledRead):
        if not baseline_ready and job['stop_event'].is_set() and not job['event'].is_set():
            value['reason'] = 'Collection stopped before the first SQL context sample completed.'
    finally:
        with _LOCK:
            job['public']['context'] = _redact_value(value, job['known'])


def _context_value(first, second):
    """Its own times: recordings can end long before the collection does."""
    return dict(_context_compare(first, second, max(.001, second['t'] - first['t'])),
                started_at=first['at'], ended_at=second['at'])


def _context_compare(first, second, duration):
    from . import waits
    a, b = first['top'], second['top']
    identity_a, identity_b = a.get('reading_server') or {}, b.get('reading_server') or {}
    valid = (identity_a.get('verified') and identity_b.get('verified') and
             identity_a.get('server_key') == identity_b.get('server_key'))
    a_uptime, b_uptime = (a.get('coverage') or {}).get('uptime_s'), (b.get('coverage') or {}).get('uptime_s')
    valid = bool(valid and a_uptime is not None and b_uptime is not None and b_uptime >= a_uptime)
    rows = []
    reset = False
    before = {(r.get('schema'), r.get('digest')): r for r in a.get('statements', [])}
    if valid:
        for item in b.get('statements', []):
            old = before.get((item.get('schema'), item.get('digest')))
            # Top-N is not the complete digest table: an absent baseline is
            # unknown, never zero. Do not mislabel lifetime totals as deltas.
            if old is None:
                continue
            counts = {name: item.get(name, 0) - old.get(name, 0) for name in ('count', 'total_ms')}
            if min(counts.values()) < 0:
                reset = True
            else:
                rows.append(dict(counts, digest=item.get('digest'), schema=item.get('schema')))
    return {'top': {'state': 'reset' if reset else 'partial' if valid else 'unknown',
                    'statements': [] if reset else rows,
                    'note': 'Deltas include only digests present in both top-200 samples.'},
            'waits': waits.compute_waits(second['server'], first['waits'], second['waits'], None, None,
                                          interval=duration) if valid else None}


def _safe_result(value, secret, depth=0):
    """Keep typed facts intact while redacting every free-text parser field."""
    return _redact_value(value, secret, depth=depth, strict=True, truncated_caps=_PARSER_TRUNCATED_CAPS)


def _prepare_collection_spawn(audit, already_spawned):
    if not already_spawned:
        # Keep the existing guard, but bound contention while the spawn gate
        # excludes Stop. A busy audit store must refuse rather than stall Stop.
        bounded = copy.copy(audit)
        bounded.store = copy.copy(audit.store)
        bounded.store._transaction = lambda: audit.store._transaction(timeout=1)
        return remote_actions._trace_prepare_spawn(bounded)
    # Later programs use the same pending lease and its original spawn anchor.
    # Do not call _trace_record_spawn again: that would extend the review lease.
    conn = audit.store._transaction(timeout=1)
    try:
        raw = conn.execute('SELECT attempted_at, target FROM audit WHERE id = ? AND status = ? AND operation = ?',
                           (audit.id, 'pending', OPERATION)).fetchone()
        row = {'operation': OPERATION, 'attempted_at': raw[0], 'target': json.loads(raw[1])} if raw else None
        if row is None or row['target'].get('spawned_at') is None or remote_actions._trace_claim_expired(row):
            _refuse('The collection lease expired; this recording was not started.')
        return conn
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        conn.close()
        raise


def _arm_limit(workspace, job):
    # Caller holds _LOCK.
    if job['clock_started'] is not None:
        return
    job['clock_started'] = time.monotonic()
    timer = threading.Timer(job['pre']['details']['limit_s'], _request_stop, args=(workspace, job, 'limit'))
    timer.daemon = True
    try:
        timer.start()
    except Exception:
        job['clock_started'] = None
        raise
    job['timer'] = timer


def _mark_started(workspace, job):
    with _LOCK:
        _arm_limit(workspace, job)
        if job['public']['started_at'] is None:
            job['public']['started_at'] = _iso()
        if job['public']['state'] == 'planned':
            job['public']['state'] = 'collecting'


def _live_early_runners(job):
    # Caller holds _LOCK.
    return [r for r in job['runners'] if r['spawned'] and r['details']['early_stop'] and not r['exited'].is_set()]


def _send_stop_signal(workspace, job, timeout_s=STOP_TIMEOUT_S, repeat=False):
    """Send the reviewed stop command once. The caller holds signal_lock; this
    releases it. A failed repeat never takes back a signal that was sent."""
    public = job['public']
    known, sent, reason = (), False, None
    try:
        with _LOCK:
            if (public['state'] in TERMINAL or not _live_early_runners(job)
                    or (repeat and (job['event'].is_set() or job['closing']))):
                return
            known, secret = tuple(job['known']), job['secret']
        target = job['pre']['target']

        def before_login():
            _verify_material(job)
            _current(workspace, target)
        before_login()
        result = galera_host.run(tuple(job['pre']['details']['stop_argv']), target['ssh'], secret, timeout_s,
                                 cancel=job['event'], trace_stop=True, cap=65536,
                                 host_key_alias=remote_service._host_key_alias(target['ssh']), before_login=before_login)
        # kill answers 1 (no such process) by design; 255 is SSH's own failure.
        sent = (type(result.get('exit_code')) is int and result['exit_code'] in (0, 1)
                and result.get('outcome') in ('ok', 'error') and not result.get('truncated'))
        reason = result.get('reason') or 'The SSH stop signal could not be confirmed.'
    except Exception as exc:
        reason = str(exc)
    finally:
        with _LOCK:
            # The last recording can exit while this command runs. Then there
            # is nothing left to stop, and a finished collection never changes.
            live = _live_early_runners(job)
            if public['state'] in TERMINAL:
                pass
            elif sent:
                public['stop'].update(signal='sent', message=None)
                for runner in live:
                    if runner['public']['state'] == 'running':
                        runner['public']['state'] = 'resolving'
            elif not live:
                if public['stop']['signal'] is None:
                    public['stop'].update(signal='not_needed', message=None)
            elif reason is not None and public['stop']['signal'] != 'sent':
                public['stop'].update(signal='failed', message=_redact_text(
                    reason + ' The recordings keep running until their timers. myflames tries again by itself.', known))
            job['stop_tried_at'] = time.monotonic()
        job['signal_lock'].release()
        job['wake'].set()


def _request_stop(workspace, job, ended_by='user', timeout_s=STOP_TIMEOUT_S):
    """Stop only sampling and future spawns. SSH readers keep their results.

    Lock order: spawn_lock -> SQLite claim -> _LOCK.
    No caller holds _LOCK while taking spawn_lock,
    joining a worker, or performing network I/O. The spawn gate spans only
    the final local checks, SQLite lease, Popen and on_spawn, never a host read.
    """
    if 'stop_event' not in job:
        return
    with job['spawn_lock']:
        with _LOCK:
            public = job['public']
            if public['state'] in TERMINAL:
                return
            job['stop_event'].set()
            job['starter_wake'].set()
            job['context_wake'].set()
            job['wake'].set()
            public['state'] = 'stopping'
            if public['ended_by'] is None:
                public['ended_by'] = ended_by
            stop_info = public['stop']
            if stop_info['requested_at'] is None:
                stop_info['requested_at'] = _iso()
            for item in public['items']:
                if item['state'] == 'planned':
                    item.update(state='cancelled', ended_at=_iso(), message=_redact_text(
                        'Stopped before this recording started.', job['known']))
            live = [r for r in job['runners'] if r['spawned'] and not r['exited'].is_set()]
            stop_info['ends_by'] = _iso(max(r['ends_at'] for r in live)) if live else None
            early = [r for r in live if r['details']['early_stop']]
            if not live:
                if stop_info['signal'] is None:
                    stop_info.update(signal='not_needed', message=None)
                return
            if not early:
                if stop_info['signal'] is None:
                    stop_info.update(signal='not_needed', message=_redact_text(
                        'These recordings cannot stop early on this host. Their timers will end them.', job['known']))
                return
    # One send at a time. A click while one is in flight needs no other: the
    # coordinator repeats until every early-stop recording has exited, because
    # a signal sent before bpftrace attached its probes is lost. Closing waits
    # for the one in flight, since nothing repeats after it.
    acquired = job['signal_lock'].acquire(True, timeout_s) if ended_by == 'closed' else job['signal_lock'].acquire(False)
    if acquired:
        try:
            _send_stop_signal(workspace, job, timeout_s=timeout_s)
        finally:
            job['context_wake'].set()


def stop(payload, workspace):
    with _LOCK:
        job = _job(payload, workspace, 'stop')
    _request_stop(workspace, job)
    with _LOCK:
        return _view(job)


def _check_process(workspace, job, remote, conn, full=False, cancel=None):
    cancel = job['stop_event'] if cancel is None else cancel
    target, details = job['pre']['target'], job['pre']['details']
    if cancel.is_set():
        raise read_cancel.CancelledRead()
    _current(workspace, target)
    if full:
        proof = _redacted_proof(_prove(workspace, target, remote, conn,
            _runner(workspace, target, job['secret'], cancel), hide=job['known']), job['known'])
        valid = _same_proof(details['proof'], proof)
    else:
        valid = (_refresh_pid(conn, details['proof']) == details['pid']
                 and _start_time(remote, details['pid']) == details['pid_start_time'])
    if not valid:
        _refuse('The database process restarted or its identity changed during collection.', 'pid_changed')
    _current(workspace, target)


def _run_item(workspace, job, runner, audit, remote, conn):
    from . import ebpf_catalog
    details, target = job['pre']['details'], job['pre']['target']
    item, public = runner['details'], runner['public']
    claim, gate, timer = None, False, None

    def release_claim():
        # Never raises: a kept gate or an unset event would leave this
        # collection active, and its host busy, until myflames is restarted.
        nonlocal claim, gate
        held, claim = claim, None
        if held is not None:
            try:
                if held.in_transaction:
                    held.execute('ROLLBACK')
            except sqlite3.Error:
                pass  # close() discards an open transaction.
            finally:
                try:
                    held.close()
                except sqlite3.Error:
                    pass
        if gate:
            gate = False
            job['spawn_lock'].release()

    def before_spawn():
        nonlocal claim, gate
        with read_cancel.scope(job['stop_event']):
            if not job['full_proved']:
                _refuse('The database process proof did not complete; this recording was not started.')
            # The program filters by PID: check it, and its start time, right
            # before every spawn, the first one included.
            _check_process(workspace, job, remote, conn)
            job['spawn_lock'].acquire()
            gate = True
            if job['stop_event'].is_set():
                raise read_cancel.CancelledRead()
            _verify_material(job)
            _current(workspace, target)
            if job['first_spawn'] is not None and time.monotonic() - job['first_spawn'] > SPAWN_WINDOW_S:
                _refuse('This recording did not start within the 30-second spawn window.', 'spawn_window')
            claim = _prepare_collection_spawn(audit, job['spawned'])
            if job['first_spawn'] is not None and time.monotonic() - job['first_spawn'] > SPAWN_WINDOW_S:
                _refuse('This recording did not start within the 30-second spawn window.', 'spawn_window')

    def read_threads():
        try:
            with read_cancel.scope(job['event']):
                runner['threads'] = _thread_snapshot(conn, details['pid'])
        except read_cancel.CancelledRead:
            pass  # Shutdown cancels optional SQL, not a confirmed result.

    def resolving():
        with _LOCK:
            if public['state'] == 'running':
                public['state'] = 'resolving'
        job['wake'].set()
        # bpftrace can resolve symbols for seconds after the window. The
        # threads it saw may end, and their IDs be reused, meanwhile.
        if not job['event'].is_set():
            read_threads()

    def settle_timer():
        # Its SQL read must end before this connection closes.
        if timer is not None:
            timer.cancel()
            try:
                timer.join()
            except RuntimeError:
                pass

    def spawned():
        nonlocal timer
        now = time.monotonic()
        first = not job['spawned']
        with _LOCK:  # The coordinator reads these together.
            runner['started'], runner['ends_at'], runner['spawned'] = now, time.time() + item['kill_budget_s'], True
        job['spawned'] = True
        if first:
            job['first_spawn'] = now
        try:
            with _LOCK:
                busy = _BUSY[target['host_key']]
                busy.update(until=max(busy['until'], now + item['kill_budget_s']),
                            wall_until=max(busy['wall_until'], runner['ends_at']))
                public.update(state='running', started_at=_iso())
            if first:
                remote_actions._trace_record_spawn(audit, claim)
            else:
                claim.execute('COMMIT')
            _mark_started(workspace, job)
            window_timer = threading.Timer(item['seconds'], resolving)
            window_timer.daemon = True
            window_timer.start()
            timer = window_timer
        finally:
            release_claim()
            runner['ready'].set()
            job['starter_wake'].set()
            job['wake'].set()

    try:
        result = galera_host.run(item['argv'], target['ssh'], job['secret'], item['kill_budget_s'],
            trace=True, parse_only=True, stdin_bytes=job['pre']['programs'][item['catalog_id']].encode('utf-8'),
            cap=OUTPUT_CAP, cancel=job['event'], host_key_alias=remote_service._host_key_alias(target['ssh']),
            before_login=before_spawn, on_spawn=spawned)
        release_claim()
        # Confirm transport exit before any optional SQL or parsing can fail.
        code = result.get('exit_code')
        runner['confirmed'] = (type(code) is int and code >= 0 and code != 255
                               and result.get('outcome') in ('ok', 'error') and not result.get('truncated'))
        runner['exited'].set()
        job['context_wake'].set()
        job['wake'].set()
        with _LOCK:
            if runner['spawned']:
                public['state'] = 'resolving'
        raw = galera_host.parse_text(result)
        if result.get('truncated') or _utf8_exceeds(raw, OUTPUT_CAP) or _utf8_exceeds(result.get('output') or '', OUTPUT_CAP):
            raise ValueError('Recording output exceeded the %d MiB limit. Choose a shorter collection limit.' % (OUTPUT_CAP >> 20))
        if not runner['spawned'] or not runner['confirmed']:
            raise ValueError(result.get('reason') or 'The recording exit could not be confirmed; its timer will end it.')
        if result.get('outcome') != 'ok' and not raw.strip():
            raise ValueError(result.get('reason') or 'Recording failed.')
        settle_timer()
        if runner['threads'] is None and result.get('outcome') == 'ok' and not job['event'].is_set():
            read_threads()  # Stopped early: the window ended just now.
        thread_snapshot = runner['threads'] or {'threads': {}, 'note': None}
        parsed = ebpf_catalog.parse(item['catalog_id'], raw, details['version'], threads=thread_snapshot['threads'],
                                    arch=details.get('arch'), hide=job['known'])
        del raw
        parsed = _safe_result(parsed, job['known'])
        if result.get('outcome') != 'ok' or parsed.get('error'):
            raise ValueError(parsed.get('error') or result.get('reason') or 'Recording failed.')
        note = thread_snapshot['note']
        if thread_snapshot['threads']:
            note = ((note + ' ') if note else '') + ('Thread kinds come from one Performance Schema read at the end of the window; '
                "a thread that ended and whose ID was reused during the window can show the newer thread's kind.")
        parsed['thread_kinds_note'] = _redact_text(note, job['known'])
        if note:
            parsed.setdefault('notes', []).append(_redact_text(note, job['known']))
        with _LOCK:
            public.update(state='done', result=parsed, has_result=True, message=None)
    except (Exception, read_cancel.CancelledRead) as exc:
        with _LOCK:
            cancelled = job['stop_event'].is_set() and not runner['spawned']
            public.update(state='cancelled' if cancelled else 'failed',
                          message=_redact_text('Stopped before this recording started.' if cancelled else str(exc), job['known']))
    finally:
        release_claim()
        settle_timer()
        with _LOCK:
            public['ended_at'] = _iso()
        runner['exited'].set()
        runner['ready'].set()
        runner['done'].set()
        job['context_wake'].set()
        job['starter_wake'].set()
        job['wake'].set()


def _safe_point(point, secrets):
    # Device and thread names are data keys, unlike schema keys.
    for group in ('disks', 'threads'):
        if isinstance(point.get(group), dict):
            point[group] = {_redact_text(k, secrets): v for k, v in point[group].items()}
    return point


def _append_os_point(job, point):
    point = _safe_point(_redact_value(point, job['known']), job['known'])
    with _LOCK:
        part = job['public']['os']
        part['points'].append(point)
        part['next'] = len(part['points'])


def _both(cancel, call, beside):
    """Two reads that do not need each other, at the same time.

    Every SQL statement is a client sign-in of its own (0.3 s on a server a few
    milliseconds away), so one after the other they would not fit a short
    interval. The helper thread never outlives this call.
    """
    answer = {}

    def work():
        try:
            with read_cancel.scope(cancel):
                answer['value'] = beside()
        except (Exception, read_cancel.CancelledRead) as exc:
            answer['error'] = exc

    worker = threading.Thread(target=work, name='host-collection-read', daemon=True)
    worker.start()
    try:
        value = call()
    finally:
        worker.join()
    if 'error' in answer:
        raise answer['error']
    return value, answer['value']


def _read_os(remote, conn, details, paths, cancel):
    """One host sample and, when thread CPU is ticked, the names of its threads."""
    from . import host_metrics

    def sample():
        return host_metrics.take_sample(remote, details['pid'], paths=paths, sections=details['os'])

    def names():
        try:
            return _thread_snapshot(conn, details['pid'])
        except Exception:
            return {'threads': {}, 'note': 'Thread kinds come from OS thread names only: Performance Schema read failed.'}

    return _both(cancel, sample, names) if 'threads' in details['os'] else (sample(), None)


def _os_window(first, last, names):
    from . import host_metrics
    return host_metrics.compare(first, last, **({'threads': names['threads'], 'thread_note': names['note']} if names else {}))


def _sample_os(workspace, job, remote, conn, samples):
    from . import health, host_metrics
    part, details = job['public']['os'], job['pre']['details']
    started = time.monotonic()
    first_sample = 'first' not in samples
    step = min(details['interval_s'], 2) if first_sample else details['interval_s']
    with _LOCK:
        clock_started = job['clock_started']
    if clock_started is not None and started - clock_started >= details['limit_s']:
        return started + step
    try:
        with read_cancel.scope(job['stop_event']):
            # The coordinator checked before starting any helper thread.
            if not first_sample:
                _check_process(workspace, job, remote, conn)
            if 'paths' not in samples:
                samples['paths'] = _paths(conn)
            current, names = _read_os(remote, conn, details, samples['paths'], job['stop_event'])
        with read_cancel.scope(job['event']):
            _check_process(workspace, job, remote, conn, cancel=job['event'])
        previous = samples.get('last')
        first = samples.get('first', current)
        samples.setdefault('first', current)
        samples['last'] = current
        samples['count'] = samples.get('count', 0) + 1
        samples['threads'] = names
        point = host_metrics.series_point(_os_window(previous, current, names), first['t']) if previous else None
        _mark_started(workspace, job)
        with _LOCK:
            part['state'] = 'sampling'
        if first_sample:
            job['first_os_done'].set()
            try:
                with read_cancel.scope(job['stop_event']):
                    samples['sql_first'], samples['variables'] = _both(
                        job['stop_event'], lambda: health.take_sample(conn), lambda: _sql_variables(conn))
            except (Exception, read_cancel.CancelledRead):
                pass  # Only the SQL cross-checks are lost.
        if point is not None:
            _append_os_point(job, point)
        with _LOCK:
            if time.monotonic() - started > details['interval_s']:
                part['late_samples'] += 1
    except read_cancel.CancelledRead:
        pass
    except Exception as exc:
        if getattr(exc, 'code', None) == 'pid_changed':
            samples['restarted'] = True
        with _LOCK:
            part.update(state='failed', message=_redact_text(str(exc), job['known']))
    return started + step


def _finish_os(workspace, job, remote, conn, samples):
    from . import health, host_metrics, host_rules
    part = job['public']['os']
    if part is None or samples.get('finished'):
        return
    samples['finished'] = True
    if 'first' not in samples:
        with _LOCK:
            if part['state'] != 'failed':
                part.update(state='failed', message=_redact_text('No OS sample was completed.', job['known']))
        return
    with _LOCK:
        closing = job['closing']
    closing_report = None
    if samples.get('count') == 1 and not samples.get('restarted') and not job['event'].is_set() and not closing:
        details = job['pre']['details']
        try:
            with read_cancel.scope(job['event']):
                _check_process(workspace, job, remote, conn, cancel=job['event'])
                current, names = _read_os(remote, conn, details, samples['paths'], job['event'])
                _check_process(workspace, job, remote, conn, cancel=job['event'])
            samples['threads'] = names
            closing_report = _os_window(samples['first'], current, names)
            point = host_metrics.series_point(closing_report, samples['first']['t'])
            samples['last'] = current
            samples['count'] = 2
            _append_os_point(job, point)
        except (Exception, read_cancel.CancelledRead) as exc:
            if getattr(exc, 'code', None) == 'pid_changed':
                samples['restarted'] = True
            closing_report = None
    try:
        report = (closing_report if closing_report is not None else
                  _os_window(samples['first'], samples['last'], samples.get('threads')))
        # Optional SQL and diagnostics cannot erase a successfully parsed OS
        # window. Keep it even when a later step fails.
        with _LOCK:
            part['report'] = _redact_value(report, job['known'])
        sql = None
        with _LOCK:
            closing = job['closing']
        if (not samples.get('restarted') and not job['event'].is_set() and not closing
                and 'variables' in samples and 'sql_first' in samples):
            try:
                with read_cancel.scope(job['event']):
                    second = health.take_sample(conn)
                sql = {'variables': samples['variables'], 'status': second['status'],
                       'status_rates': _status_rates(samples['sql_first'], second)}
            except (Exception, read_cancel.CancelledRead):
                pass
        family = host_rules.host_family(report, sql)
        shown = _redact_value(family, job['known'])
        _restore_host_family_facts(shown, family)
        with _LOCK:
            part['family'] = shown
            if part['state'] != 'failed':
                part['state'] = 'done'
    except Exception as exc:
        with _LOCK:
            part.update(state='failed', message=_redact_text(str(exc), job['known']))


def _execute(workspace, job, audit):
    target, details = job['pre']['target'], job['pre']['details']
    samples = {}
    try:
        job['known'] = _collection_secrets(workspace, target)
        _verify_material(job)
        if job['stop_event'].is_set():
            raise read_cancel.CancelledRead()
        job['secret'] = remote_service._secret(target['ssh'])
        if job['secret']:
            job['known'].append(job['secret'])
        _current(workspace, target)
        if audit is not None:
            audit.password = job['secret']
        # One owned, pinned SFTP session and one SQL connection for the whole
        # collection. Only this worker closes them, after every item is joined.
        with contextlib.ExitStack() as stack:
            with read_cancel.scope(job['stop_event']):
                remote = stack.enter_context(sftp.SftpSession(
                    secret=job['secret'], before_login=lambda: _current(workspace, target),
                    host_key_alias=remote_service._host_key_alias(target['ssh']), pin_known_hosts=True,
                    hide=job['known'], **ssh_connections.session_spec(target['ssh'])))
                conn = stack.enter_context(_sql(workspace, target, secrets_out=job['known'], extra_secrets=job['known']))
            # Warm the SQL connection on the coordinator before sharing it.
            # Each query owns its client process/options; SFTP locks itself.
            with read_cancel.scope(job['stop_event']):
                _check_process(workspace, job, remote, conn)
            starter = context_worker = None
            starter_done = threading.Event()
            finishing = threading.Event()
            try:
                next_sample = time.monotonic()
                if job['public']['os'] is None:
                    job['first_os_done'].set()
                if details['recordings'] and not job['stop_event'].is_set():
                    context_thread = threading.Thread(target=_collect_context,
                        args=(job, conn, starter_done, finishing), name='collection-context', daemon=True)
                    context_thread.start()
                    context_worker = context_thread
                    job['context_worker'] = context_worker
                    def start_recordings():
                        try:
                            with read_cancel.scope(job['stop_event']):
                                _check_process(workspace, job, remote, conn, full=True)
                            job['full_proved'] = True
                            while not job['first_os_done'].wait(.05):
                                if job['stop_event'].is_set() or job['event'].is_set():
                                    return
                            for details_item, public_item in zip(details['recordings'], job['public']['items']):
                                with _LOCK:
                                    if job['stop_event'].is_set() or job['event'].is_set():
                                        break
                                    runner = {'details': details_item, 'public': public_item, 'spawned': False, 'confirmed': False,
                                              'ready': threading.Event(), 'exited': threading.Event(), 'done': threading.Event(),
                                              'started': None, 'ends_at': None, 'threads': None}
                                    job['runners'].append(runner)
                                thread = threading.Thread(target=_run_item, args=(workspace, job, runner, audit, remote, conn),
                                                          name='collection-' + details_item['catalog_id'], daemon=True)
                                try:
                                    thread.start()
                                except Exception as exc:
                                    with _LOCK:
                                        public_item.update(state='failed', ended_at=_iso(),
                                                           message=_redact_text(str(exc), job['known']))
                                    runner['exited'].set()
                                    runner['ready'].set()
                                    runner['done'].set()
                                    job['wake'].set()
                                    continue
                                runner['worker'] = thread
                                # The next spawn cannot overtake before_login/on_spawn.
                                # Stop ends the starter at once.
                                while not runner['ready'].is_set() and not job['stop_event'].is_set() and not job['event'].is_set():
                                    job['starter_wake'].clear()
                                    if runner['ready'].is_set() or job['stop_event'].is_set() or job['event'].is_set():
                                        break
                                    job['starter_wake'].wait(.05)
                                if job['stop_event'].is_set() or job['event'].is_set():
                                    break
                        except (Exception, read_cancel.CancelledRead) as exc:
                            with _LOCK:
                                cancelled = job['stop_event'].is_set()
                                for item in job['public']['items']:
                                    if item['state'] == 'planned':
                                        item.update(state='cancelled' if cancelled else 'failed', ended_at=_iso(),
                                            message=_redact_text('Stopped before this recording started.'
                                                                 if cancelled else str(exc), job['known']))
                        finally:
                            starter_done.set()
                            job['context_wake'].set()
                            job['wake'].set()
                    starter_thread = threading.Thread(target=start_recordings, name='collection-starter', daemon=True)
                    starter_thread.start()
                    starter = starter_thread
                    with _LOCK:
                        job['starter'] = starter
                else:
                    starter_done.set()
                if job['public']['os'] is not None:
                    try:
                        if not job['stop_event'].is_set():
                            next_sample = _sample_os(workspace, job, remote, conn, samples)
                    finally:
                        # Also release the spawn gate if the OS part failed.
                        job['first_os_done'].set()
                repeats = 0
                while True:
                    job['wake'].clear()
                    now = time.monotonic()
                    with _LOCK:
                        for runner in job['runners']:
                            if runner['spawned'] and now - runner['started'] >= runner['details']['seconds']:
                                if runner['public']['state'] == 'running':
                                    runner['public']['state'] = 'resolving'
                        part = job['public']['os']
                        limit_reached = (job['clock_started'] is not None
                                         and now - job['clock_started'] >= details['limit_s'])
                        sampling = (part is not None and part['state'] in ('waiting', 'sampling')
                                    and not job['stop_event'].is_set() and not limit_reached)
                        pending = (not starter_done.is_set()) or any(not runner['done'].is_set() for runner in job['runners'])
                        next_repeat = None
                        if (job['stop_event'].is_set() and not job['event'].is_set() and not job['closing']
                                and job['stop_tried_at'] is not None and _live_early_runners(job)):
                            next_repeat = job['stop_tried_at'] + STOP_REPEAT_DELAYS_S[min(repeats, len(STOP_REPEAT_DELAYS_S) - 1)]
                    if limit_reached and not job['stop_event'].is_set():
                        _request_stop(workspace, job, 'limit')
                        continue
                    if sampling and now >= next_sample:
                        next_sample = _sample_os(workspace, job, remote, conn, samples)
                        continue
                    if part is not None and not sampling and not samples.get('finished'):
                        _finish_os(workspace, job, remote, conn, samples)
                        continue
                    if next_repeat is not None and now >= next_repeat and job['signal_lock'].acquire(False):
                        repeats += 1
                        try:
                            _send_stop_signal(workspace, job, repeat=True)
                        finally:
                            job['context_wake'].set()
                        continue
                    if not sampling and not pending:
                        break
                    wait_s = .1
                    if sampling:
                        wait_s = min(wait_s, max(0, next_sample - now))
                    if next_repeat is not None:
                        wait_s = min(wait_s, max(.01, next_repeat - now))
                    job['wake'].wait(wait_s)
            finally:
                # Release helper waits even when setup/sampling raised.
                job['first_os_done'].set()
                if starter is not None:
                    starter.join()
                starter_done.set()
                finishing.set()
                job['context_wake'].set()
                # No SQL or SFTP context closes while a recording uses it.
                with _LOCK:
                    runners = tuple(job['runners'])
                for runner in runners:
                    worker = runner.get('worker')
                    if worker is not None:
                        worker.join()
                with _LOCK:
                    job['public']['state'] = 'stopping'
                    if job['public']['ended_by'] is None:
                        good = bool(samples.get('first')) or any(item['has_result'] for item in job['public']['items'])
                        os_failed = job['public']['os'] is not None and job['public']['os']['state'] == 'failed'
                        job['public']['ended_by'] = 'finished' if good and not os_failed else 'error'
                try:
                    if not samples.get('finished'):
                        _finish_os(workspace, job, remote, conn, samples)
                finally:
                    if context_worker is not None:
                        context_worker.join()
    except (Exception, read_cancel.CancelledRead) as exc:
        with _LOCK:
            cancelled = job['stop_event'].is_set()
            for item in job['public']['items']:
                if item['state'] == 'planned':
                    item.update(state='cancelled' if cancelled else 'failed', ended_at=_iso(),
                                message=_redact_text('Stopped before this recording started.' if cancelled else str(exc), job['known']))
            part = job['public']['os']
            if part is not None and part['state'] in ('waiting', 'sampling'):
                part.update(state='failed', message=_redact_text('No OS sample was completed.' if cancelled else str(exc), job['known']))
            if job['public']['ended_by'] is None:
                job['public']['ended_by'] = 'error'
    finally:
        timer = job['timer']
        if timer is not None:
            timer.cancel()
            timer.join()
        all_exits = all(r['confirmed'] for r in job['runners'] if r['spawned'])
        with _LOCK:
            public = job['public']
            for item in public['items']:
                if item['state'] == 'planned':
                    item.update(state='cancelled', ended_at=_iso(), message=_redact_text('Stopped before this recording started.', job['known']))
            has_os = public['os'] is not None and (public['os']['report'] is not None or bool(public['os']['points']))
            state = 'done' if has_os or any(item['has_result'] for item in public['items']) else 'failed'
            if public['ended_by'] is None:
                public['ended_by'] = 'error'
        try:
            if audit is not None:
                status = 'refused' if not job['spawned'] else 'unknown' if not all_exits else 'ok' if state == 'done' else 'error'
                audit.complete(status, outcome=state, message='Collection finished.')
        finally:
            with _LOCK:
                key = public['collection_id']
                busy = _BUSY.get(target['host_key'])
                if busy and busy.get('owner') == key:
                    busy['active'] = False
                    if all_exits:
                        busy['until'] = 0
                    _busy_until(target['host_key'])
                if _CONNECTION_BUSY.get(target['identity']) == key:
                    _CONNECTION_BUSY.pop(target['identity'], None)
                target['connection'].pop('password', None)
                job['secret'] = None
                job['known'] = []
                # Programs and transport material are not results and are never
                # retained after the worker and limit timer have finished.
                job['pre']['programs'].clear()
                # Last: a finished collection can be kept, deleted, or followed
                # by another Start, so nothing may still be held here.
                public.update(state=state, finished_at=_iso())


def list_collections(payload, workspace):
    from . import ebpf_catalog
    _check(payload, 'list')
    target = _target(workspace, payload['connection'])
    with _LOCK:
        jobs = _registry(workspace)['jobs']
        in_memory = set(jobs)
        summaries = [_view(job, summary=True) for job in jobs.values()
                     if job['pre']['target']['identity'] == target['identity']]
        # The files are read later, but this list never outranks one made after it.
        files_seq, seq = next(_ANSWERS), next(_ANSWERS)
    # Files are read without the lock: a running collection keeps going.
    folder = workspace.store.path.parent / 'recordings'
    if folder.exists():
        secret_store._ensure_private_directory(folder)
        found = []
        for path in folder.iterdir():
            if re.fullmatch(r'[0-9a-f]{32}\.json', path.name) is not None and path.stem not in in_memory:
                try:
                    found.append((path.lstat().st_mtime, path.stem))
                except OSError:
                    continue  # Deleted since the folder was listed.
        kept = 0
        for _mtime, key in sorted(found, reverse=True)[:MAX_SAVED_SCAN]:
            try:
                saved = _read_saved(workspace, key)
            except (ValueError, OSError):
                continue  # One damaged file never hides the others.
            if saved is not None and saved['pre']['target']['identity'] == target['identity']:
                summaries.append(_view(saved, summary=True, seq=files_seq))
                kept += 1
                if kept >= MAX_RESULTS:
                    break
    catalog = copy.deepcopy(ebpf_catalog.entries(None))
    for entry in catalog:
        entry.update(enabled=None, why_not=None)
    return {'collections': summaries, 'seq': seq, 'catalog': catalog}


def get(payload, workspace):
    with _LOCK:
        job = _job(payload, workspace, 'get')
        after = payload['after']
        if type(after) is not int or after < 0:
            _refuse('after must be a non-negative point index.', 'invalid_request')
        return _view(job, after=after)


def result(payload, workspace):
    with _LOCK:
        job = _job(payload, workspace, 'result')
        ident = payload['catalog_id']
        item = next((item for item in job['public']['items'] if item['catalog_id'] == ident), None) if isinstance(ident, str) else None
        if item is None:
            _refuse('No such recording in this collection.', 'not_found')
        return {'catalog_id': ident, 'result': copy.deepcopy(item['result']), 'message': item['message']}


def _save_path(workspace, key):
    if not isinstance(key, str) or re.fullmatch('[0-9a-f]{32}', key) is None:
        _refuse('No such collection.', 'not_found')
    folder = workspace.store.path.parent / 'recordings'
    secret_store._ensure_private_directory(folder)
    return folder / (key + '.json')


def _read_saved(workspace, key):
    """Private generated filenames only; the old single-result format is read-only."""
    folder = workspace.store.path.parent / 'recordings'
    if not folder.exists():
        return None
    path = _save_path(workspace, key)
    with _FILE_LOCK:
        try:
            fd, _ = secret_store._open_private_file(path, os.O_RDONLY)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'rb') as stream:
            data = stream.read(OUTPUT_CAP + 1)
    if len(data) > OUTPUT_CAP:
        raise ValueError('The saved collection exceeds the %d MiB limit.' % (OUTPUT_CAP >> 20))
    try:
        value = json.loads(data.decode('utf-8'))
    except RecursionError:
        raise ValueError('The saved collection has an invalid format.') from None
    if not isinstance(value, dict):
        raise ValueError('The saved collection has an invalid format.')
    legacy = {'recording_id', 'catalog_id', 'created_at', 'result', 'profile_id',
              'connection_identity', 'host_key_fingerprint'}
    if set(value) == legacy:
        if (value['recording_id'] != key or any(not isinstance(value[k], str) for k in legacy - {'result'})
                or not isinstance(value['result'], dict) or not _saved_word(value['catalog_id'])
                or not _saved_time(value['created_at'])):
            raise ValueError('The saved recording has an invalid format.')
        public = _new_public(key, {'limit_s': None, 'interval_s': None, 'os': [], 'recordings': []})
        public.update(state='done', ended_by='finished', created_at=value['created_at'], saved=True)
        public['items'] = [{'catalog_id': value['catalog_id'], 'options': None, 'seconds': None, 'state': 'done',
                            'started_at': None, 'ended_at': None, 'message': None, 'has_result': True,
                            'result': _safe_names(_safe_result(value['result'], None))}]
    elif (set(value) == {'format', 'collection', 'profile_id', 'connection_identity', 'host_key_fingerprint'}
          and value.get('format') == 'collection-1.0'):
        public = _safe_result(value['collection'], None)
        _validate_saved_public(public, key)
        if public['os'] is not None:
            public['os']['points'] = [_safe_point(point, None) for point in public['os']['points']]
        for item in public['items']:
            item['result'] = _safe_names(item['result'])
        public['saved'] = True
    else:
        raise ValueError('The saved collection has an invalid format.')
    if any(not isinstance(value.get(k), str) for k in ('profile_id', 'connection_identity', 'host_key_fingerprint')):
        raise ValueError('The saved collection identity is invalid.')
    return {'pre': {'target': {'identity': value['connection_identity'], 'profile_id': value['profile_id'],
                               'trust': {'fingerprint': value['host_key_fingerprint']}}}, 'public': public}


def _safe_names(value):
    """Names inside a kept result: the view shows some of them as column titles."""
    if isinstance(value, dict):
        return {terminal_text(name): _safe_names(item) for name, item in value.items()}
    return [_safe_names(item) for item in value] if isinstance(value, list) else value


def _saved_word(value):
    """An identifier of this module or its catalog. The view builds selectors from it."""
    return isinstance(value, str) and re.fullmatch('[a-z][a-z0-9_]{0,63}', value) is not None


def _saved_time(value):
    return isinstance(value, str) and re.fullmatch(
        r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]{5,15}(?:Z|[+-][0-9]{2}:[0-9]{2})', value) is not None


def _saved_count(value):
    return type(value) is int and 0 <= value <= 1 << 31


def _saved_fields(value, **checks):
    """Every named field is None or passes its check."""
    return all(value[name] is None or check(value[name]) for name, check in checks.items())


def _validate_saved_public(public, key):
    from . import host_metrics
    def text(value):
        return isinstance(value, str)
    prototype = _new_public(key, {'limit_s': None, 'interval_s': None, 'os': [], 'recordings': []})
    if (not isinstance(public, dict) or set(public) != set(prototype) or public.get('collection_id') != key
            or public.get('state') != 'done' or public.get('context') is not None
            or not isinstance(public.get('items'), list) or len(public['items']) > 10
            or not isinstance(public.get('stop'), dict) or set(public['stop']) != set(prototype['stop'])
            or not _saved_fields(public, ended_by=_saved_word, created_at=_saved_time, started_at=_saved_time,
                                 finished_at=_saved_time, limit_s=_saved_count, interval_s=_saved_count,
                                 audit_id=lambda value: text(value) or _saved_count(value))
            or not _saved_fields(public['stop'], requested_at=_saved_time, signal=_saved_word, message=text,
                                 ends_by=_saved_time)):
        raise ValueError('The saved collection has an invalid format.')
    seen = set()
    fields = {'catalog_id', 'options', 'seconds', 'state', 'started_at', 'ended_at', 'message', 'has_result', 'result'}
    for item in public['items']:
        if (not isinstance(item, dict) or set(item) != fields or not _saved_word(item['catalog_id'])
                or item['catalog_id'] in seen or item['state'] not in ('done', 'failed', 'cancelled')
                or (item['result'] is not None and not isinstance(item['result'], dict))
                or item['has_result'] is not (item['result'] is not None)
                or not _saved_fields(item, options=lambda value: isinstance(value, dict), seconds=_saved_count,
                                     started_at=_saved_time, ended_at=_saved_time, message=text)):
            raise ValueError('The saved recording item has an invalid format.')
        seen.add(item['catalog_id'])
    part = public['os']
    if part is not None:
        if (not isinstance(part, dict) or set(part) != {'state', 'sections', 'points', 'next', 'report', 'family', 'message', 'late_samples'}
                or part['state'] not in ('done', 'failed') or not isinstance(part['points'], list) or len(part['points']) > MAX_SAVED_POINTS
                or not isinstance(part['sections'], list) or not part['sections']
                or any(not isinstance(v, str) or v not in host_metrics.SECTIONS for v in part['sections'])
                or len(set(part['sections'])) != len(part['sections'])
                or not _saved_count(part['next']) or not _saved_count(part['late_samples'])
                or not _saved_fields(part, message=text)
                or any(not isinstance(v, dict) for v in part['points'])
                or any(part[k] is not None and not isinstance(part[k], dict) for k in ('report', 'family'))):
            raise ValueError('The saved OS statistics have an invalid format.')


def save(payload, workspace):
    with _LOCK:
        job = _job(payload, workspace, 'save')
        public = job['public']
        if public['state'] != 'done':
            _refuse('Only a finished collection with parsed results can be saved.', 'not_finished')
        if public['saved']:
            return _view(job)
        saved = copy.deepcopy(public)
        saved['context'] = None  # SQL context is in-memory only, never an export.
        saved['saved'] = True
        _validate_saved_public(saved, public['collection_id'])
        target = job['pre']['target']
        data = json.dumps({'format': 'collection-1.0', 'collection': saved,
                           'profile_id': target['profile_id'], 'connection_identity': target['identity'],
                           'host_key_fingerprint': target['trust']['fingerprint']}, allow_nan=False).encode('utf-8')
        if len(data) > OUTPUT_CAP:
            _refuse('The parsed collection exceeds the saved-result limit.', 'too_large')
        path = _save_path(workspace, public['collection_id'])
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
                     | getattr(os, 'O_BINARY', 0), 0o600)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            path.unlink()
            raise
        public['saved'] = True
        return _view(job)


def delete(payload, workspace):
    with _LOCK:
        job = _job(payload, workspace, 'delete')
        if job['public']['state'] not in TERMINAL:
            _refuse('Stop this collection before deleting it.', 'busy')
        key = job['public']['collection_id']
        if job['public']['saved']:
            path = _save_path(workspace, key)
            with _FILE_LOCK:
                fd, _ = secret_store._open_private_file(path, os.O_RDONLY)
                os.close(fd)
                path.unlink()
        _registry(workspace)['jobs'].pop(key, None)
        return {'collection_id': key, 'deleted': True}


def shutdown(workspace):
    registry = getattr(workspace, 'remote_traces', None)
    if registry is None:
        return
    with _LOCK:
        registry['closed'] = True
        registry['plans'].clear()
        jobs = tuple(registry['jobs'].values())
        for job in jobs:
            if 'closing' in job:
                job['closing'] = True
                if job['public']['state'] not in TERMINAL and job['public']['ended_by'] is None:
                    job['public']['ended_by'] = 'closed'  # Before its worker can see the stop.
    # First no collection may start another recording; then each host gets its
    # Stop, one after the other.
    for job in jobs:
        for name in ('stop_event', 'starter_wake', 'context_wake', 'wake'):
            if name in job:
                job[name].set()
    for job in jobs:
        _request_stop(workspace, job, ended_by='closed', timeout_s=SHUTDOWN_STOP_TIMEOUT_S)
        job['stop_event'].set()
        job['event'].set()  # Local cleanup only on shutdown, never ordinary Stop.
        if 'starter_wake' in job:
            job['starter_wake'].set()
        job['wake'].set()
    for job in jobs:
        worker = job.get('worker')
        if worker is not None:
            worker.join(3)


def response(path, payload, workspace):
    operation = path.rsplit('/', 1)[-1]
    handlers = {'host': host, 'readiness': readiness, 'plan': plan, 'run': run, 'stop': stop,
                'list': list_collections, 'get': get, 'result': result, 'save': save, 'delete': delete}
    return handlers[operation](payload, workspace)
