# Copyright 2026 Vinicius Grippa / myflames contributors
# SPDX-License-Identifier: Apache-2.0
"""Saved groups authorize reads; topology evidence only suggests membership.

Nothing in this module retrieves credentials or opens a connection.
The decorator scopes every public topology reader, including early returns.
"""
import datetime
import functools
import inspect
import re
import unicodedata


IDENTITY_FIELDS = ('server_uuid', 'gr_group_name', 'cluster_kind', 'cluster_name',
                   'cluster_id', 'clusterset_id', 'clusterset_name', 'wsrep_cluster_uuid', 'wsrep_node_uuid')
CLUSTER_IDENTITY_FIELDS = tuple(key for key in IDENTITY_FIELDS if key != 'server_uuid')
# Exact provider comments already used by remote_cluster_actions; GR states
# match cluster.GR_STATES. Arbitrary server text must never become saved state.
LAST_STATES = frozenset(('Destroyed', 'Joining: State Transfer request failed',
    'Joining: State Transfer failed', 'Initialized', 'Joining: receiving State Transfer',
    'Joining', 'Joined', 'Synced', 'Donor/Desynced', 'Inconsistent',
    'ONLINE', 'RECOVERING', 'OFFLINE', 'ERROR', 'UNREACHABLE'))
LAST_ROLES = frozenset(('node', 'primary', 'secondary', 'proxy', 'cache', 'replica', 'source', 'standalone'))


def _uuid(value):
    """Canonical non-nil UUID, shared by saved identity publishers."""
    return (value.lower() if isinstance(value, str) and
            re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', value)
            and value != '00000000-0000-0000-0000-000000000000' else None)


def identity_from_probe(probe, previous=None):
    """Only this bound probe's own cluster and local state, never peer state.

    A successful kind probe clears incompatible evidence from earlier reads.
    Missing or failed probes cannot establish a kind and publish nothing.
    """
    if probe.get('routed') or probe.get('duplicate_of'):
        return {}
    endpoint_kind = probe.get('kind')
    if probe.get('available') is False or endpoint_kind not in ('database', 'proxysql', 'readyset'):
        return {}
    if endpoint_kind == 'database' and probe.get('cluster_kind') not in (
            'none', 'galera', 'pxc', 'group_replication', 'innodb_cluster'):
        return {'server_uuid': _uuid(probe.get('server_uuid'))} if 'server_uuid' in probe else {}
    identity = dict.fromkeys(CLUSTER_IDENTITY_FIELDS + ('member_role', 'router_hosts',
                                                       'last_state', 'last_role'))
    if endpoint_kind != 'database':
        identity.update(server_uuid=None, source_uuids=None,
                        last_role={'proxysql': 'proxy', 'readyset': 'cache'}[endpoint_kind])
        return identity
    identity['server_uuid'] = _uuid(probe.get('server_uuid'))
    kind = probe.get('cluster_kind')
    cluster_id = _uuid(probe.get('cluster_identity'))
    node_uuid = _uuid(probe.get('wsrep_node_uuid'))
    proved = (cluster_id or node_uuid) if kind in ('galera', 'pxc') else cluster_id
    if kind in ('galera', 'pxc', 'group_replication', 'innodb_cluster') and proved:
        identity.update(cluster_kind=kind, cluster_name=probe.get('cluster_name'),
                        last_state=probe.get('last_state'), last_role=probe.get('last_role'))
        identity['wsrep_cluster_uuid' if kind in ('galera', 'pxc') else 'gr_group_name'] = cluster_id
        if kind in ('galera', 'pxc'):
            identity['wsrep_node_uuid'] = _uuid(probe.get('wsrep_node_uuid'))
        elif identity['last_state'] in ('OFFLINE', 'ERROR'):
            identity['last_role'] = None
        elif identity['last_role'] in ('primary', 'secondary'):
            identity['member_role'] = identity['last_role']
    elif kind == 'none' and 'channels' in probe:
        identity['last_role'] = (probe.get('last_role') if probe.get('last_role') in ('source', 'replica', 'standalone')
                                 else 'replica' if probe.get('channels') else 'standalone')
    if 'channels' in probe:
        identity['source_uuids'] = [_uuid(ch.get('source_uuid')) for ch in probe.get('channels') or ()
                                   if isinstance(ch, dict) and _uuid(ch.get('source_uuid'))] or None
    if kind in ('group_replication', 'innodb_cluster'):
        identity['_probe_metadata_unread'] = True
    return identity


def alias_sets(entries, facts=None):
    """Connected sets of observed server or Galera node UUIDs, never cluster UUIDs."""
    facts = facts or {}
    groups = []
    for entry in entries:
        if entry.get('outcome', 'read') != 'read' or entry.get('available') is False:
            continue
        own = facts.get(entry['profile_id'], entry)
        if own.get('available') is False:
            continue
        keys = {('server', _uuid(entry.get('server_uuid'))),
                ('wsrep', _uuid(own.get('wsrep_node_uuid')))}
        keys = {key for key in keys if key[1]}
        if not keys:
            continue
        overlaps = [group for group in groups if group[0] & keys]
        rows = [entry]
        for group in overlaps:
            keys.update(group[0])
            rows.extend(group[1])
            groups.remove(group)
        groups.append((keys, rows))
    return [rows for _, rows in groups if len(rows) > 1]


def alias_choice(aliases, profiles, facts=None, linked=()):
    """One deterministic election shared by connect, probes and topology views."""
    facts = facts or {}
    stored = {profile['id']: profile for profile in profiles}
    def rank(entry):
        own = facts.get(entry['profile_id'], entry)
        profile = stored.get(entry['profile_id'], entry)
        routed = entry.get('routed', own.get('routed'))
        # Missing Router attributes do not establish a direct node connection.
        # An explicit saved node link outranks that negative routing evidence.
        trust = (1 if routed is True else 0,
                 0 if entry['profile_id'] in linked or profile.get('ssh_host') else 1,
                 0 if routed is False else 1)
        port = own.get('port')
        port_match = isinstance(port, int) and 0 < port < 65536 and (profile.get('port') or 3306) == port
        hosts = {str(host).lower().rstrip('.') for host in
                 (own.get('hostname'), own.get('report_host')) if host}
        host_match = str(profile.get('host') or '').lower().rstrip('.') in hosts
        return trust + (0 if port_match and host_match else 1 if port_match else 2,)

    best_rank = min(map(rank, aliases))
    eligible = [entry for entry in aliases if rank(entry) == best_rank]
    first = min(eligible, key=lambda entry: (stored.get(entry['profile_id'], {}).get('updated_at') or '',
                                             entry['profile_id']))
    # A stable display representative is not proof of identity ownership.
    port = facts.get(first['profile_id'], first).get('port')
    return first, len(eligible) > 1, port


def linked_node_profiles(store):
    """Only current saved SSH node links affect alias preference; no login."""
    linked = set()
    for name in ('remote_access_links', 'galera_node_links'):
        try:
            rows = getattr(store, name)()
            if isinstance(rows, (list, tuple)):
                linked.update(row['profile_id'] for row in rows if isinstance(row, dict)
                              and row.get('profile_id') and row.get('state') == 'linked'
                              and row.get('ssh_connection_id'))
        except Exception:
            pass
    return linked


def mark_probe_aliases(probes, profiles, linked=()):
    # Callers pass request-local copies, never mutable shared cache entries.
    for aliases in alias_sets(probes):
        first, ambiguous, _ = alias_choice(aliases, profiles, linked=linked)
        for probe in aliases:
            if ambiguous:
                probe['_alias_ambiguous'] = True
            if probe is not first:
                probe['duplicate_of'] = first['profile_id']


def routing_evidence(conn, variables=None, reader=None, strict_read=False):
    """Read this bound MySQL session's Router evidence once, never probe a peer.

    Empty or disabled attribute storage is unknown, not proof of a direct route.
    strict_read requires version and MySQL identity before checking attributes,
    and refuses an attempted attribute query that fails.
    """
    from .perf_common import Reader, _number
    from .server_info import product_identity, is_readyset_comment
    from .connector import ConnectorError
    # An explicitly empty fresh read must not fall back to cached identity.
    values = dict((getattr(conn, 'variables', None) if variables is None else variables) or {})
    if (is_readyset_comment(values.get('version_comment') or '') or
            is_readyset_comment((getattr(conn, 'variables', None) or {}).get('version_comment') or '')):
        raise ConnectorError('The member identity changed during the read.')
    identity = product_identity(values.get('version') or '', values.get('version_comment') or '')
    result = dict(hostname=values.get('hostname'), report_host=values.get('report_host'),
                  port=_number(values.get('port')), server_uuid=_uuid(values.get('server_uuid')),
                  routed=None)
    if strict_read and not values.get('version'):
        raise ConnectorError('Could not read MySQL Router evidence. Nothing was sent.')
    if identity['engine'] != 'mysql' or identity['product'] in ('Readyset', 'ProxySQL Admin'):
        return result
    if not values.get('server_uuid'):
        if strict_read:
            raise ConnectorError('Could not read MySQL Router evidence. Nothing was sent.')
        return result
    reader = reader or Reader(conn, "/*myflames:topology*/ ")
    try:
        if str(values.get('performance_schema')).upper() not in ('ON', '1') or _number(values.get('performance_schema_session_connect_attrs_size')) in (None, 0):
            return result
        rows = reader.rows("SELECT COUNT(*), COALESCE(SUM(ATTR_NAME IN ('_client_ip','_client_socket')),0) "
                           "FROM performance_schema.session_account_connect_attrs WHERE PROCESSLIST_ID = CONNECTION_ID()",
                           timeout=2)
        valid_counts = False
        if rows and len(rows[0]) >= 2:
            total, routers = _number(rows[0][0]), _number(rows[0][1])
            if (isinstance(total, int) and total >= 0 and
                    isinstance(routers, int) and 0 <= routers <= total):
                valid_counts = True
                # Readability is separate from a direct-route observation:
                # even an empty session must retain the write-session check.
                result['router_attributes_readable'] = True
                if total:
                    result['routed'] = routers > 0
        if strict_read and not valid_counts:
            raise ConnectorError('Incomplete MySQL Router evidence.')
    except ConnectorError:
        if strict_read:
            raise ConnectorError('Could not read MySQL Router evidence. Nothing was sent.') from None
    return result


def publish_identity(store, profile, probe, *, profiles=(), probes=(), identity=None,
                     observation=None, active=None, require_password=False, refuse_conflicts=False):
    """The sole publication gate for a successful bound observation.

    Cached peers participate in election, never publication. No query or login
    occurs here. Storage rechecks both consent snapshots atomically. Return
    whether node identity reached storage; required reads also verify the row.
    Reviews may request atomic conflict refusal, which propagates to their UI.
    """
    from .workspace_store import TopologyIdentityConflict
    if (not probe or probe.get('available') is False or
            probe.get('outcome', 'read') not in ('read', 'skipped_active', 'duplicate_of') or
            observation is None or observation is False):
        return False
    candidates = list(probes)
    if not any(item is probe for item in candidates):
        candidates.append(probe)
    mark_probe_aliases(candidates, profiles, linked=linked_node_profiles(store))
    kwargs = dict(expected=profile, observation=observation, active=active,
                  require_password=require_password)
    if refuse_conflicts:
        kwargs['refuse_conflicts'] = True
    try:
        if probe.get('routed') is True:
            store.invalidate_topology_identity(profile['id'], **kwargs)
        elif probe.get('_alias_ambiguous'):
            return False
        elif probe.get('duplicate_of'):
            store.invalidate_topology_identity(profile['id'], **kwargs)
        else:
            candidate = identity if identity is not None else identity_from_probe(probe)
            if candidate:
                store.record_topology_identity(profile['id'], candidate, **kwargs)
                return True
    except TopologyIdentityConflict:
        if refuse_conflicts:
            raise
    except Exception:
        # Optional stored evidence must never fail the user's status read.
        pass
    return False


GROUP_MAX_LEN = 80
GROUP_MAX_MEMBERS = 16
#: SSH connections drawn with a topology; never read when it opens.
GROUP_MAX_SSH_MEMBERS = 16

#: Strictness order of connection types for a group's effective safety:
#: production first, then staging, development, local; anything else is unset.
_TYPE_STRICTNESS = {'production': 4, 'staging': 3, 'development': 2, 'local': 1}


def strictest_type(types):
    """The strictest connection type in *types*; None when every value is unset."""
    best, best_rank = None, 0
    for value in types or ():
        rank = _TYPE_STRICTNESS.get(value, 0) if isinstance(value, str) else 0
        if rank > best_rank:
            best, best_rank = value, rank
    return best


def group_effective_safety(profiles, group_name):
    """The strictest connection type across the current members of *group_name*.

    Read-only stays each member's own flag; only the environment type is
    shared. Member names and endpoints always come from the store record,
    never from topology evidence.
    """
    return strictest_type(profile.get('type') for profile in profiles or ()
                          if isinstance(profile, dict) and (profile.get('group') or '') == group_name)


def group_primary(members):
    """The member the stored topology identity marks primary or source, or None.

    A member is a replication source when another member's recorded identity
    lists its server UUID as a source. Topology labels never decide this and
    never rename a member.
    """
    members = [m for m in members or () if isinstance(m, dict)]
    sources = set()
    for profile in members:
        identity = profile.get('topology_identity') or {}
        sources.update(identity.get('source_uuids') or ())
    for profile in members:
        uuid = (profile.get('topology_identity') or {}).get('server_uuid')
        if uuid and uuid in sources:
            return profile
    return None


class ProfileReadError(ValueError):
    """An app-built refusal, safe to show without copying database/client text."""


class ProfileStoreUnavailable(ProfileReadError):
    """The saved connections could not be read just now: a transient refusal,
    not a change of group consent (request_profiles strict mode)."""


def validate_group(value):
    if not isinstance(value, str):
        raise ValueError('A topology name must be text without control characters.')
    # The length comes first so a huge name costs no per-character work.
    if len(value) > 200:
        raise ValueError('A topology name must have at most 80 characters.')
    if any(unicodedata.category(c) in ('Cc', 'Cf', 'Cs') for c in value):
        raise ValueError('A topology name must be text without control characters.')
    value = value.strip()
    if len(value) > GROUP_MAX_LEN:
        raise ValueError('A topology name must have at most 80 characters.')
    return value


def list_groups(profiles, preferred_order=None):
    """Distinct non-empty topologies across *profiles*, ordered by name."""
    by_name = {}
    for profile in profiles or ():
        if not isinstance(profile, dict) or not isinstance(profile.get('id'), str):
            continue
        group = (profile.get('group') or '').strip()
        if not group:
            continue
        by_name.setdefault(group, []).append(profile)
    groups = []
    for name in sorted(by_name, key=lambda g: (g.lower(), g)):
        group_profiles = by_name[name]
        order = (preferred_order or {}).get(name)
        if order:
            rank = {pid: idx for idx, pid in enumerate(order)}
            group_profiles = sorted(group_profiles, key=lambda p: rank.get(p['id'], len(rank)))
        ctype = 'production' if any(p.get('type') != 'development' for p in group_profiles) else 'development'
        groups.append({
            'name': name,
            'profile_ids': [p['id'] for p in group_profiles],
            'count': len(group_profiles),
            'type': ctype,
            'read_only': all(bool(p.get('read_only')) for p in group_profiles),
        })
    return groups


def current_profile(profiles, profile_id, current=None):
    if not profile_id:
        return None
    if isinstance(current, dict) and current.get('id') == profile_id:
        return current
    return next((p for p in profiles or () if isinstance(p, dict) and p.get('id') == profile_id), None)


def members(profiles, current):
    group = (current or {}).get('group')
    if not isinstance(group, str) or not group.strip():
        return []
    return [p for p in profiles or () if isinstance(p, dict) and p.get('id')
            and p.get('id') != current.get('id') and p.get('group') == group]


def read_group_members(store, group_name, active_member_profile_id,
                       expected_current, expected_generation, read_name='topology'):
    """Validate a whole-group read against the endpoint's consent snapshot.

    This only reads saved profiles. Callers still use ``open_group_member``
    and an active-member guard to recheck consent at every client login.
    Keep Topology's existing refusals; another reader may name its read.
    """
    from .workspace_store import _same_endpoint
    group_name = validate_group(group_name)
    profiles = [p for p in store.list('profile') if isinstance(p, dict) and isinstance(p.get('id'), str)]
    members = [p for p in profiles if group_name and p.get('group') == group_name]
    active = next((p for p in members if p['id'] == active_member_profile_id), None)
    if (active is None or not isinstance(expected_current, dict) or
            not isinstance(expected_generation, str) or not expected_generation or
            not _same_endpoint(active, expected_current) or
            any(p.get('group_generation') != expected_generation for p in members)):
        raise ValueError('This saved connection is outside the current topology.')
    if len(members) > GROUP_MAX_MEMBERS:
        raise ValueError('A %s read supports at most 16 saved topology members.' % read_name)
    return group_name, profiles, members, active


def safe_problem(exc):
    """Never copy a client error: it can contain SQL, credentials or server text."""
    text = str(exc).lower()
    match = re.search(r'(?:after|timeout(?: of)?)\s*(\d+(?:\.\d+)?)\s*s', text)
    if 'timed out' in text or 'timeout' in text:
        return 'timed out after %s s.' % match.group(1) if match else 'timed out.'
    if 'denied' in text or '1045' in text:
        return 'access was denied.'
    if 'budget' in text or 'limit' in text or 'this read' in text or re.search(r'more than \d+ saved connections', text):
        return 'the read budget was reached.'
    if 'password' in text:
        return 'the saved password was unavailable.'
    if ('group' in text or 'consent' in text or 'outside the current topology' in text
            or 'the topology changed' in text or 'confirm this topology' in text):
        return 'topology membership changed; refresh and try again.'
    return 'the connection could not be read.'


def probe_note(profile, exc):
    return 'Saved connection %s in topology %s could not be read: %s' % (
        profile.get('name') or profile.get('id') or 'unnamed', profile.get('group') or '', safe_problem(exc))


def record_read(opener, profile, outcome, message='', identity=None):
    scope = getattr(opener, 'group_scope', None)
    if scope is not None:
        scope.record(profile, outcome, message, identity)


class _ProfileRead(dict):
    """Public read outcome with private evidence from this profile's probe.

    Attributes are deliberately outside the JSON report. In particular, a
    reported peer UUID or an address suggestion cannot supply this evidence.
    """
    def __init__(self, profile):
        super(_ProfileRead, self).__init__(id=profile['id'], name=profile.get('name') or profile['id'],
                                           type=profile.get('type') or 'production')
        self.profile = dict(profile)
        self.identity = {}
        self.alias_probe = None


class GroupScope(object):
    """A request-local consent snapshot, shared by source and tier discovery."""
    def __init__(self, profiles, current):
        self.current = current
        self.profiles = members(profiles, current)
        self.read = []
        self.attempted = set()

    def record(self, profile, outcome, message='', identity=None):
        if profile.get('id') not in {p['id'] for p in self.profiles}:
            return
        item = next((r for r in self.read if r['id'] == profile['id']), None)
        if item is None:
            item = _ProfileRead(profile)
            self.read.append(item)
        if outcome == 'read' and identity:
            item.identity.update(identity)
            item.alias_probe = identity.get('_topology_probe') or identity.get('_alias_probe') or item.alias_probe
        if item.get('outcome') == 'read':
            return
        item.update(outcome=outcome, message=message)

    def opener(self, original):
        if original is None or not self.profiles:
            return None
        allowed = {p['id']: p for p in self.profiles}
        consent = getattr(original, 'consent', None)

        def check(profile):
            prof = {'id': profile} if isinstance(profile, str) else profile
            if not isinstance(prof, dict) or prof.get('id') not in allowed or (
                    'group' in prof and prof.get('group') != self.current.get('group')):
                raise ProfileReadError('This saved connection is outside the current topology.')
            if callable(consent):
                consent(profile)

        def attach_guard(conn, profile):
            guard = getattr(conn, '_login_guard', None)
            if callable(guard):
                def login_guard():
                    check(profile)
                    guard()
                conn._login_guard = login_guard
            return conn

        def open_profile(profile):
            check(profile)
            self.attempted.add(profile['id'] if isinstance(profile, dict) else profile)
            return attach_guard(original(profile), profile)
        prepare = getattr(original, 'prepare', None)
        if callable(prepare):
            def prepared(profile):
                check(profile)
                fingerprint, connect = prepare(profile)
                def guarded():
                    check(profile)
                    self.attempted.add(profile['id'] if isinstance(profile, dict) else profile)
                    return attach_guard(connect(), profile)
                return fingerprint, guarded
            open_profile.prepare = prepared
        open_profile.check = check
        open_profile.consent = check
        open_profile.group_scope = self
        open_profile.current_profile = self.current
        return open_profile


def grouped_read(function):
    """Scope profiles before any reader code; attach the same report on all returns.

    ``current_profile`` supplies the trusted store snapshot when the caller has
    already removed the current connection from its candidate list.
    """
    signature = inspect.signature(function)

    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        explicit_current = kwargs.pop('current_profile', None)
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        values = bound.arguments
        # The replication reader has identity evidence that is not a public
        # report field. Callers may retain this sink for finish_read().
        identity = values.get('_identity')
        if '_identity' in values and identity is None:
            identity = values['_identity'] = {}
        profiles = values.get('profiles') or ()
        opener = values.get('open_profile')
        parent = getattr(opener, 'group_scope', None)
        pid = values.get('current_profile_id')
        current = current_profile(profiles, pid, explicit_current or getattr(opener, 'current_profile', None))
        if current and identity is not None and '_topology_observation' not in identity:
            # Callers without a store-issued token still retain the read's
            # start order, just like saved-peer probes. Never re-date it when
            # finish_read publishes the result.
            from .workspace_store import _topology_probe_observation
            identity['_topology_observation'] = _topology_probe_observation(current)
        scope = parent or GroupScope(profiles, current)
        if 'profiles' in values:
            values['profiles'] = members(profiles, scope.current)
        if 'open_profile' in values:
            values['open_profile'] = opener if parent else scope.opener(opener)
        report = function(*bound.args, **bound.kwargs)
        if isinstance(report, dict):
            # Cluster metadata helpers collect this ID while assembling the
            # report. Remove it at the reader boundary, including early returns.
            cluster_set = report.get('clusterset') or {}
            cluster_set_id = cluster_set.pop('id', None)
            if cluster_set_id and identity is not None:
                identity['clusterset_id'] = cluster_set_id
            report['connection_group'] = describe(report, profiles, scope.current, scope.read,
                values.get('reached_host') or values.get('replica_host'), identity=identity)
        return report
    return wrapped


def identity_from_report(report, extra=None):
    """Extract this connection's identity; None clears a field inspected here.

    A proxy can expose its backend's UUID. It must never become the proxy
    profile's identity, including when an auxiliary query supplied it.
    """
    if report.get('available') is False:
        return {}
    kind = report.get('kind') or report.get('cluster_kind')
    if kind in ('galera', 'pxc') and getattr(report, '_galera_bound', False) is not True:
        # A mixed-node report cannot supply persisted identity, even when an
        # auxiliary read supplied additional fields from the same route.
        return {}
    server = report.get('server') or {}
    products = (report.get('server_product'), report.get('flavor'),
                server.get('product'), server.get('flavor'))
    if (report.get('is_proxysql') or report.get('is_readyset') or report.get('readyset_hint') or
            any(isinstance(value, str) and value.lower() in ('proxysql', 'proxysql admin', 'readyset')
                for value in products)):
        return {}
    cluster = report.get('cluster') or {}
    metadata = report.get('metadata') or {}
    cs = report.get('clusterset') or {}
    cluster_read = report.get('schema_version') in ('cluster-1.0', 'cluster-1.1') or kind in (
        'none', 'group_replication', 'innodb_cluster', 'galera', 'pxc')
    identity = dict.fromkeys(CLUSTER_IDENTITY_FIELDS) if cluster_read else {}
    uuid = server.get('server_uuid') or report.get('server_uuid')
    if uuid:
        identity['server_uuid'] = _uuid(uuid)
    if cluster_read:
        identity.update(cluster_kind=kind if kind and kind != 'none' else None,
                        cluster_name=cluster.get('name'), cluster_id=metadata.get('cluster_id'),
                        clusterset_id=cs.get('id'), clusterset_name=cs.get('name'),
                        member_role=None, router_hosts=None, last_state=None, last_role='standalone' if kind == 'none' else None)
    if kind in ('group_replication', 'innodb_cluster') and metadata.get('local_copy') != 'read_replica':
        identity['gr_group_name'] = _uuid(cluster.get('uuid'))
        group_members = [m for m in report.get('members') or () if isinstance(m, dict)]
        local = next((m for m in group_members if m.get('local') is True), None)
        if local is None and uuid:
            local = next((m for m in group_members if _uuid(m.get('uuid')) == _uuid(uuid)), None)
        identity['last_state'] = (local or {}).get('state')
        role = (local or {}).get('role')
        if identity['last_state'] not in ('OFFLINE', 'ERROR') and isinstance(role, str) and role.lower() in ('primary', 'secondary'):
            identity['member_role'] = role.lower()
            identity['last_role'] = role.lower()
    if kind in ('galera', 'pxc'):
        identity['last_state'] = ((report.get('galera') or {}).get('metrics') or {}).get('local_state_comment')
        identity['last_role'] = 'node'
        identity['wsrep_cluster_uuid'] = _uuid(cluster.get('uuid'))
        identity['wsrep_node_uuid'] = _uuid((report.get('galera') or {}).get('gcomm_uuid'))
    for key in IDENTITY_FIELDS:
        if (extra or {}).get(key):
            identity[key] = (_uuid(extra[key]) if key in ('server_uuid', 'gr_group_name', 'wsrep_cluster_uuid', 'wsrep_node_uuid') else extra[key])
    # Keep absent Cluster fields as explicit clears. Other views leave them
    # out so, for example, a Replication read preserves verified GR evidence.
    if metadata.get('local_copy') == 'read_replica':
        identity['gr_group_name'] = None
    sources = [_uuid(ch.get('source', {}).get('uuid')) for ch in report.get('channels') or ()
               if _uuid(ch.get('source', {}).get('uuid'))]
    if 'channels' in report:
        identity['source_uuids'] = sources
    if kind == 'innodb_cluster' and isinstance(report.get('routers'), list):
        # Router hosts as the cluster metadata names them (v2_routers.address);
        # the Connections area labels an SSH member on one of them a Router host.
        identity['router_hosts'] = list(dict.fromkeys(
            row['address'] for row in report['routers']
            if isinstance(row, dict) and isinstance(row.get('address'), str) and row['address']))
    if extra and 'source_uuids' in extra:
        identity['source_uuids'] = [value for raw in extra['source_uuids'] or ()
                                    for value in (_uuid(raw),) if value]
    if kind in ('galera', 'pxc', 'group_replication', 'innodb_cluster'):
        proved = (identity.get('wsrep_cluster_uuid') or identity.get('wsrep_node_uuid')
                  if kind in ('galera', 'pxc') else _uuid(cluster.get('uuid')))
        if not proved:
            for key in CLUSTER_IDENTITY_FIELDS + ('member_role', 'router_hosts', 'last_state', 'last_role'):
                identity[key] = None
    if identity:
        identity['recorded_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return identity


def _addresses(report):
    """Only addresses named by the open server, not addresses from probed peers."""
    from .endpoints import split_host_port
    rows = list(report.get('members') or ()) + list(report.get('routers') or ())
    rows += list((report.get('metadata') or {}).get('instances') or ())
    rows += [ch.get('source') or {} for ch in report.get('channels') or ()]
    rows += list(report.get('replicas') or ()) + list(report.get('servers') or ())
    rows += list(report.get('upstreams') or ())
    for cluster in (report.get('clusterset') or {}).get('clusters') or ():
        rows += list(cluster.get('instances') or ())
    addresses = []
    for row in rows:
        host, port = row.get('host') or row.get('hostname'), row.get('port')
        if not host:
            host, port = split_host_port(row.get('endpoint') or row.get('address'), 3306)
        if host and port:
            addresses.append((host, port))
        # Router metadata exposes its SQL listeners separately.
        for port in (row.get('ports') or {}).values():
            if host and port:
                addresses.append((host, port))
        for key in ('rw_port', 'ro_port', 'rw_split_port'):
            if host and row.get(key):
                addresses.append((host, row[key]))
    return addresses


def suggested_name(report, current=None):
    cluster = report.get('cluster') or {}
    if report.get('kind') == 'innodb_cluster' and cluster.get('name'):
        name = cluster['name']
    elif (report.get('clusterset') or {}).get('name'):
        name = report['clusterset']['name']
    elif report.get('kind') in ('galera', 'pxc') and cluster.get('name'):
        name = cluster['name']
    elif any(ch.get('source', {}).get('host') for ch in report.get('channels') or ()):
        name = next(ch['source']['host'] for ch in report['channels'] if ch.get('source', {}).get('host')) + ' replication'
    elif report.get('is_proxysql') or report.get('is_readyset'):
        name = (current or {}).get('name') or ''
    else:
        name = ''
    return ''.join(c for c in name if unicodedata.category(c) not in ('Cc', 'Cf', 'Cs')).strip()[:80]


def describe(report, profiles=(), current=None, reads=(), observer_host=None, identity=None):
    from .endpoints import _endpoint_matches_profile, format_endpoint, split_host_port
    identity = identity_from_report(report, identity)
    name = (current or {}).get('group') or ''
    suggestions, joins = [], []
    equalities = [('gr_group_name', 'same_group_replication_group', 'Same Group Replication group'),
                  ('cluster_id', 'same_innodb_cluster', 'Same InnoDB Cluster'),
                  ('clusterset_id', 'same_clusterset', 'Same InnoDB ClusterSet'),
                  ('wsrep_cluster_uuid', 'same_galera_cluster', 'Same Galera cluster')]
    addresses = _addresses(report)
    for profile in profiles or ():
        if profile.get('id') == (current or {}).get('id') or (name and profile.get('group') == name):
            continue
        other = profile.get('topology_identity') or {}
        match = None
        for rank, (key, evidence, label) in enumerate(equalities):
            if identity.get(key) and identity[key] == other.get(key):
                match = (rank, evidence, '%s (%s).' % (label, identity[key]))
                break
        if match is None and other.get('server_uuid') and other['server_uuid'] in identity.get('source_uuids', ()):
            match = (4, 'replication_source', 'This saved connection is a replication source of this server.')
        if match is None and identity.get('server_uuid') and identity['server_uuid'] in other.get('source_uuids', ()):
            match = (5, 'replica_of_this_server', 'This saved connection replicates from this server.')
        if match is None and identity.get('server_uuid') and identity['server_uuid'] == other.get('server_uuid'):
            match = (6, 'same_server', 'Both saved connections reach the same server.')
        endpoint = dict(profile_host=profile.get('host'), profile_port=profile.get('port') or 3306,
                        ssh_host=profile.get('ssh_host'))
        if match is None:
            for host, port in addresses:
                if _endpoint_matches_profile(host, port, endpoint, observer_host):
                    match = (7, 'address_named_by_this_server', 'Its address %s was reported by this server.' % format_endpoint(host, port))
                    break
        if match is None:
            for client in (report.get('topology_tiers') or {}).get('live_footprint', {}).get('clients') or ():
                program = client.get('program', '').lower()
                label = (profile.get('name') or '').lower()
                if not (('proxysql' in program and ('proxy' in label or profile.get('port') in (6032, 6033))) or
                        ('readyset' in program and ('readyset' in label or profile.get('port') in (3307, 6036)))):
                    continue
                host, unused_port = split_host_port(client.get('host'), None)
                if _endpoint_matches_profile(host, endpoint['profile_port'], endpoint, observer_host):
                    match = (7, 'address_named_by_this_server', 'A %s client connected from this saved connection\'s host.' % client['program'])
                    break
        if match is None:
            continue
        rank, evidence, evidence_text = match
        suggestions.append((rank, {'id': profile['id'], 'name': profile.get('name') or profile['id'],
            'type': profile.get('type') or 'production', 'address': format_endpoint(profile.get('host') or '127.0.0.1', profile.get('port') or 3306),
            'group': profile.get('group') or '', 'evidence': evidence, 'evidence_text': evidence_text}))
    suggestions.sort(key=lambda pair: pair[0])
    for _, item in suggestions:
        if item['group'] and item['group'] != name and not any(j['group'] == item['group'] for j in joins):
            joins.append({k: item[k] for k in ('group', 'evidence', 'evidence_text')})
    return {'name': name, 'read': list(reads) if name else [], 'suggestions': [s for _, s in suggestions],
            'join': joins, 'suggested_name': suggested_name(report, current)}


def request_profiles(store, connection, strict=False):
    """An edited endpoint cannot borrow a saved connection's group consent.

    With *strict* (per-login consent checks), a store that cannot be read
    raises ProfileStoreUnavailable instead of reading as "no saved
    connection", so a caller can tell a transient read failure from lost
    consent; both still send nothing.
    """
    from .workspace_store import _same_endpoint
    try:
        profiles = store.list('profile')
    except Exception:
        if strict:
            raise ProfileStoreUnavailable(
                'The saved connections could not be read to confirm this topology just now; '
                'nothing was sent.') from None
        return [], None
    try:
        # Also fail closed for an incomplete store adapter. Never infer consent
        # from a request profile ID or an unconfigured mock's return value.
        if not isinstance(profiles, (list, tuple)):
            return [], None
        profiles = [p for p in profiles if isinstance(p, dict) and isinstance(p.get('id'), str)]
        current = current_profile(profiles, (connection or {}).get('profile_id'))
        if current and not _same_endpoint(connection, current):
            current = None
        if current and isinstance(connection, dict) and connection.get('group_name') is not None:
            group_name = validate_group(connection.get('group_name'))
            if not group_name or current.get('group') != group_name:
                current = None
        return profiles, current
    except Exception:
        # Optional saved topology evidence must never fail the open-server read.
        return [], None


def begin_read(store, current):
    """Private identity sink with an observation reserved before the first read.

    Saving optional topology evidence may fail without preventing a status
    read. An invalid token then prevents a later save from acquiring a newer
    timestamp for evidence that was actually collected earlier.
    """
    if not current:
        return {}
    try:
        observation = store.begin_topology_observation()
    except Exception:
        observation = False
    return {'_topology_observation': observation}


def finish_read(store, report, connection, profiles, current, identity=None):
    """Persist direct observations only; suggestions never cause a login."""
    from .endpoints import reached_host
    reads = (report.get('connection_group') or {}).get('read') or []
    report['connection_group'] = describe(report, profiles, current, reads,
                                          reached_host(connection), identity=identity)
    if current:
        fresh_profiles, fresh_current = request_profiles(store, connection)
        if (not fresh_current or fresh_current.get('group') != current.get('group') or
                fresh_current.get('group_generation') != current.get('group_generation')):
            return report
        own_identity = identity_from_report(report, identity)
        server = report.get('server') or {}
        own_probe = dict((identity or {}).get('_topology_probe') or {}, profile_id=current['id'])
        for key in ('server_uuid', 'wsrep_node_uuid'):
            own_probe.setdefault(key, own_identity.get(key))
        for key in ('hostname', 'report_host', 'port'):
            own_probe.setdefault(key, server.get(key))
        own_probe['available'] = own_probe.get('available') is not False and report.get('available') is not False and bool(own_identity)
        probe_reads = [read for read in reads if isinstance(read, _ProfileRead) and read.alias_probe]
        probes = ([own_probe] if own_probe['available'] else []) + [read.alias_probe for read in probe_reads]
        publish_identity(store, current, own_probe, profiles=profiles, probes=probes,
                         identity=own_identity, observation=(identity or {}).get('_topology_observation'),
                         active=current)
        for read in probe_reads:
            # Cache hits retain election evidence but have no publishable token.
            if not read.identity.get('_topology_probe'):
                continue
            publish_identity(store, read.profile, read.alias_probe, profiles=profiles, probes=probes,
                             observation=read.identity.get('_topology_observation'), active=current,
                             require_password=True)
    return report
