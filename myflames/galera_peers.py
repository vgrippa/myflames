# Copyright 2026 Vinicius Grippa / myflames contributors
# SPDX-License-Identifier: Apache-2.0
"""Read consenting saved Galera peers and the request's active connection.

Each sample uses TargetEvidenceConnection: identity, variables and status
travel in one DELIMITER-framed COM_QUERY, with reconnect disabled. A login
alone cannot bind separate statements through a proxy. This proves the
backend, not a transactional snapshot of status that changes while read.
Only valid gcomm UUIDs map observations onto the supplied report's members.
A hidden UUID can expose a wsrep_off risk, explicitly unproved and never
attributed to a member or used in cross-node comparisons.

Cluster owns all per-node verdicts. Comparisons use distinct proved nodes;
sequence numbers are comparable only within one valid local state history.
No reported name or address authorizes a login or establishes an identity.
For each node, only the first proved route may own member_key. All duplicate
routes leave it unset; their findings link through that route's proved key.

wsrep_provider_options comes from SHOW GLOBAL VARIABLES, whose value can be
cut at 4096 characters (MariaDB sql/sql_show.cc:10525-10530; PXC 8.4
storage/perfschema/pfs_variable.h:183, WSREP_PS_VAR_VALUE_BUFF_SIZE). The
provider parser leaves an unfinished option unknown. A direct
SELECT @@GLOBAL.wsrep_provider_options would avoid that cut on Galera, but
would fail this same packet on ordinary MySQL peers without the variable.
This reader accepts only complete packets and adds no discovery login
(only TargetEvidenceConnection's single detached-WSREP marker retry when
a server rejects tableless SELECT with ERROR 1047 before the marker runs),
so it keeps SHOW's missing-variable behavior and this length limit.
"""
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor

from . import cluster, connection_groups, dbops, galera_recovery, read_cancel, request_secrets
from .connector import ClientAuthPluginError, ConnectorError, unescape_mysql
from .group_members import open_group_member
from .param_compare import BoundedConnection
from .perf_common import Reader, Server, _number, now
from .topology_group import MAX_CONCURRENCY, QUERY_SECONDS, REQUEST_SECONDS, _uuid


SCHEMA_VERSION = 'galera-peers-1.0'
TAG = '/*myflames:cluster*/ '
VARIABLE_NAMES = (
    'performance_schema', 'performance_schema_session_connect_attrs_size',
    'version', 'version_comment', 'server_id', 'server_uuid', 'server_uid', 'hostname', 'port',
    'wsrep_on', 'wsrep_provider', 'wsrep_node_name', 'wsrep_desync', 'pxc_maint_mode',
    'wsrep_cluster_name', 'wsrep_cluster_address', 'wsrep_node_address', 'wsrep_node_incoming_address', 'report_host',
    'datadir', 'wsrep_data_home_dir', 'wsrep_provider_options', 'wsrep_provider_pc_bootstrap',
)
VARIABLES_SQL = 'SHOW GLOBAL VARIABLES WHERE Variable_name IN (%s)' % ', '.join(
    "'%s'" % name for name in VARIABLE_NAMES)
# NO_BACKSLASH_ESCAPES disables LIKE's default escape (mysql-server/sql/
# item_cmpfunc.cc:7039; mariadb-server/sql/sql_yacc.yy:132). Select the prefix
# without escapes; _split_sample retains only the explicit wsrep_ allowlist.
STATUS_SQL = "SHOW GLOBAL STATUS LIKE 'wsrep%'"
READ_SQL = VARIABLES_SQL + '; ' + TAG + STATUS_SQL
_EXTRA_TEXT = (
    'provider_version', 'cluster_state_uuid', 'local_state_uuid',
    'cluster_status', 'gcomm_uuid', 'evs_delayed', 'evs_repl_latency',
)
_EXTRA_NUMBERS = ('flow_control_paused_ns', 'local_cached_downto', 'gmcast_segment')
_LONG_TEXT = ('wsrep_evs_delayed', 'wsrep_evs_repl_latency',
              'wsrep_cluster_address', 'wsrep_incoming_addresses',
              'datadir', 'wsrep_data_home_dir', 'wsrep_provider_options')
_PROVIDER_BYTES = 16 * 1024
_STATUS_NAMES = frozenset('wsrep_' + name for name in (
    'local_state', 'local_state_comment', 'ready', 'connected', 'evs_state',
    'local_recv_queue', 'local_recv_queue_avg', 'local_send_queue', 'local_send_queue_avg',
    'flow_control_paused', 'flow_control_active', 'flow_control_sent', 'flow_control_recv',
    'cert_deps_distance', 'local_cert_failures', 'local_bf_aborts', 'desync_count',
    'last_committed', 'local_index', 'cluster_conf_id', 'cluster_weight', 'cluster_size', 'incoming_addresses',
) + _EXTRA_TEXT + _EXTRA_NUMBERS)
_OBSERVED = ('skipped_active', 'read', 'outside_view', 'unproved_membership', 'duplicate_of', 'unproved')
_SEVERITY = {'problem': 2, 'watch': 1}


class _NoPassword(ValueError):
    """Consent to a saved peer read requires a saved password at login too."""


class _NotReached(ConnectorError):
    """A queued member cannot start without a complete query window."""


class _Mismatch(ValueError):
    """The response cannot establish the requested node's identity."""


class _Unproved(ValueError):
    """No gcomm UUID was available to prove a Galera member."""


class _InvalidIdentity(ValueError):
    """A complete response reported identity fields the binder cannot check."""


class _InvalidRecoveryFacts(ValueError):
    """An answering node supplied an unsupported installation identity."""


def _server_answered(error):
    """A server diagnostic proves a response, even when login was refused.

    The binder keeps the original error in read_failure without chaining
    raw client stderr. Client errors in 2000 through 2999 and unnumbered
    transport failures do not establish an answering server, except the
    handshake failures the client raises only after it has read the server
    greeting: 2007, 2026, 2059, 2061 and 2013 while reading the
    authorization packet (mysql-server sql-common/client.cc:7043 reads the
    initial packet before :7069, :4516-4818, :5693 and :6076 raise them;
    client_authentication.cc:526 raises 2061). A ClientAuthPluginError is a
    reworded 2059 (connector._auth_plugin_error).
    """
    seen = set()
    while isinstance(error, ConnectorError) and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ClientAuthPluginError):
            return True
        code = getattr(error, 'server_error_code', None)
        if type(code) is not int or code <= 0:
            code = dbops.error_code(str(error))
        if code is not None and code > 0:
            if not 2000 <= code <= 2999 or code in (2007, 2026, 2059, 2061):
                return True
            if code == 2013 and 'reading authorization packet' in str(error).lower():
                return True
        error = getattr(error, 'read_failure', None)
    return False


def _text(value, limit=128):
    """Bound every retained server/name string and remove invisible controls."""
    if value is None:
        return None
    out = []
    for character in str(value):
        if unicodedata.category(character) not in ('Cc', 'Cf', 'Cs'):
            out.append(character)
            if len(out) == limit:
                break
    return ''.join(out)


def _seqno(value):
    """Provider sequences are signed int64 positions; -1 means unavailable."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 2 ** 63 - 1 else None
    if not isinstance(value, str) or len(value) > 19 or not re.fullmatch(r'[0-9]+', value):
        return None
    number = int(value)
    return number if number <= 2 ** 63 - 1 else None


def _valid_values(values):
    """Keep original SHOW values for judgment; cleanup must not repair data."""
    return {key: value if isinstance(value, str)
            and len(value) <= (_PROVIDER_BYTES if key == 'wsrep_provider_options'
                               else 4096 if key in _LONG_TEXT else 128)
            and not any(unicodedata.category(c) in ('Cc', 'Cf', 'Cs') for c in value)
            and (key != 'wsrep_provider_options' or len(value.encode('utf-8')) <= _PROVIDER_BYTES)
            else None for key, value in values.items()}


def _recovery_report(variables, status):
    """A local view from this packet, without a separate Cluster read.

    Incoming addresses describe inventory only. Without the membership table
    only this sample's own gcomm UUID is proved; other UUIDs remain unknown.
    Provider options are parsed here and never retained in the report.
    """
    checked = _valid_values(variables)
    checked.pop('wsrep_provider_options', None)
    return cluster.galera_status(Server(checked, {}), _valid_values(status))


def _recovery_facts(variables, report):
    """Only checked paths, provider facts and the bootstrap capability cross here."""
    from .workspace_store import _galera_path
    if (report.get('engine'), report.get('kind')) not in (
            ('mariadb', 'galera'), ('mysql', 'pxc'), ('mysql', 'galera')):
        raise _InvalidRecoveryFacts()
    # Reject oversized explicit paths before sanitation can erase them and
    # make a different provider directory look like an effective fallback.
    for name in ('datadir', 'wsrep_data_home_dir'):
        value = variables.get(name)
        if isinstance(value, str) and len(value) > 4096:
            raise _InvalidRecoveryFacts()
    checked = _valid_values(variables)
    facts = dict(datadir=None, wsrep_data_home_dir=None,
                 provider_facts=galera_recovery.provider_facts(checked.get('wsrep_provider_options')),
                 provider_bootstrap='wsrep_provider_pc_bootstrap' in variables,
                 engine=report.get('engine'), product=report.get('kind'),
                 name=_text(checked.get('wsrep_node_name')), address=None,
                 component_members=[])
    provider_path = facts['provider_facts'].get('base_dir')
    if isinstance(provider_path, str) and len(provider_path) > 4096:
        raise _InvalidRecoveryFacts()
    for name in ('datadir', 'wsrep_data_home_dir'):
        try:
            facts[name] = _galera_path(checked.get(name), name)
        except ValueError:
            pass  # A hostile or unsupported path never becomes a command.
    try:
        facts['provider_facts']['base_dir'] = _galera_path(facts['provider_facts'].get('base_dir'), 'base_dir')
    except ValueError:
        facts['provider_facts']['base_dir'] = None
    for member in report.get('members') or ():
        value = dict(name=_text(member.get('name')), address=_text(member.get('address'), 4096),
                     uuid=_uuid(member.get('uuid')), local=bool(member.get('local')))
        facts['component_members'].append(value)
        if value['local']:
            facts['address'] = value['address']
    return facts


def _recovery_client_hint(conn, report):
    """Choose a local query client without a separate server discovery login.

    The fallback hint describes a trusted installed client, not a guessed
    server version. It is request-local and cannot establish node identity.
    The bound sample still verifies the actual server's engine and version.
    """
    from . import client_tools, connector
    if not hasattr(conn, '_client_selection_hint') or conn._client_selection_hint is not None:
        return
    hint = client_tools._server(dict(engine=(report or {}).get('engine'),
                                    version=(report or {}).get('server_version')))
    if hint is None:
        choices = connector.client_choices()
        discovered = client_tools.discover_choices(choices, names=client_tools.QUERY_DISCOVERY_NAMES)
        keys, errors = client_tools.choice_keys(discovered, choices)
        # A bad explicit choice must not silently fall back to another client.
        if any(errors.values()):
            raise connector.ClientMissingError(next(error for error in errors.values() if error))
        selected = client_tools.first_contact_client(discovered, keys)
        if selected is None:
            raise connector.ClientMissingError()
        hint = dict(engine=selected['engine'], version=selected['version'])
    conn._client_selection_hint = hint


def _current_uuid_view(report, status):
    """Absence needs a complete UUID inventory and an unchanged active view.

    log_view in MariaDB/PXC assigns the view sequence, size and history from
    the same membership event. Incoming addresses alone do not give UUIDs.
    These checks detect drift; the separate reads are not an atomic snapshot.
    """
    status = _valid_values(status)
    members = report.get('members') or ()
    uuids = [_uuid(member.get('uuid')) for member in members]
    component = report.get('cluster') or {}
    metrics = (report.get('galera') or {}).get('metrics') or {}
    size = _seqno(status.get('wsrep_cluster_size'))
    conf_id = _seqno(status.get('wsrep_cluster_conf_id'))
    history = _uuid(status.get('wsrep_cluster_state_uuid'))
    return bool(uuids and all(uuids) and len(set(uuids)) == len(uuids)
                and size == component.get('size') == len(uuids)
                and status.get('wsrep_cluster_status') == component.get('component') == 'Primary'
                and conf_id is not None and conf_id == _seqno(metrics.get('cluster_conf_id'))
                and history and history == _uuid(component.get('uuid')))


def _metrics(status):
    values = cluster._galera_metrics(status)
    values.update((name, status.get('wsrep_' + name)) for name in _EXTRA_TEXT)
    values.update((name, _number(status.get('wsrep_' + name))) for name in _EXTRA_NUMBERS)
    for name in ('last_committed', 'local_cached_downto'):
        values[name] = _seqno(status.get('wsrep_' + name))
    return values


def _entry(profile):
    return dict(profile_id=profile['id'],
                profile_name=_text(profile.get('name') or profile['id']),
                member_key=None, member_name=None, node_uuid=None, duplicate_of=None,
                outcome='failed', message='This saved connection could not be read.',
                state=None, cluster_status=None, last_committed=None, metrics=_metrics({}),
                version=None, provider_version=None, desync=None, read_at=None, behind=None,
                incomplete=[], findings=[], notes=[])


def _label(node):
    name = node.get('member_name') or 'Unproved node'
    return '%s, read through saved connection %s' % (name, node['profile_name'])


def _finding(key, status, title, text, member=None):
    item = dict(id=key, status=status, title=_text(title, 512), text=_text(text, 4096))
    if member:
        item['member'] = _text(member, 4096)
    return item


def _pairs(rows):
    """Reject ambiguous result fields before choosing or sanitizing values."""
    values = {}
    for row in rows:
        if len(row) != 2 or row[0] in values:
            raise _Mismatch()
        values[row[0]] = row[1]
    return values


def _rows(text):
    return [[None if cell == 'NULL' else unescape_mysql(cell) for cell in line.split('\t')]
            for line in text.replace('\r\n', '\n').split('\n') if line]


def _split_sample(values):
    return ({key: value for key, value in values.items() if key in VARIABLE_NAMES},
            {key: value for key, value in values.items() if key in _STATUS_NAMES})


def _agrees(evidence, variables, status):
    # Check original strings, before cleanup could manufacture a match.
    for key in dbops._EVIDENCE_VARIABLES:
        if evidence.get(key) != variables.get(key):
            raise _Mismatch()
    first, second = evidence.get('wsrep_gcomm_uuid'), status.get('wsrep_gcomm_uuid')
    if first != second and (not _uuid(first) or _uuid(first) != _uuid(second)):
        raise _Mismatch()


class _ObservationConnection(BoundedConnection):
    """Retain only a complete response for an explicitly unproved OFF risk.

    The binder refuses hidden gcomm identities. This buffer never overrides
    that refusal: only a successful packet with matching basic MariaDB
    identity can supply unproved observations. Partial/error output is absent.
    """
    def __init__(self, conn, deadline, log_unexpected):
        super(_ObservationConnection, self).__init__(conn, seconds=0)
        self.deadline = deadline
        self.packet = self.output = None
        self.refusal = None
        self.log_unexpected = log_unexpected

    def run(self, sql, extra_flags=None, timeout=None, **kwargs):
        try:
            output = super(_ObservationConnection, self).run(
                sql, extra_flags=extra_flags, timeout=timeout, **kwargs)
        except Exception as exc:
            if isinstance(exc, (_NoPassword, _NotReached)):
                self.refusal = exc
            # The binder intentionally wraps identity errors. Log unexpected
            # client bugs here, before their original traceback is replaced.
            if not isinstance(exc, (ConnectorError, ValueError, OSError)):
                self.log_unexpected()
            raise
        self.packet, self.output = sql, output
        return output


def _unproved_packet(transport):
    """Inspect a rejected, complete packet without promoting it to evidence."""
    if transport.output is None or not transport.packet.startswith('DELIMITER '):
        return None
    marker = re.search(
        r"SELECT '(myflames_evidence_[0-9a-f]{32})'(?:" + re.escape(dbops._DETACHED_WSREP_FROM) + r")?;\n",
        transport.packet)
    if not marker or transport.output.count(marker.group(1)) != 1:
        raise _Mismatch()
    prefix, separator, body = transport.output.partition(marker.group(1) + '\n')
    if not separator or not prefix.endswith('\n'):
        raise _Mismatch()
    evidence = _pairs(_rows(prefix))
    if set(evidence) - set(dbops._EVIDENCE_VARIABLES + dbops._EVIDENCE_STATUS):
        raise _Mismatch()
    variables, status = _split_sample(_pairs(_rows(body)))
    _agrees(evidence, variables, status)
    uuid = status.get('wsrep_gcomm_uuid')
    if uuid:
        if not _uuid(uuid):
            raise _Mismatch()
        return None  # A failed binder with a UUID never supplies a sample.
    # Validate the ordinary MariaDB identity without claiming a Galera UUID.
    # A copied provider/wsrep field would re-enable the binder's gcomm guard.
    if 'server_uuid' in evidence:
        return None
    basic = {key: evidence.get(key) for key in ('server_id', 'hostname', 'port', 'version')}
    try:
        dbops.target_session_guard('mariadb', basic)
    except ValueError:
        raise _InvalidIdentity() from None
    valid_variables, valid_status = _valid_values(variables), _valid_values(status)
    if (cluster._on(valid_variables.get('wsrep_on')) is False and cluster.provider_loaded(valid_variables)
            and (cluster._on(valid_status.get('wsrep_connected')) is True
                 or (_number(valid_status.get('wsrep_cluster_size')) or 0) > 0)):
        return variables, status, False
    raise _Unproved()


def _read_sample(conn, deadline, log_unexpected):
    transport = _ObservationConnection(conn, deadline, log_unexpected)
    bound = dbops.TargetEvidenceConnection(transport)
    try:
        rows = Reader(bound, TAG).rows(READ_SQL, timeout=min(QUERY_SECONDS, deadline - time.monotonic()))
        bound.check()
    except ConnectorError:
        if transport.refusal is not None:
            raise transport.refusal
        sample = _unproved_packet(transport)
        if sample is not None:
            return sample
        if transport.output is not None:
            raise _InvalidIdentity() from None
        raise
    variables, status = _split_sample(_pairs(rows))
    _agrees(bound.variables or {}, variables, status)
    if status.get('wsrep_gcomm_uuid') and not _uuid(status['wsrep_gcomm_uuid']):
        raise _Mismatch()
    from .connection_groups import routing_evidence
    variables['_routing'] = routing_evidence(bound, variables)
    bound.check()
    return variables, status, True


def _fill_sample(entry, variables, status, report, active=False, proved=True, current_view=False):
    # Identity checks always precede sanitation, for both sides of the match.
    uuid = _uuid(status.get('wsrep_gcomm_uuid')) if proved else None
    raw_variables, raw_status = variables, status
    variables, status = _valid_values(variables), _valid_values(status)
    invalid = [key for raw, valid in ((raw_variables, variables), (raw_status, status))
               for key, value in raw.items() if value is not None and valid[key] is None]
    for key in ('wsrep_gcomm_uuid', 'wsrep_cluster_state_uuid', 'wsrep_local_state_uuid'):
        status[key] = _uuid(raw_status.get(key))
    for key in ('wsrep_last_committed', 'wsrep_local_cached_downto'):
        value = _seqno(raw_status.get(key))
        status[key] = str(value) if value is not None else None
    off_connected = (cluster._on(variables.get('wsrep_on')) is False
                     and cluster.provider_loaded(variables)
                     and (cluster._on(status.get('wsrep_connected')) is True
                          or (_number(status.get('wsrep_cluster_size')) or 0) > 0))
    if not cluster.is_galera_node(variables) and not off_connected:
        entry.update(outcome='not_galera', message='This saved connection is not running a connected Galera provider.')
        return
    if proved and not uuid:
        raise _Unproved()
    members = [member for member in report.get('members') or ()
               if uuid and _uuid(member.get('uuid')) == uuid]
    local = lambda member: member.get('local') or member.get('key') == report.get('local')
    member = None
    if not proved:
        outcome = 'unproved'
    elif len(members) > 1:
        raise _Mismatch()
    elif active:
        if len(members) != 1 or not local(members[0]):
            raise _Mismatch()
        member, outcome = members[0], 'skipped_active'
    elif members and local(members[0]):
        # A saved alias of the active UUID is counted once after all reads.
        outcome = 'duplicate_of'
    elif members:
        member, outcome = members[0], 'read'
    else:
        outcome = 'outside_view' if current_view else 'unproved_membership'
    member_key = _text(member.get('key'), 4096) if member else None
    if member and (not member_key or member_key != member.get('key')):
        # A cleaned or shortened address key would point at a different row.
        raise _Mismatch()
    label_member = member or (members[0] if members else {})
    member_name = _text(label_member.get('name'))
    if not member_name:
        # A self-reported name must not impersonate a report member's label.
        reported_name = _text(raw_variables.get('wsrep_node_name')) or 'Unnamed node'
        member_name = _text('node reporting the name %s' % reported_name)
    metrics = _metrics(status)
    # Retain bounded diagnostic text separately from the originals used by
    # Cluster. Invalid numbers stay unavailable, never parsed after cleanup.
    for name in ('local_state_comment', 'evs_state', 'provider_version',
                 'cluster_status', 'evs_delayed', 'evs_repl_latency'):
        key = 'wsrep_' + name
        metrics[name] = _text(raw_status.get(key), 4096 if key in _LONG_TEXT else 128)
    entry.update(outcome=outcome, member_key=member_key,
                 member_name=member_name,
                 node_uuid=uuid, state=metrics['local_state_comment'], cluster_status=metrics['cluster_status'],
                 last_committed=metrics['last_committed'], metrics=metrics, version=_text(raw_variables.get('version')),
                 provider_version=metrics['provider_version'], desync=cluster._on(variables.get('wsrep_desync')),
                 read_at=now())
    label = _label(entry)
    entry['message'] = _text(label + ': read from one backend.', 512)
    if outcome == 'skipped_active':
        entry['message'] = _text(label + ': read through the request\'s active connection.', 512)
    elif outcome == 'unproved':
        entry['message'] = _text(label + ': wsrep_gcomm_uuid is hidden; no report member is identified.', 512)
        entry['notes'].append(entry['message'])
    elif outcome == 'unproved_membership':
        entry['message'] = _text(label + ': membership is unproved; the active report does not establish '
                                'a complete current UUID view. Refresh.', 512)
        entry['notes'].append(entry['message'])
    # Cluster owns the completeness gate and every local state verdict.
    incomplete = cluster.galera_incomplete(status)
    # Optional malformed fields also invalidate judgment, including a
    # supplied flow-control fraction that became unavailable at validation.
    incomplete.extend(key for key in invalid if key not in incomplete)
    entry['incomplete'] = [_text(value) for value in incomplete]
    if incomplete:
        entry['notes'].append(_text('%s: not judged; the sample lacks valid %s.' %
                                    (label, ', '.join(incomplete)), 4096))
        return
    judged = cluster.galera_status(Server(variables, {}), status)
    entry['findings'] = [_finding(f['id'], f['status'], '%s: %s' % (label, f['title']),
                                  '%s: %s' % (label, f['text']), entry['member_key'])
                         for f in judged['findings']]
    if outcome == 'outside_view':
        entry['findings'].append(_finding('outside_view', 'problem', '%s: outside the active view' % label,
            '%s: this distinct Galera UUID is absent from the active node\'s member report; '
            'inspect this node and Refresh before deciding on recovery.' % label))


def _groups(peers):
    groups = {}
    for peer in peers:
        if peer.get('outcome') in _OBSERVED and peer.get('node_uuid') and not peer.get('incomplete'):
            groups.setdefault(peer['node_uuid'], []).append(peer)
    return groups


def _nodes(peers):
    """One conservative representative per proved, complete node."""
    return [max(group, key=lambda node: max([_SEVERITY.get(f['status'], 0)
                                            for f in node['findings']] or [0]))
            for group in _groups(peers).values()]


def _mark_duplicates(peers, active_id, profiles=(), probes=(), linked=()):
    seen = {}
    # Display and publication use the same trusted election. Keep the active
    # preference only for legacy callers without bound observation facts.
    elected = set()
    connection_groups.mark_probe_aliases(probes, profiles, linked=linked)
    for aliases in connection_groups.alias_sets(probes):
        first, _, _ = connection_groups.alias_choice(aliases, profiles, linked=linked)
        elected.add(first['profile_id'])
    for peer in peers:
        if peer['profile_id'] in elected and peer.get('outcome') == 'duplicate_of':
            owner = next((other for other in peers if other.get('node_uuid') == peer.get('node_uuid')
                          and other.get('outcome') == 'skipped_active' and other.get('member_key')), None)
            if owner:
                peer.update(outcome='read', member_key=owner['member_key'])
    ordered = sorted(peers, key=lambda peer: (peer['profile_id'] not in elected,
                                              peer['profile_id'] != active_id))
    for peer in ordered:
        uuid = peer.get('node_uuid')
        if not uuid or peer.get('outcome') not in _OBSERVED:
            continue
        if uuid in seen:
            peer.update(outcome='duplicate_of', duplicate_of=seen[uuid]['profile_id'], member_key=None)
            for finding in peer['findings']:
                if seen[uuid]['member_key']:
                    finding['member'] = seen[uuid]['member_key']
                else:
                    finding.pop('member', None)
            peer['message'] = _text('%s: the same node was also read through saved connection %s.' %
                                   (_label(peer), seen[uuid]['profile_name']), 512)
            if any(probe.get('_alias_ambiguous') and probe['profile_id'] == peer['profile_id'] for probe in probes):
                peer['message'] += ' Ownership is ambiguous; no node identity was saved.'
        elif peer['outcome'] == 'duplicate_of':
            # No alias can borrow the failed active read's proof, including
            # later aliases. A downgraded route must never enter seen.
            peer.update(outcome='unproved', node_uuid=None, member_key=None, duplicate_of=None)
        else:
            seen[uuid] = peer


def peer_findings(report, peers):
    """Pure comparisons of this request's samples, never report-local metrics."""
    findings, per_node = [], {}
    for peer in peers:
        if peer.get('outcome') not in _OBSERVED or peer.get('incomplete'):
            continue
        node_key = ('uuid', peer['node_uuid']) if peer.get('node_uuid') else ('profile', peer['profile_id'])
        for finding in peer.get('findings') or ():
            key = (node_key, finding['id'])
            if key not in per_node or _SEVERITY[finding['status']] > _SEVERITY[per_node[key]['status']]:
                per_node[key] = finding
    findings.extend(dict(value) for value in per_node.values())
    for group in _groups(peers).values():
        signatures = {(node['cluster_status'], node['state'], node['desync'], node['version'],
                       node['provider_version'], node['metrics'].get('ready'), node['metrics'].get('connected'),
                       node['metrics'].get('cluster_state_uuid'), node['metrics'].get('local_state_uuid'))
                      for node in group}
        if len(signatures) > 1:
            labels = ', '.join(_label(node) for node in group)
            findings.append(_finding('observation_conflict', 'watch', '%s: conflicting observations' % labels,
                '%s: saved routes reported different states for the same UUID. The worse observed verdicts '
                'are retained; Refresh.' % labels, group[0]['member_key']))
    groups = _groups(peers)
    nodes = [node for group in groups.values() for node in group]
    primary = [node for node in nodes if node['cluster_status'] == 'Primary']
    histories = [(node['node_uuid'], _uuid(node['metrics'].get('cluster_state_uuid')))
                 for node in primary if _uuid(node['metrics'].get('cluster_state_uuid'))]
    labels = ', '.join(_label(node) for node in primary)
    # An alias with a worse local verdict cannot erase an observed Primary
    # history, but two histories observed only on one UUID are not a split.
    if any(node != other and history != other_history
           for node, history in histories for other, other_history in histories):
        findings.append(_finding('split_component', 'problem', 'Primary nodes report different histories',
            '%s: different non-nil wsrep_cluster_state_uuid values identify different replication histories.' % labels))
    conf_ids = [(node['node_uuid'], node['metrics'].get('cluster_conf_id')) for node in primary
                if node['metrics'].get('cluster_conf_id') is not None]
    if any(node != other and view != other_view
           for node, view in conf_ids for other, other_view in conf_ids):
        findings.append(_finding('view_changed', 'watch', 'Cluster membership changed during the read',
            '%s: wsrep_cluster_conf_id differs; membership changed while the nodes were read. Refresh.' % labels))
    version_details = []
    for field, name in (('version', 'Server'), ('provider_version', 'Galera provider')):
        known = [node for node in nodes if node.get(field)]
        if len({node[field] for node in known}) > 1:
            version_details.append('%s: %s.' % (name, ', '.join('%s (%s)' % (_label(node), node[field]) for node in known)))
    if version_details:
        findings.append(_finding('version_mismatch', 'watch', 'Different versions', ' '.join(version_details)))
    donors = [next(node for node in group if (node.get('state') or '').lower() == 'donor/desynced')
              for group in groups.values()
              if any((node.get('state') or '').lower() == 'donor/desynced' for node in group)]
    if len(donors) >= 2:
        findings.append(_finding('multiple_desynced', 'watch', 'Several nodes are Donor/Desynced',
            '%s: transfers or maintenance can leave these nodes behind; check each operation before taking '
            'another node out of service.' % ', '.join(_label(node) for node in donors)))
    return findings


def _sequence_notes(report, peers):
    """Positions require one local state history and at least two nodes."""
    nodes = _nodes(peers)
    labels = ', '.join(_label(node) for node in nodes) or ', '.join(peer['profile_name'] for peer in peers)
    reason = None
    histories = {node['metrics'].get('local_state_uuid') for node in nodes}
    if not histories or None in histories or len(histories) != 1 or not all(_uuid(value) for value in histories):
        reason = 'the nodes do not share one valid non-nil wsrep_local_state_uuid'
    if any(len({(node['metrics'].get('local_state_uuid'), node['last_committed']) for node in group}) > 1
           for group in _groups(peers).values()):
        reason = 'duplicate routes reported different positions or local state histories'
    values = [node['last_committed'] for node in nodes if _seqno(node['last_committed']) is not None]
    if len(values) < 2:
        reason = 'fewer than two distinct nodes have valid committed positions'
    if reason:
        return [_text('%s: the wsrep_last_committed spread is unavailable because %s.' % (labels, reason), 4096)]
    highest, lowest = max(values), min(values)
    for group in _groups(peers).values():
        for peer in group:
            if _seqno(peer['last_committed']) is not None:
                peer['behind'] = highest - peer['last_committed']
    return [_text('%s: the wsrep_last_committed spread is %d (maximum %d minus minimum %d); '
                  'samples were taken at different times and do not measure a replication delay.' %
                  (labels, highest - lowest, highest, lowest), 4096)]


def read_peers(store, group_name, active_member_profile_id, expected_current,
               expected_generation, report, active_guard, active_conn, recovery=False):
    """Read one bound sample per consenting route; caller owns active_conn.

    ``recovery=True`` permits ``report=None`` and ``active_conn=None``: a
    stopped active node cannot prevent the rest of the inventory being read.
    Without active_conn its saved route is opened once, subject to the same
    saved-password and group consent checks as every other member. Recovery
    rows include checked installation facts and address-only inventory from
    their own packet. They never map a member_key onto an external report.
    """
    from .workspace_store import ENDPOINT_FIELDS, _same_endpoint
    if not recovery and (not isinstance(report, dict) or report.get('available') is False
            or report.get('kind') not in ('galera', 'pxc')):
        raise ValueError('Read an available Galera cluster from the active connection first.')
    if report is None and recovery:
        report = {}
    if not callable(active_guard):
        raise ValueError('A current topology guard is required.')
    group_name, _profiles, members, _active = connection_groups.read_group_members(
        store, group_name, active_member_profile_id, expected_current, expected_generation, read_name='Cluster')
    for profile in members:
        profile_id = profile['id']
        if not profile_id or len(profile_id) > 200 or _text(profile_id, 200) != profile_id:
            raise ValueError('Saved connection IDs must be 1 to 200 characters without controls.')
    route = dict({key: expected_current.get(key) for key in ENDPOINT_FIELDS},
                 profile_id=active_member_profile_id, group_name=group_name)

    def guard():
        read_cancel.check()
        active_guard()
        _current_profiles, current = connection_groups.request_profiles(store, route)
        if current is None or current.get('group_generation') != expected_generation:
            raise connection_groups.ProfileReadError('This saved connection is outside the current topology.')
        return _current_profiles

    passwords, password_lock = [], threading.Lock()

    def retain_password(password):
        if isinstance(password, str) and password:
            request_secrets.capture(password)
            with password_lock:
                passwords.append({'password': password})

    def log_unexpected(redact_captured=False):
        from .ui import _log_unexpected_error
        # Error reporting must never retrieve secrets or acquire new consent.
        # Redact only credentials already captured for authorized logins.
        with password_lock:
            payload = list(passwords)
        exc_info = sys.exc_info()
        if not redact_captured:
            # An opener can fail before yielding its credentials. Its original
            # exception may contain an unknown secret, so omit that traceback.
            error = RuntimeError('The connection failed before its password was available for redaction.')
            exc_info = (RuntimeError, error, None)
        _log_unexpected_error('/api/live/cluster', exc_info, payload)

    guard()
    taken_at, deadline = now(), time.monotonic() + REQUEST_SECONDS
    current_view = False
    pending_identity, pending_lock = {}, threading.Lock()

    def read_one(profile):
        nonlocal current_view
        entry = _entry(profile)
        active = profile['id'] == active_member_profile_id
        reuse_active = active and active_conn is not None
        password = getattr(active_conn, 'password', None) if reuse_active else None
        retain_password(password)

        def log_member_error():
            log_unexpected(redact_captured=password is not None)
        if not reuse_active and not profile.get('remember_password'):
            entry.update(outcome='no_password', message='This saved connection has no saved password.')
            return entry
        observation = None
        consent_guard = guard
        try:
            # This must run before open_group_member retrieves a queued secret.
            guard()
            if deadline - time.monotonic() < QUERY_SECONDS:
                raise _NotReached()
            if reuse_active:
                if recovery:
                    _recovery_client_hint(active_conn, report)
                else:
                    # Reserve an observation only right before a bound read starts;
                    # recovery and skipped members never reserve a slot.
                    observation = connection_groups.begin_read(store, profile).get('_topology_observation')
                variables, status, proved = _read_sample(active_conn, deadline, log_member_error)
                guard()
            else:
                remaining = min(QUERY_SECONDS, deadline - time.monotonic())
                with open_group_member(store, group_name, profile, guard,
                                       {'query_timeout': remaining, 'connect_timeout': remaining},
                                       client_selection_hint=(None if recovery else
                                                              {'engine': report.get('engine'),
                                                               'version': report.get('server_version')})) as opened:
                    conn, options = opened
                    password = options.get('password')
                    retain_password(password)
                    if options.get('password') is None:
                        raise _NoPassword()
                    consent_guard = conn._login_guard

                    def login_guard():
                        consent_guard()
                        current = store.get('profile', profile['id'])
                        if not isinstance(current, dict) or not current.get('remember_password'):
                            raise _NoPassword()
                        remaining = deadline - time.monotonic()
                        if not conn._group_login_started and remaining < QUERY_SECONDS:
                            raise _NotReached()
                        if remaining <= 0:
                            raise ConnectorError('The topology read time budget expired.')

                    conn._login_guard = login_guard
                    login_guard()
                    if recovery:
                        _recovery_client_hint(conn, report)
                    else:
                        observation = connection_groups.begin_read(store, profile).get('_topology_observation')
                    variables, status, proved = _read_sample(conn, deadline, log_member_error)
                    consent_guard()
            routing = variables.pop('_routing', {})
            sample_report = _recovery_report(variables, status) if recovery else report
            _fill_sample(entry, variables, status, sample_report, active=active or recovery, proved=proved,
                         current_view=current_view)
            if recovery and proved and entry['outcome'] == 'skipped_active':
                entry.update(outcome='skipped_active' if active else 'read', member_key=None,
                             recovery=_recovery_facts(variables, sample_report))
                entry['message'] = _text(_label(entry) + ': read from one backend.', 512)
                for finding in entry['findings']:
                    finding.pop('member', None)
            elif active and not recovery:
                current_view = (entry['outcome'] == 'skipped_active' and not entry['incomplete']
                                and _current_uuid_view(report, status))
            if proved and not recovery and not entry['incomplete'] and entry['outcome'] in ('read', 'skipped_active', 'duplicate_of'):
                consent_guard()
                guard()
                valid_variables = _valid_values(variables)
                valid_status = _valid_values(status)
                probe = dict(routing, profile_id=profile['id'],
                    kind='database',
                    cluster_kind=cluster.galera_kind(valid_variables),
                    cluster_name=valid_variables.get('wsrep_cluster_name'),
                    cluster_identity=valid_status.get('wsrep_cluster_state_uuid'),
                    wsrep_node_uuid=valid_status.get('wsrep_gcomm_uuid'),
                    server_uuid=valid_variables.get('server_uuid'),
                    last_state=valid_status.get('wsrep_local_state_comment'),
                    last_role='node',
                )
                with pending_lock:
                    pending_identity[profile['id']] = (probe, observation, consent_guard)
        except _NoPassword:
            entry.update(outcome='no_password', message='This saved connection has no saved password.')
        except _NotReached:
            entry['message'] = 'The time budget did not allow this saved connection to start.'
        except _Mismatch:
            entry.update(outcome='mismatch', message='This saved connection did not prove one valid matching node UUID.')
        except _Unproved:
            entry.update(outcome='unproved', message='This saved connection did not report a node UUID; membership is unproved.')
        except _InvalidIdentity:
            entry.update(outcome='invalid_identity', message='This server reported an identity myflames cannot check safely '
                         '(for example an invalid version or an unusual host name), so nothing from it is shown.')
        except _InvalidRecoveryFacts:
            entry = _entry(profile)
            entry.update(outcome='invalid_identity',
                         message='This server answered, but its install facts could not be used.')
        except Exception as exc:
            if not isinstance(exc, (ConnectorError, ValueError, OSError)):
                log_member_error()
            entry = _entry(profile)
            if _server_answered(exc):
                entry.update(outcome='refused', message='This server answered but refused the read.')
        return entry

    # Read the active route through its own request connection, without looking
    # up its password again. It is the sole local comparison sample.
    active = read_one(_active)
    request_cancel, request_guard = read_cancel.current(), read_cancel.current_guard()
    secret_context = request_secrets.current()

    def read_member(profile):
        with read_cancel.scope(request_cancel, request_guard), request_secrets.scope(secret_context):
            return read_one(profile)

    with ThreadPoolExecutor(max_workers=MAX_CONCURRENCY) as pool:
        read = list(pool.map(read_member, (dict(profile) for profile in members
                                          if profile['id'] != active_member_profile_id)))
    try:
        # A completed peer can lose consent while another worker still runs.
        # Revalidate every retained sample against one fresh non-secret snapshot.
        current_profiles = {profile['id']: profile for profile in guard()}
        by_id = {entry['profile_id']: entry for entry in read}
        by_id[active['profile_id']] = active
        for profile in members:
            current = current_profiles.get(profile['id'])
            if (current is None or current.get('group') != group_name
                    or current.get('group_generation') != profile.get('group_generation')
                    or not _same_endpoint(current, profile)):
                by_id[profile['id']] = _entry(profile)
            elif (profile['id'] != active_member_profile_id or active_conn is None) and not current.get('remember_password'):
                entry = _entry(profile)
                entry.update(outcome='no_password', message='This saved connection has no saved password.')
                by_id[profile['id']] = entry
        peers = [by_id[profile['id']] for profile in members]
        probes = [pending_identity[entry['profile_id']][0] for entry in peers
                  if entry['profile_id'] in pending_identity
                  and entry['outcome'] in ('read', 'skipped_active', 'duplicate_of')
                  and not entry.get('incomplete')]
        _mark_duplicates(peers, active_member_profile_id, members, probes,
                         connection_groups.linked_node_profiles(store))
        if not recovery and pending_identity:
            # Publish only after final consent validation and alias marking so
            # revoked peers, aborted reads and duplicate routes never save identity.
            for profile, entry in zip(members, peers):
                pending = pending_identity.get(profile['id'])
                if (not pending or entry['outcome'] not in ('read', 'skipped_active', 'duplicate_of')
                        or entry.get('incomplete')):
                    continue
                probe, observation, member_guard = pending
                try:
                    guard()
                    member_guard()
                    if profile['id'] != active_member_profile_id or active_conn is None:
                        fresh = store.get('profile', profile['id'])
                        if not isinstance(fresh, dict) or not fresh.get('remember_password'):
                            continue
                except connection_groups.ProfileReadError:
                    guard()
                    continue
                try:
                    connection_groups.publish_identity(store, profile, probe, profiles=members, probes=probes,
                        observation=observation, active=_active,
                        require_password=profile['id'] != active_member_profile_id or active_conn is None)
                except Exception:
                    pass
        notes = [note for peer in peers for note in peer['notes']]
        notes.extend(_sequence_notes(report, peers))
        return dict(schema=SCHEMA_VERSION, read_at=taken_at, peers=peers,
                    findings=peer_findings(report, peers), notes=notes)
    except (ValueError, ConnectorError, OSError):
        raise
    except Exception:
        # Aggregation errors must not escape to a caller's store-backed logger:
        # consent may have changed since these credentials were captured.
        log_unexpected(redact_captured=True)
        raise ConnectorError('The Galera peer read could not be completed.') from None
