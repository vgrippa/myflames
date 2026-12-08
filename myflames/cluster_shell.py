# Copyright 2026 Vinicius Grippa / myflames contributors
# SPDX-License-Identifier: Apache-2.0
"""MySQL Shell (``mysqlsh``) as the send half of the InnoDB Cluster and
InnoDB ClusterSet changes the Cluster place offers (cluster.py, "reviewed
actions"; reviewed_writes.execute does the rest).

Some changes are AdminAPI operations, not one statement: MySQL Shell's
``Cluster.switch_to_multi_primary_mode`` runs the Group Replication UDF and then
sets auto_increment on every member and the metadata's primary mode
(Sh/modules/adminapi/cluster/switch_to_multi_primary_mode.cc:50-91);
``Cluster.rejoin_instance`` recreates the recovery account and may clone
(Sh/modules/adminapi/cluster/rejoin_instance.cc); the ClusterSet operations
move the ``clusterset_replication`` channels between clusters
(Sh/modules/adminapi/cluster_set/cluster_set_impl.cc). myflames does not
re-implement them: it runs MySQL Shell.

:class:`ShellWriter` takes the place of a connection's ``run_write`` for one
send. myflames runs the MySQL Shell scripts it builds in Python mode: the
reviewed statements are AdminAPI calls in Python, one per line, sent on
standard input to ``mysqlsh --py`` (batch mode stops at the first exception).
The first Python line checks the reviewed server UUID through
``session.run_sql``, then the identity of the returned AdminAPI object through
its extended status, and ends by printing the fixed prefix
``MYFLAMES_GUARD_OK:`` followed by a per-run value from the child environment
(``MYFLAMES_SHELL_GUARD_OK``, generated with ``secrets.token_hex(16)`` and
never placed in the script or argv) to stdout and flushing. The action reuses
that checked object. ``ShellWriter`` refuses before spawn any script that does
not start with the acknowledging guard (``guard_sent`` unset) and enforces
``--py`` through ``lifecycle._require_shell_python_mode``. "Nothing was sent"
is proven only when the Shell process exited by itself with a nonzero code and
neither the per-run value nor the ``MYFLAMES_GUARD_OK:`` prefix appeared in
complete stdout: a mismatch or guard failure then raises ``Refusal`` with
``guard_sent = True``, and an initial connection error reports
``not_connected``. An exit 0 without the per-run value, or the
``MYFLAMES_GUARD_OK:`` prefix without the right value, is ``unknown`` with
verification reads. Once the per-run value appears in stdout, every Cluster
and ClusterSet action failure is ``unknown``, or ``partial`` when the
verification read shows a visible change, regardless of stderr wording or a
coded MySQL Shell exception. An unchanged visible snapshot cannot prove that
none of the AdminAPI operation's steps ran.
Signals, timeouts, stream overflow, workspace shutdown and truncation never
count as proof that nothing was sent. The account comes from a 0600 option file on argv, as for every other
tool myflames runs (lifecycle._credentials): never a URI, an environment
variable or the command line. The Shell runs with an empty temporary HOME and
MYSQLSH_USER_CONFIG_HOME, so no user startup script or saved credential takes
part.

Errors are reported in the shape reviewed_writes reads (``ERROR <n> at line
<l>: <message>``):

* the Shell could not connect or log in before the guard value appeared: the
  MySQL error number without a line, so the send is "failed: nothing was sent";
* an exception from a statement: MySQL Shell's own prefix number
  (``mysqlsh.Error: Shell Error (n):``) or the server's prefix number
  (``mysqlsh.DBError: MySQL Error (n):``), else 0 (an uncoded exception), at
  the top-level traceback's line. The Cluster place then reads the cluster
  again (verify_on_error) and reports "partial" when anything it can see
  changed, otherwise "unknown", because an AdminAPI operation can fail after
  some of its steps ran;
* a time limit, signal, overflow or a Shell that ended without an exception: no
  number, so the outcome is unknown.
"""
import contextlib
import json
import math
import os
import re
import secrets
import subprocess
import tempfile

from .connector import ConnectorError

#: Errors MySQL Shell prints when it cannot open its first session: nothing ran.
#: (2006 and 2013, a lost connection, are left out: a session may have run.)
CONNECT_ERRORS = (1044, 1045, 1130, 2002, 2003, 2005, 2026, 2059, 2061)
_PY_TRACEBACK = re.compile(r"Traceback \(most recent call last\):\r?")
_PY_STDIN_FRAME = re.compile(r'  File "<string>", line ([0-9]{1,10}), in <module>\r?')
_PY_SYNTAX_FRAME = re.compile(r'  File "<string>", line ([0-9]{1,10})\r?')
_PY_ANY_FRAME = re.compile(r'  File "[^\r\n]+", line [0-9]{1,10}, in [^\r\n]+\r?')
_PY_FRAME_DETAIL = re.compile(r'(?:    [^\r\n]*|  \[Previous line repeated [0-9]{1,10} more times\])\r?')
_PY_SYNTAX_EXC = re.compile(r"(?:SyntaxError|IndentationError|TabError)(?::|\r?\Z)")
_PY_EXC_LINE = re.compile(r"(?:[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)|SystemExit|KeyboardInterrupt)(?::|\Z)")
_PY_SHELL_TYPED = re.compile(r"^mysqlsh\.Error: Shell Error \((\d{1,10})\):")
_PY_MYSQL_TYPED = re.compile(r"^mysqlsh\.DBError: MySQL Error \((\d{1,10})\):")
_BARE_MYSQL_PREFIX = re.compile(r"^(?:ERROR:\s*)?MySQL Error (\d{1,10})(?:\s+\([A-Za-z0-9]{1,10}\))?:")
_ANSI = re.compile(r"(?:\x1b|\\u001[bB]|\\x1[bB])\[[0-9;?]*[ -/]*[@-~]")
# Consume an unterminated run once, including a dangling backslash. Requiring
# a closing quote retries the same escaped suffix from each quote, quadratically.
_JSON_STRING = re.compile(r'"(?:[^"\\\r\n]|\\[^\r\n])*(?:"|\\?(?=[\r\n]|\Z))')
IDENTITY_MISMATCH_MARKER = "MYFLAMES_IDENTITY_MISMATCH"
GUARD_OK_ENV = "MYFLAMES_SHELL_GUARD_OK"
_GUARD_OK_PREFIX = "MYFLAMES_GUARD_OK:"
_GUARD_ACK_EXPR = (
    '_myflames_guard_ok = __import__("os").environ.get("MYFLAMES_SHELL_GUARD_OK", ""); '
    'print(_myflames_guard_ok if _myflames_guard_ok.startswith("MYFLAMES_GUARD_OK:") '
    'else "MYFLAMES_GUARD_OK:" + _myflames_guard_ok, flush=True)'
)
_PY_MIN_INT = -(1 << 63)
_PY_MAX_INT = (1 << 64) - 1
_INSTANCE_MARKER = "r'myflames:instance "
_CLUSTERSET_MARKER = "r'myflames:clusterset "
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_ROUTING_KEYS = ("target_cluster", "invalidated_cluster_policy", "stats_updates_frequency",
                 "use_replica_primary_as_rw", "read_only_targets",
                 "unreachable_quorum_allowed_traffic", "tags", "guideline")
_ROUTER_GUIDELINE_ATTRS = ("ROEndpoint", "RWEndpoint", "RWSplitEndpoint",
                           "ROXEndpoint", "RWXEndpoint", "LocalCluster")

# Static Python routing check executed from line 1 before ClusterSet switchover,
# failover, removal and routing-option changes. Re-reads v2_cs_clustersets,
# v2_routers, v2_clusters and (when a guideline is active) routing_guidelines
# plus guideline-evaluated instance and Router attributes inside one
# REPEATABLE READ consistent read-only snapshot on Shell's global session,
# comparing canonical type-strict JSON and SHA-256 guideline hashes.
_ROUTING_GUARD_CODE = (
    "import hashlib as _mf_hashlib, json as _mf_json\n"
    "_mf_keys = ('target_cluster', 'invalidated_cluster_policy', 'stats_updates_frequency',\n"
    "            'use_replica_primary_as_rw', 'read_only_targets',\n"
    "            'unreachable_quorum_allowed_traffic', 'tags', 'guideline')\n"
    "_mf_rtr_attrs = ('ROEndpoint', 'RWEndpoint', 'RWSplitEndpoint',\n"
    "                 'ROXEndpoint', 'RWXEndpoint', 'LocalCluster')\n"
    "def _mf_no_const(_v):\n"
    "    raise ValueError('non-JSON constant')\n"
    "def _mf_canon(_v):\n"
    "    return _mf_json.dumps(_v, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)\n"
    "def _mf_json_opt(_raw):\n"
    "    if _raw is None:\n"
    "        return None\n"
    "    if isinstance(_raw, (bytes, bytearray)):\n"
    "        _raw = _raw.decode('utf-8')\n"
    "    if type(_raw) is not str:\n"
    "        raise ValueError('json value not string')\n"
    "    return _mf_canon(_mf_json.loads(_raw, parse_constant=_mf_no_const))\n"
    "def _mf_opts(_raw):\n"
    "    if _raw is None:\n"
    "        return {}\n"
    "    if isinstance(_raw, (bytes, bytearray)):\n"
    "        _raw = _raw.decode('utf-8')\n"
    "    if type(_raw) is not str:\n"
    "        raise ValueError('options not string')\n"
    "    _obj = _mf_json.loads(_raw, parse_constant=_mf_no_const)\n"
    "    if type(_obj) is not dict:\n"
    "        raise ValueError('options not object')\n"
    "    _mf_canon(_obj)\n"
    "    return {_k: _obj[_k] for _k in _mf_keys if _k in _obj}\n"
    "def _mf_txt(_v):\n"
    "    return _v if _v not in (None, '') else None\n"
    "_mf_tx = False\n"
    "try:\n"
    "    session.run_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')\n"
    "    session.run_sql('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')\n"
    "    _mf_tx = True\n"
    "    _mf_cs_rows = [\n"
    "        _r for _r in session.run_sql(\n"
    "            'SELECT clusterset_id, domain_name, CAST(view_id AS CHAR), router_options '\n"
    "            'FROM mysql_innodb_cluster_metadata.v2_cs_clustersets'\n"
    "        ).fetch_all()\n"
    "        if _r is not None and len(_r) >= 4 and type(_r[1]) is str and _r[1] == myflames_identity['name']\n"
    "    ]\n"
    "    if (len(_mf_cs_rows) != 1 or type(_mf_cs_rows[0][0]) is not str or\n"
    "            _mf_cs_rows[0][0] != myflames_routing['clusterset_id'] or\n"
    "            type(_mf_cs_rows[0][2]) is not str or\n"
    "            _mf_cs_rows[0][2] != myflames_identity['view_id']):\n"
    "        raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "    _mf_defaults = _mf_opts(_mf_cs_rows[0][3])\n"
    "    if _mf_canon(_mf_defaults) != _mf_canon(myflames_routing['defaults']):\n"
    "        raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "    _mf_cids = set(myflames_routing['cluster_ids'])\n"
    "    _mf_r_rows = session.run_sql(\n"
    "        'SELECT r.router_id, r.clusterset_id, r.cluster_id, r.router_name, r.address, r.options '\n"
    "        'FROM mysql_innodb_cluster_metadata.v2_routers AS r'\n"
    "    ).fetch_all()\n"
    "    _mf_routers = []\n"
    "    for _r in _mf_r_rows:\n"
    "        if _r is None or len(_r) < 6:\n"
    "            raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "        _sid, _cid = _mf_txt(_r[1]), _mf_txt(_r[2])\n"
    "        if (_sid is not None and type(_sid) is not str) or (_cid is not None and type(_cid) is not str):\n"
    "            raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "        if _sid != myflames_routing['clusterset_id'] and not (_sid is None and _cid in _mf_cids):\n"
    "            continue\n"
    "        _rid = _r[0]\n"
    "        if _rid is not None and type(_rid) is not int:\n"
    "            raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "        _addr = _mf_txt(_r[4])\n"
    "        _rname = _mf_txt(_r[3]) or ''\n"
    "        if (_addr is not None and type(_addr) is not str) or type(_rname) is not str:\n"
    "            raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "        _mf_routers.append({\n"
    "            'id': _rid,\n"
    "            'name': ('%s::%s' % (_addr, _rname)) if _addr is not None else None,\n"
    "            'clusterset_id': _sid,\n"
    "            'cluster_id': _cid,\n"
    "            'options': _mf_opts(_r[5]),\n"
    "        })\n"
    "    _mf_routers.sort(key=_mf_canon)\n"
    "    _mf_expected_routers = sorted(myflames_routing['routers'], key=_mf_canon)\n"
    "    if _mf_canon(_mf_routers) != _mf_canon(_mf_expected_routers):\n"
    "        raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "    _mf_needed_cids = set(_mf_cids) | {_rt['cluster_id'] for _rt in _mf_routers if _rt['cluster_id'] is not None}\n"
    "    _mf_cl_rows = session.run_sql(\n"
    "        'SELECT cluster_id, router_options FROM mysql_innodb_cluster_metadata.v2_clusters'\n"
    "    ).fetch_all()\n"
    "    _mf_clusters = {}\n"
    "    for _r in _mf_cl_rows:\n"
    "        if _r is None or len(_r) < 2:\n"
    "            raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "        _cid = _mf_txt(_r[0])\n"
    "        if _cid is None:\n"
    "            continue\n"
    "        if type(_cid) is not str:\n"
    "            raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "        if _cid not in _mf_needed_cids:\n"
    "            continue\n"
    "        if _cid in _mf_clusters:\n"
    "            raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "        _mf_clusters[_cid] = _mf_opts(_r[1])\n"
    "    if set(_mf_clusters) != _mf_needed_cids or _mf_canon(_mf_clusters) != _mf_canon(myflames_routing['clusters']):\n"
    "        raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "    _mf_gids = set()\n"
    "    for _opt in [_mf_defaults] + list(_mf_clusters.values()) + [_rt['options'] for _rt in _mf_routers]:\n"
    "        _gid = _opt.get('guideline')\n"
    "        if _gid is not None:\n"
    "            if type(_gid) is not str or not _gid:\n"
    "                raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "            _mf_gids.add(_gid)\n"
    "    if _mf_gids != set(myflames_routing['guidelines'].keys()):\n"
    "        raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "    if _mf_gids:\n"
    "        if myflames_routing.get('guideline_attributes') is None:\n"
    "            raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "        _mf_g_rows = session.run_sql(\n"
    "            'SELECT guideline_id, guideline FROM mysql_innodb_cluster_metadata.routing_guidelines'\n"
    "        ).fetch_all()\n"
    "        _mf_seen = {}\n"
    "        for _r in _mf_g_rows:\n"
    "            if _r is None or len(_r) < 2:\n"
    "                continue\n"
    "            _gid = _mf_txt(_r[0])\n"
    "            if type(_gid) is not str or _gid not in _mf_gids:\n"
    "                continue\n"
    "            if _gid in _mf_seen:\n"
    "                raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "            _raw = _r[1]\n"
    "            if isinstance(_raw, (bytes, bytearray)):\n"
    "                _raw = _raw.decode('utf-8')\n"
    "            if type(_raw) is not str:\n"
    "                raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "            _doc = _mf_json.loads(_raw, parse_constant=_mf_no_const)\n"
    "            if type(_doc) is not dict:\n"
    "                raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "            _mf_seen[_gid] = _mf_hashlib.sha256(_mf_canon(_doc).encode('ascii')).hexdigest()\n"
    "        if _mf_seen != myflames_routing['guidelines']:\n"
    "            raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "        _mf_gi_rows = session.run_sql(\n"
    "            \"SELECT instance_id, cluster_id, mysql_server_uuid, label, endpoint, \"\n"
    "            \"attributes->'$.tags', attributes->'$.instance_type' \"\n"
    "            \"FROM mysql_innodb_cluster_metadata.v2_instances\"\n"
    "        ).fetch_all()\n"
    "        _mf_g_insts = []\n"
    "        for _r in _mf_gi_rows:\n"
    "            if _r is None or len(_r) < 7:\n"
    "                raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "            _cid = _mf_txt(_r[1])\n"
    "            if _cid not in _mf_needed_cids:\n"
    "                continue\n"
    "            _iid = _r[0]\n"
    "            if _iid is not None and type(_iid) is not int:\n"
    "                raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "            _suuid = _mf_txt(_r[2])\n"
    "            _lbl, _ep = _r[3], _r[4]\n"
    "            if ((_suuid is not None and type(_suuid) is not str) or\n"
    "                    (_lbl is not None and type(_lbl) is not str) or\n"
    "                    (_ep is not None and type(_ep) is not str)):\n"
    "                raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "            _mf_g_insts.append({\n"
    "                'id': _iid,\n"
    "                'cluster_id': _cid,\n"
    "                'server_uuid': _suuid,\n"
    "                'label': _lbl,\n"
    "                'endpoint': _ep,\n"
    "                'tags': _mf_json_opt(_r[5]),\n"
    "                'instance_type': _mf_json_opt(_r[6]),\n"
    "            })\n"
    "        _mf_gr_rows = session.run_sql(\n"
    "            \"SELECT r.router_id, r.clusterset_id, r.cluster_id, \"\n"
    "            \"r.attributes->'$.ROEndpoint', r.attributes->'$.RWEndpoint', \"\n"
    "            \"r.attributes->'$.RWSplitEndpoint', r.attributes->'$.ROXEndpoint', \"\n"
    "            \"r.attributes->'$.RWXEndpoint', r.attributes->'$.LocalCluster' \"\n"
    "            \"FROM mysql_innodb_cluster_metadata.v2_routers AS r\"\n"
    "        ).fetch_all()\n"
    "        _mf_g_routers = []\n"
    "        for _r in _mf_gr_rows:\n"
    "            if _r is None or len(_r) < 9:\n"
    "                raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "            _sid, _cid = _mf_txt(_r[1]), _mf_txt(_r[2])\n"
    "            if (_sid is not None and type(_sid) is not str) or (_cid is not None and type(_cid) is not str):\n"
    "                raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "            if _sid != myflames_routing['clusterset_id'] and not (_sid is None and _cid in _mf_cids):\n"
    "                continue\n"
    "            _rid = _r[0]\n"
    "            if _rid is not None and type(_rid) is not int:\n"
    "                raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "            _mf_g_routers.append({\n"
    "                'id': _rid,\n"
    "                'clusterset_id': _sid,\n"
    "                'cluster_id': _cid,\n"
    "                'attributes': {_k: _mf_json_opt(_r[_i]) for _i, _k in enumerate(_mf_rtr_attrs, start=3)},\n"
    "            })\n"
    "        _mf_g_insts.sort(key=_mf_canon)\n"
    "        _mf_g_routers.sort(key=_mf_canon)\n"
    "        _mf_expected_attrs = {\n"
    "            'instances': sorted(myflames_routing['guideline_attributes']['instances'], key=_mf_canon),\n"
    "            'routers': sorted(myflames_routing['guideline_attributes']['routers'], key=_mf_canon),\n"
    "        }\n"
    "        if _mf_canon({'instances': _mf_g_insts, 'routers': _mf_g_routers}) != _mf_canon(_mf_expected_attrs):\n"
    "            raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "except Exception:\n"
    "    raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH') from None\n"
    "finally:\n"
    "    if _mf_tx:\n"
    "        try:\n"
    "            session.run_sql('COMMIT')\n"
    "        except Exception:\n"
    "            raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH') from None\n"
)

# Static Python probe executed from line 1 before create_replica_cluster.
# Target host, port and UUID arrive only as data in myflames_target_spec;
# the password comes only from the 0600 file named by MYFLAMES_SHELL_PASSWORD_FILE.
_TARGET_PROBE_CODE = (
    "import json as _mf_json, os as _mf_os\n"
    "myflames_target = None\n"
    "_mf_pw = None\n"
    "try:\n"
    "    myflames_target_options = dict(shell.parse_uri(session.uri).items())\n"
    "    myflames_target_options.pop('socket', None)\n"
    "    myflames_target_options.pop('schema', None)\n"
    "    myflames_target_options['scheme'] = 'mysql'\n"
    "    myflames_target_options['host'] = myflames_target_spec['host']\n"
    "    myflames_target_options['port'] = myflames_target_spec['port']\n"
    "    with open(_mf_os.getenv('MYFLAMES_SHELL_PASSWORD_FILE'), encoding='utf-8') as _mf_f:\n"
    "        _mf_pw = _mf_json.load(_mf_f)\n"
    "    myflames_target = shell.open_session(myflames_target_options, _mf_pw)\n"
    "    _mf_pw = None\n"
    "    myflames_target_uuid = myflames_target.run_sql('SELECT @@global.server_uuid').fetch_one()\n"
    "    if (myflames_target_uuid is None or len(myflames_target_uuid) == 0 or\n"
    "            myflames_target_uuid[0] != myflames_target_spec['server_uuid']):\n"
    "        raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH')\n"
    "except Exception:\n"
    "    raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH') from None\n"
    "finally:\n"
    "    _mf_pw = None\n"
    "    if myflames_target is not None:\n"
    "        try:\n"
    "            myflames_target.close()\n"
    "        except Exception:\n"
    "            raise RuntimeError('MYFLAMES_IDENTITY_MISMATCH') from None\n"
)

# Application limits, not Shell deadlines. recoveryProgress=1 prints completed
# stages, not a heartbeat (mysql-shell common/clone_progress.cc:109-169).
# Its 500 ms status polling (member_recovery_monitoring.h:40) does not bound
# silence during FILE COPY/FILE SYNC. Allow an hour without any output and a
# full day overall, and disclose that even a healthy silent stage can expire.
CLONE_IDLE_TIMEOUT = 60 * 60
CLONE_TIMEOUT = 24 * 60 * 60


class _ShellText(str):
    """Redacted text with private transport evidence for the result adapter.

    cluster._Sender retains stdout/stderr as strings. A string subclass lets
    that adapter carry validated evidence without serializing raw output or
    asking a downstream consumer to parse already redacted JSON/error text.
    No attribute contains unredacted server text. Configuration evidence is
    only a boolean, consumed before the display string can lose JSON keys.
    """
    def __new__(cls, value, diagnostic=None, error_info=None, configuration_ok=False):
        obj = super().__new__(cls, value)
        obj.diagnostic = diagnostic
        obj.error_info = error_info
        obj.configuration_ok = configuration_ok
        return obj


def _py_escape_string(value, reject_surrogates=True):
    """Inner body of a single-line pure-ASCII Python double-quoted string."""
    out = []
    for ch in value:
        code = ord(ch)
        if reject_surrogates and 0xd800 <= code <= 0xdfff:
            raise ValueError(
                "Text values in MySQL Shell scripts cannot contain unpaired Unicode surrogate code points."
            )
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "<":
            out.append("\\u003c")
        elif code < 0x20 or (0x7f <= code <= 0xffff):
            out.append("\\u%04x" % code)
        elif code > 0xffff:
            out.append("\\U%08x" % code)
        else:
            out.append(ch)
    return "".join(out)


def _shell_password_variants(password):
    """All raw, JSON-escaped and Python-escaped forms of *password*."""
    if not password:
        return ()
    normalized = password.replace("\r\n", "\n")
    variants = set()
    for form in (password, normalized, normalized.replace("\n", "\r\n")):
        if not form:
            continue
        variants.add(form)
        variants.add(_py_escape_string(form, reject_surrogates=False))
        for ensure_ascii in (True, False):
            encoded = json.dumps(form, ensure_ascii=ensure_ascii)[1:-1]
            variants.add(encoded)
            variants.add(encoded.replace("/", "\\/"))
        for rendered in (repr(form)[1:-1], ascii(form)[1:-1]):
            variants.add(rendered)
            variants.add(rendered.replace("'", "\\'"))
            variants.add(rendered.replace('"', '\\"'))
    return tuple(sorted((item for item in variants if item), key=len, reverse=True))


def _redact_shell_text(text, password):
    """Redact raw, JSON-escaped and Python-escaped secrets before normalization.

    Work on complete JSON string tokens so quotes, backslashes, Unicode and
    escaped slashes have the same meaning as the password, then replace raw,
    JSON-escaped and Python-literal-escaped variants in one longest-first pass
    before delegating SQL/URL patterns to dbops.redact.
    """
    from . import dbops

    def redact_string(match):
        try:
            value = json.loads(match.group(0))
        except ValueError:
            return match.group(0)
        redacted = dbops.redact(value, password)
        return json.dumps(redacted, ensure_ascii=True) if redacted != value else match.group(0)

    text = _JSON_STRING.sub(redact_string, _ANSI.sub("", text))
    variants = _shell_password_variants(password)
    if variants:
        pattern = re.compile("|".join(re.escape(item) for item in variants))
        text = pattern.sub(lambda _: dbops.REDACTED, text)
    return dbops.redact(text, password)


def _multiline_progress_pattern(password):
    """Longest-first regex covering *password* and each non-empty line fragment."""
    if not password or ("\n" not in password and "\r" not in password):
        return None
    fragments = [part for part in password.replace("\r\n", "\n").replace("\r", "\n").split("\n") if part]
    variants = set()
    for secret in [password] + fragments:
        variants.update(_shell_password_variants(secret))
        normalized = secret.replace("\r\n", "\n")
        for form in (secret, normalized, normalized.replace("\n", "\r\n")):
            if not form:
                continue
            variants.update((
                form.replace("'", "''"),
                form.replace("\\", "\\\\").replace("'", "\\'"),
                form.replace('"', '""'),
            ))
    ordered = sorted((item for item in variants if item), key=len, reverse=True)
    return re.compile("|".join(re.escape(item) for item in ordered)) if ordered else None


def _redact_shell_progress_line(text, password, multiline_pattern=None):
    """Redact one live progress line, including line fragments for multiline passwords."""
    if multiline_pattern is None:
        return _redact_shell_text(text, password)
    from . import dbops

    cleaned = _ANSI.sub("", text)
    protected = []
    for match in _JSON_STRING.finditer(cleaned):
        raw_token = match.group(0)
        try:
            value = json.loads(raw_token)
        except ValueError:
            continue
        redacted = dbops.redact(multiline_pattern.sub(lambda _: dbops.REDACTED, value), None)
        if redacted != value:
            protected.append((match.start(), match.end(), json.dumps(redacted, ensure_ascii=True)))
    parts = []
    pos = 0
    for start, end, replacement in protected:
        if start > pos:
            parts.append(multiline_pattern.sub(lambda _: dbops.REDACTED, cleaned[pos:start]))
        parts.append(replacement)
        pos = end
    if pos < len(cleaned):
        parts.append(multiline_pattern.sub(lambda _: dbops.REDACTED, cleaned[pos:]))
    return dbops.redact("".join(parts), None)


def py_literal(value, sort_keys=False):
    """Strict JSON-compatible value as a single-line pure-ASCII Python literal.

    Never concatenates untrusted text into code. Escapes '<' as \\u003c and
    uses \\uXXXX / \\UXXXXXXXX escapes so newlines, U+2028, NUL, quotes,
    triple quotes, backslashes and non-BMP characters round-trip byte-exact
    in Python 3. Refuses unpaired Unicode surrogates (U+D800-U+DFFF, which
    Shell's Python converter turns into None) and integers outside Shell's
    signed/unsigned 64-bit numeric range (-2**63 .. 2**64-1, which Shell turns
    into strings).
    """
    if value is None:
        return "None"
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, int):
        if value < _PY_MIN_INT or value > _PY_MAX_INT:
            raise ValueError(
                "Integer values in MySQL Shell scripts must be between %d and %d."
                % (_PY_MIN_INT, _PY_MAX_INT)
            )
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite numbers are not valid JSON values.")
        return repr(value)
    if isinstance(value, str):
        return '"' + _py_escape_string(value, reject_surrogates=True) + '"'
    if isinstance(value, list):
        return "[" + ", ".join(py_literal(item, sort_keys=sort_keys) for item in value) + "]"
    if isinstance(value, dict):
        items = value.items()
        if any(not isinstance(k, str) for k in value):
            raise TypeError("Dictionary keys must be strings.")
        if sort_keys:
            items = sorted(items)
        parts = ["%s: %s" % (py_literal(k), py_literal(v, sort_keys=sort_keys)) for k, v in items]
        return "{" + ", ".join(parts) + "}"
    raise TypeError("Unsupported value type for MySQL Shell script: %s" % type(value).__name__)


def _marker_json(value):
    """Canonical ASCII JSON safe inside a Python single-quoted string literal."""
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False)
            .replace("<", "\\u003c")
            .replace("'", "\\u0027"))


def _clusterset_identity(script, full=False):
    """Read the identity embedded in an exact, derived first-line guard."""
    from .reviewed_writes import Refusal
    first, _, _ = (script or "").partition("\n")
    if not first.startswith(_CLUSTERSET_MARKER):
        return None
    try:
        encoded, separator, _ = first[len(_CLUSTERSET_MARKER):].partition("'; ")
        if not separator or "'" in encoded:
            raise ValueError("Not the derived guard")
        identity = json.loads(encoded)
        if target_session_guard(identity) != [first]:
            raise ValueError("Not the derived guard")
    except (TypeError, ValueError, RecursionError):
        raise Refusal("The reviewed ClusterSet identity guard is invalid. Nothing was sent. Review again.",
                      "identity_unavailable") from None
    return identity if full else identity["adminapi"]


def _check_clusterset_script(script, shell):
    """Validate the derived guard for both reviewed changes and diagnostics.

    reviewed_writes binds the action lines; this check binds the complete
    first-line guard before credentials or process creation. The object's
    status and the global session's view narrow the identity check, but
    cannot pin AdminAPI's internal sessions through a load-balanced address.
    """
    from .cluster import _shell_check_clusterset
    from .reviewed_writes import Refusal
    identity = _clusterset_identity(script, full=True)
    if identity is None:
        return None
    try:
        _shell_check_clusterset(shell.get("version_tuple"))
    except (TypeError, ValueError):
        raise Refusal("The MySQL Shell version for this ClusterSet action is missing or unsupported. "
                      "Nothing was sent. Refresh and review again.", "identity_unavailable") from None
    return identity


def _strict_json(text):
    """Parse private machine output without duplicate keys or non-JSON constants."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate output key")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError("Not a JSON constant")

    return json.loads(text, object_pairs_hook=unique_object, parse_constant=invalid_constant)


def _status_output(stdout, password, identity=None):
    """Validate the complete raw status privately, then retain redacted facts.

    A secret can be a domain name, a JSON key or even JSON punctuation. No
    identity/shape check may use the display string after secret redaction.
    Strict JSON also prevents duplicate keys or a truncated suffix becoming
    evidence. Validation does not require a healthy topology.
    """
    from . import dbops
    diagnostic = None
    if identity is not None:
        try:
            report = _strict_json(stdout)
        except (TypeError, ValueError, RecursionError):
            report = None
        valid = (isinstance(report, dict) and report.get("domainName") == identity.get("name") and
                 report.get("status") in ("HEALTHY", "AVAILABLE", "UNAVAILABLE") and
                 isinstance(report.get("clusters"), dict) and bool(report["clusters"]) and
                 set(report["clusters"]) == set(identity.get("groups") or {}) and
                 all(isinstance(item, dict) and isinstance(item.get("globalStatus"), str) and
                     bool(item["globalStatus"]) for item in report["clusters"].values()))
        facts = []
        if valid:
            # Only bounded-shape scalar observations are retained as evidence;
            # the redacted stdout carries the full diagnostic detail.
            def observed(server, fact, value):
                facts.append({"server": dbops.redact(server, password), "fact": fact,
                              "expected": "reported (health is not an action effect)",
                              "actual": dbops.redact(value, password), "status": "verified"})
            observed(report["domainName"], "MySQL Shell ClusterSet status", report["status"])
            for name, item in report["clusters"].items():
                for key in ("globalStatus", "status", "clusterRole", "clusterSetReplicationStatus",
                            "transactionSetConsistencyStatus"):
                    if isinstance(item.get(key), str):
                        observed(name, "MySQL Shell " + key, item[key])
        diagnostic = {"valid": valid, "facts": facts}
    # Never parse the redacted display copy: passwords can equal "status",
    # "ok", the marker, or JSON punctuation. Retain no raw configuration.
    config_lines = [line[len("MYFLAMES_CONFIG="):] for line in stdout.split("\n")
                    if line.startswith("MYFLAMES_CONFIG=")]
    config = None
    if len(config_lines) == 1:
        try:
            config = _strict_json(config_lines[0])
        except (TypeError, ValueError, RecursionError):
            pass
    return _ShellText(_redact_shell_text(stdout, password), diagnostic=diagnostic,
                      configuration_ok=isinstance(config, dict) and config.get("status") == "ok")


def _instance_target(value):
    """Validate a reviewed instance endpoint without accepting connection options."""
    from .cluster import _ADDRESS, _split_address
    from .dbops import _TARGET_UUID
    if not isinstance(value, dict) or set(value) != {"address", "server_uuid"}:
        raise ValueError("The reviewed instance target is missing or invalid. Nothing was sent.")
    address, uuid = value["address"], value["server_uuid"]
    if (not isinstance(address, str) or len(address) > 1024 or not _ADDRESS.fullmatch(address) or
            not isinstance(uuid, str) or not _TARGET_UUID.fullmatch(uuid)):
        raise ValueError("The reviewed instance address or server UUID is invalid. Nothing was sent.")
    host, port = _split_address(address)
    if not host or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("The reviewed instance address has an invalid port. Nothing was sent.")
    return {"address": address, "server_uuid": uuid}


def _probe_instance_target(conn, script):
    """Check the bound target address before Shell opens its own connection.

    The prefix is part of the derived guard, review token and audit script.
    This is an endpoint preflight, not a same-session guard: AdminAPI opens a
    new connection to the exact same address after this probe finishes.
    """
    from .connection_groups import ProfileReadError
    from .connector import MySQLConnection
    from .cluster import CLUSTER_TAG, _split_address
    from .perf_common import Reader
    from .reviewed_writes import Refusal
    if not script.startswith("r'myflames:instance"):
        return
    match = re.match(r"\Ar'myflames:instance ([^\r\n']*?)'; ", script)
    try:
        if match is None or len(match.group(1)) > 2048:
            raise ValueError("The reviewed rejoin identity marker is invalid. Nothing was sent.")
        target = _instance_target(json.loads(match.group(1)))
    except (TypeError, ValueError):
        raise Refusal("The reviewed rejoin identity marker is invalid. Nothing was sent. Review again.",
                      "identity_unavailable") from None
    guard = getattr(conn, "_login_guard", None)
    if guard is not None:
        guard()
    options = _connection(conn)
    options.pop("socket", None)
    options["host"], options["port"] = _split_address(target["address"])
    binary = getattr(conn, "_binary_override", None)
    if binary:
        options["binary"] = binary
    try:
        with MySQLConnection(**options) as probe:
            probe._login_guard = guard
            probe._group_login_started = False
            rows = Reader(probe, CLUSTER_TAG).rows("SELECT @@global.server_uuid", timeout=30)
    except (Refusal, ProfileReadError):
        raise
    except (ConnectorError, OSError, ValueError):
        raise Refusal("Could not verify the server UUID at the reviewed rejoin address. Nothing was sent. "
                      "Check that address and review again.", "identity_unavailable") from None
    if rows != [[target["server_uuid"]]]:
        raise Refusal("The rejoin address no longer reaches the server UUID you reviewed. Nothing was sent. "
                      "Refresh and review again.", "identity_mismatch")
    if guard is not None:
        guard()


def _canonical_json_optional(value, what):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("The reviewed %s is invalid. Nothing was sent." % what)
    def _reject_constant(_):
        raise ValueError("non-JSON constant")
    try:
        parsed = json.loads(value, parse_constant=_reject_constant)
        return json.dumps(parsed, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("The reviewed %s is not valid JSON. Nothing was sent." % what) from None


def _validate_clusterset_routing(routing):
    """Validate and canonicalize ClusterSet routing options, cluster options,
    guideline hashes and guideline-evaluated attributes."""
    expected_keys = {"clusterset_id", "cluster_ids", "defaults", "clusters",
                     "routers", "guidelines", "guideline_attributes"}
    if not isinstance(routing, dict) or set(routing) != expected_keys:
        raise ValueError("The reviewed ClusterSet routing identity is missing or invalid. Nothing was sent.")
    cs_id = routing["clusterset_id"]
    cluster_ids = routing["cluster_ids"]
    defaults = routing["defaults"]
    clusters = routing["clusters"]
    routers = routing["routers"]
    guidelines = routing["guidelines"]
    guideline_attributes = routing["guideline_attributes"]
    if (not isinstance(cs_id, str) or not cs_id or
            not isinstance(cluster_ids, list) or not cluster_ids or
            any(not isinstance(cid, str) or not cid for cid in cluster_ids)):
        raise ValueError("The reviewed ClusterSet routing identifiers are missing or invalid. Nothing was sent.")
    base_cids = set(cluster_ids)
    if not isinstance(defaults, dict) or set(defaults) - set(_ROUTING_KEYS):
        raise ValueError("The reviewed ClusterSet routing defaults are invalid. Nothing was sent.")
    try:
        json.dumps(defaults, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("The reviewed ClusterSet routing defaults are not valid JSON. Nothing was sent.") from None
    if not isinstance(routers, list):
        raise ValueError("The reviewed ClusterSet routers are invalid. Nothing was sent.")
    normalized_routers = []
    needed_cids = set(base_cids)
    for router in routers:
        if not isinstance(router, dict) or set(router) != {"id", "name", "clusterset_id", "cluster_id", "options"}:
            raise ValueError("The reviewed ClusterSet router entry is invalid. Nothing was sent.")
        rid, rname = router["id"], router["name"]
        rcsid, rcid, ropts = router["clusterset_id"], router["cluster_id"], router["options"]
        if ((rid is not None and type(rid) is not int) or
                (rname is not None and not isinstance(rname, str)) or
                (rcsid is not None and (not isinstance(rcsid, str) or not rcsid)) or
                (rcid is not None and (not isinstance(rcid, str) or not rcid))):
            raise ValueError("The reviewed ClusterSet router identifier is invalid. Nothing was sent.")
        if rcsid != cs_id and not (rcsid is None and rcid in base_cids):
            raise ValueError("The reviewed ClusterSet router scope is invalid. Nothing was sent.")
        if rcid is not None:
            needed_cids.add(rcid)
        if not isinstance(ropts, dict) or set(ropts) - set(_ROUTING_KEYS):
            raise ValueError("The reviewed ClusterSet router options are invalid. Nothing was sent.")
        try:
            json.dumps(ropts, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            raise ValueError("The reviewed ClusterSet router options are not valid JSON. Nothing was sent.") from None
        normalized_routers.append({
            "id": rid,
            "name": rname,
            "clusterset_id": rcsid,
            "cluster_id": rcid,
            "options": ropts,
        })
    if not isinstance(clusters, dict) or set(clusters) != needed_cids:
        raise ValueError("The reviewed ClusterSet per-cluster routing options are missing or invalid. Nothing was sent.")
    normalized_clusters = {}
    for cid in sorted(needed_cids):
        copts = clusters[cid]
        if not isinstance(copts, dict) or set(copts) - set(_ROUTING_KEYS):
            raise ValueError("The reviewed ClusterSet per-cluster routing options are invalid. Nothing was sent.")
        try:
            json.dumps(copts, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            raise ValueError("The reviewed ClusterSet per-cluster routing options are not valid JSON. Nothing was sent.") from None
        normalized_clusters[cid] = copts
    active_gids = set()
    for opts in [defaults] + list(normalized_clusters.values()) + [rt["options"] for rt in normalized_routers]:
        gid = opts.get("guideline")
        if gid is None:
            continue
        if not isinstance(gid, str) or not gid:
            raise ValueError("The reviewed ClusterSet Routing Guideline ID is invalid. Nothing was sent.")
        active_gids.add(gid)
    if (not isinstance(guidelines, dict) or set(guidelines) != active_gids or
            any(not isinstance(digest, str) or not _SHA256_HEX.fullmatch(digest)
                for digest in guidelines.values())):
        raise ValueError("The reviewed ClusterSet Routing Guideline hashes are missing or invalid. Nothing was sent.")
    normalized_attrs = None
    if not active_gids:
        if guideline_attributes is not None:
            raise ValueError("The reviewed ClusterSet guideline attributes are unexpected. Nothing was sent.")
    else:
        if (not isinstance(guideline_attributes, dict) or
                set(guideline_attributes) != {"instances", "routers"} or
                not isinstance(guideline_attributes["instances"], list) or
                not isinstance(guideline_attributes["routers"], list)):
            raise ValueError("The reviewed ClusterSet guideline attributes are missing or invalid. Nothing was sent.")
        norm_insts = []
        for inst in guideline_attributes["instances"]:
            if not isinstance(inst, dict) or set(inst) != {
                    "id", "cluster_id", "server_uuid", "label", "endpoint", "tags", "instance_type"}:
                raise ValueError("The reviewed ClusterSet guideline instance entry is invalid. Nothing was sent.")
            iid, icid, suuid, lbl, ep = inst["id"], inst["cluster_id"], inst["server_uuid"], inst["label"], inst["endpoint"]
            if ((iid is not None and type(iid) is not int) or
                    not isinstance(icid, str) or icid not in needed_cids or
                    (suuid is not None and (not isinstance(suuid, str) or not suuid)) or
                    (lbl is not None and not isinstance(lbl, str)) or
                    (ep is not None and not isinstance(ep, str))):
                raise ValueError("The reviewed ClusterSet guideline instance fields are invalid. Nothing was sent.")
            norm_insts.append({
                "id": iid,
                "cluster_id": icid,
                "server_uuid": suuid,
                "label": lbl,
                "endpoint": ep,
                "tags": _canonical_json_optional(inst["tags"], "instance tags"),
                "instance_type": _canonical_json_optional(inst["instance_type"], "instance_type"),
            })
        norm_rtrs = []
        for rtr in guideline_attributes["routers"]:
            if not isinstance(rtr, dict) or set(rtr) != {"id", "clusterset_id", "cluster_id", "attributes"}:
                raise ValueError("The reviewed ClusterSet guideline router entry is invalid. Nothing was sent.")
            rid, rcsid, rcid, rattrs = rtr["id"], rtr["clusterset_id"], rtr["cluster_id"], rtr["attributes"]
            if ((rid is not None and type(rid) is not int) or
                    (rcsid is not None and (not isinstance(rcsid, str) or not rcsid)) or
                    (rcid is not None and (not isinstance(rcid, str) or not rcid)) or
                    (rcsid != cs_id and not (rcsid is None and rcid in base_cids)) or
                    not isinstance(rattrs, dict) or set(rattrs) != set(_ROUTER_GUIDELINE_ATTRS)):
                raise ValueError("The reviewed ClusterSet guideline router fields are invalid. Nothing was sent.")
            norm_rtrs.append({
                "id": rid,
                "clusterset_id": rcsid,
                "cluster_id": rcid,
                "attributes": {k: _canonical_json_optional(rattrs[k], "router attribute %s" % k)
                               for k in _ROUTER_GUIDELINE_ATTRS},
            })
        norm_insts.sort(key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":"),
                                                    ensure_ascii=True, allow_nan=False))
        norm_rtrs.sort(key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":"),
                                                   ensure_ascii=True, allow_nan=False))
        normalized_attrs = {"instances": norm_insts, "routers": norm_rtrs}
    normalized_routers.sort(key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":"),
                                                        ensure_ascii=True, allow_nan=False))
    return {
        "clusterset_id": cs_id,
        "cluster_ids": sorted(base_cids),
        "defaults": defaults,
        "clusters": normalized_clusters,
        "routers": normalized_routers,
        "guidelines": {gid: guidelines[gid] for gid in sorted(guidelines)},
        "guideline_attributes": normalized_attrs,
    }


def target_session_guard(identity):
    """One Python line, checking identity before any action call.

    ClassicSession.run_sql and ClassicResult.fetch_one are exposed in Shell's
    modules/mod_mysql_session.cc:89 and mod_mysql_resultset.cc:67 (snake_case
    in Python mode via Scoped_naming_style(LowerCaseUnderscores),
    mysqlshdk/scripting/python_context.cc:721). Never inspect AdminAPI until
    the global session's UUID has matched. AdminAPI opens separate sessions
    (modules/adminapi/mod_dba.cc:849-862).
    """
    from .dbops import _TARGET_UUID
    identity = identity if isinstance(identity, dict) else {}
    uuid = identity.get("server_uuid")
    if not isinstance(uuid, str) or not _TARGET_UUID.fullmatch(uuid):
        raise ValueError("The reviewed server UUID is missing or invalid. Nothing was sent. Refresh and review again.")
    mismatch = '(_ for _ in ()).throw(RuntimeError(%s))' % py_literal(IDENTITY_MISMATCH_MARKER)
    guard = [
        '_myflames_row = session.run_sql("SELECT @@global.server_uuid").fetch_one()',
        '(_myflames_row is not None and len(_myflames_row) > 0 and _myflames_row[0] == %s) or %s'
        % (py_literal(uuid), mismatch),
    ]
    adminapi = identity.get("adminapi")
    target = None
    if identity.get("target_instance") is not None:
        target = _instance_target(identity["target_instance"])
        if not isinstance(adminapi, dict) or adminapi.get("kind") != "clusterset":
            guard[0] = _INSTANCE_MARKER + _marker_json(target) + "'; " + guard[0]
    if adminapi is None:
        guard.append(_GUARD_ACK_EXPR)
        return ["; ".join(guard)]
    if not isinstance(adminapi, dict):
        raise ValueError("The reviewed AdminAPI identity is invalid. Nothing was sent.")
    # Keep every read and check on line 1: only this prefix can prove that no
    # reviewed action ran. Use the very object checked here for the action,
    # never another get_cluster/get_cluster_set connection after the check.
    if adminapi.get("kind") == "cluster":
        group = adminapi.get("group_name")
        if not isinstance(group, str) or not _TARGET_UUID.fullmatch(group):
            raise ValueError("The reviewed Group Replication group name is missing or invalid. Nothing was sent.")
        guard += [
            'myflames_cluster = dba.get_cluster()',
            'myflames_status = myflames_cluster.status({"extended": 1})',
            '(hasattr(myflames_status, "get") and hasattr(myflames_status.get("defaultReplicaSet"), "get") and '
            'myflames_status["defaultReplicaSet"].get("groupName") == %s) or %s'
            % (py_literal(group), mismatch),
        ]
    elif adminapi.get("kind") == "clusterset":
        name, groups = adminapi.get("name"), adminapi.get("groups")
        roles, invalidated = adminapi.get("roles"), adminapi.get("invalidated")
        primary, addresses = adminapi.get("primary_cluster"), adminapi.get("metadata_addresses")
        view = adminapi.get("view_id")
        if (not isinstance(name, str) or not name or not isinstance(groups, dict) or not groups or
                any(not isinstance(key, str) or not key or not isinstance(value, str) or
                    not _TARGET_UUID.fullmatch(value) for key, value in groups.items())):
            raise ValueError("The reviewed ClusterSet identity is missing or invalid. Nothing was sent.")
        if (not isinstance(roles, dict) or set(roles) != set(groups) or
                any(role not in ("PRIMARY", "REPLICA") for role in roles.values()) or
                not isinstance(invalidated, dict) or set(invalidated) != set(groups) or
                any(not isinstance(flag, bool) for flag in invalidated.values()) or
                not isinstance(primary, str) or primary not in groups or
                roles[primary] != "PRIMARY" or invalidated[primary]):
            raise ValueError("The reviewed ClusterSet roles or invalidation flags are missing or invalid. Nothing was sent.")
        if (not isinstance(addresses, list) or not addresses or
                any(not isinstance(address, str) or not address for address in addresses)):
            raise ValueError("The reviewed ClusterSet member addresses are missing or invalid. Nothing was sent.")
        if not isinstance(view, str) or not re.fullmatch(r"[0-9]+", view):
            raise ValueError("The reviewed ClusterSet view is missing or invalid. Nothing was sent.")
        reviewed = {"kind": "clusterset", "name": name, "groups": groups, "roles": roles,
                    "invalidated": invalidated, "primary_cluster": primary,
                    "metadata_addresses": sorted(set(addresses)), "view_id": view}
        routing = None
        if "routing" in adminapi:
            routing = _validate_clusterset_routing(adminapi["routing"])
            reviewed["routing"] = routing
        # Shell 8.0.32: cluster_set/status.cc:132-164 and cluster/status.cc:
        # 1555-1556,1798. extended=2 retains each cluster's metadata groupName,
        # even when unavailable. Invalidation is globalStatus == INVALIDATED
        # (cluster_set_impl.cc:600-606), not an invalidated boolean in status.
        # hasattr(..., "get")/("keys") works on Shell 8.0.32 Dict as well as
        # 8.0.33+ Dict (which subclasses dict).
        guard += [
            'myflames_cluster_set = dba.get_cluster_set()',
            'myflames_status = myflames_cluster_set.status({"extended": 2})',
            'myflames_identity = %s' % py_literal(reviewed, sort_keys=True),
            '(hasattr(myflames_status, "get") and hasattr(myflames_status, "keys") and '
            'myflames_status.get("domainName") == myflames_identity["name"] and '
            'myflames_status.get("primaryCluster") == myflames_identity["primary_cluster"] and '
            'hasattr(myflames_status.get("clusters"), "get") and '
            'hasattr(myflames_status.get("clusters"), "keys") and '
            'sorted(myflames_status["clusters"].keys()) == sorted(myflames_identity["groups"].keys()) and '
            'all(hasattr(myflames_status["clusters"][_mf_n], "get") and '
            'myflames_status["clusters"][_mf_n].get("groupName") == myflames_identity["groups"][_mf_n] and '
            'myflames_status["clusters"][_mf_n].get("clusterRole") == myflames_identity["roles"][_mf_n] and '
            'type(myflames_status["clusters"][_mf_n].get("globalStatus")) is str and '
            'bool(myflames_status["clusters"][_mf_n].get("globalStatus")) and '
            '(myflames_status["clusters"][_mf_n].get("globalStatus") == "INVALIDATED") == '
            'myflames_identity["invalidated"][_mf_n] for _mf_n in myflames_identity["groups"]) and '
            '("metadataServer" not in myflames_status or '
            'myflames_status["metadataServer"] in myflames_identity["metadata_addresses"])) or %s' % mismatch,
            # No SQL parameters: Shell's string escaping depends on sql_mode.
            # Compare server text only in Python, and keep BIGINT UNSIGNED view
            # IDs as exact decimal strings.
            'myflames_views = [_mf_r for _mf_r in session.run_sql("SELECT domain_name, CAST(view_id AS CHAR) '
            'FROM mysql_innodb_cluster_metadata.v2_cs_clustersets").fetch_all() '
            'if _mf_r is not None and len(_mf_r) >= 2 and type(_mf_r[0]) is str and '
            '_mf_r[0] == myflames_identity["name"]]',
            '(len(myflames_views) == 1 and type(myflames_views[0][1]) is str and '
            'myflames_views[0][1] == myflames_identity["view_id"]) or %s' % mismatch,
        ]
        # The global view is not proof of the object's internal metadata
        # session/view. Direct member addresses are required to avoid routing
        # those separate sessions to different servers behind a load balancer.
        # Bind all reviewed facts with the exact guard and private validator.
        if routing is not None:
            guard += [
                'myflames_routing = %s' % py_literal(routing, sort_keys=True),
                'exec(compile(%s, "<myflames-guard>", "exec"))' % py_literal(_ROUTING_GUARD_CODE),
            ]
        bound = {"server_uuid": uuid, "adminapi": reviewed}
        if target is not None:
            from .cluster import _split_address
            host, port = _split_address(target["address"])
            bound["target_instance"] = target
            # Shell parse_uri(session.uri) preserves this session's TLS options
            # and account, but uri omits its password (base_session.h:118-119).
            # Supply that only through a private file, never the bound script.
            # open_session does not replace the global session (mod_shell.cc:973).
            spec = {"host": host, "port": port, "server_uuid": target["server_uuid"]}
            guard += [
                'myflames_target_spec = %s' % py_literal(spec, sort_keys=True),
                'exec(compile(%s, "<myflames-guard>", "exec"))' % py_literal(_TARGET_PROBE_CODE),
            ]
        guard[0] = _CLUSTERSET_MARKER + _marker_json(bound) + "'; " + guard[0]
    else:
        raise ValueError("The reviewed AdminAPI object kind is invalid. Nothing was sent.")
    guard.append(_GUARD_ACK_EXPR)
    return ["; ".join(guard)]


def _has_guard_ack(script):
    """True when line 1 ends with the derived guard acknowledgement expression."""
    first, _, _ = (script or "").partition("\n")
    return first == _GUARD_ACK_EXPR or first.endswith("; " + _GUARD_ACK_EXPR)


def _strip_guard_token(stdout, guard_token):
    """Remove the private per-run guard acknowledgement from stdout before display or JSON parsing."""
    if not guard_token or guard_token not in stdout:
        return stdout
    kept = []
    removed = False
    for line in stdout.splitlines(True):
        if not removed and line.rstrip("\r\n") == guard_token:
            removed = True
            continue
        kept.append(line)
    if removed:
        return "".join(kept)
    return stdout.replace(guard_token, "", 1)


def _scrub_location_framing(text):
    """Prevent embedded text from supplying mysql-client ERROR/at-line framing."""
    text = re.sub(r"\bERROR(?=\s+\d)", "error", text, flags=re.I)
    text = re.sub(r"\bat line(?=\s+\d)", "at input line", text, flags=re.I)
    return text


def find_shell(refresh=False):
    """The newest installed ``mysqlsh`` found on this machine as a dict (path,
    realpath, version, version_tuple), or None. Uses the client inventory
    (client_tools.discover): the same ownership checks and cached version
    probes as every other client myflames runs. Keep older versions for the
    catalog's version-specific refusal; actions require at least 8.0.32."""
    from . import client_tools
    try:
        shells = client_tools.discover(refresh=refresh, cache_shell_trust=not refresh).get("shells") or []
    except Exception:  # noqa: BLE001 - no Shell found is the answer, never a failed read
        return None
    for shell in shells:
        if shell.get("path") and tuple(shell.get("version_tuple") or ()) >= (8, 0, 0):
            return {"path": shell["path"], "realpath": shell.get("realpath"), "version": shell.get("version"),
                    "version_tuple": list(shell.get("version_tuple") or ())}
    return None


def _connection(conn):
    """The connection options of *conn* for an option file (lifecycle._options)."""
    out = {"host": getattr(conn, "host", None) or "127.0.0.1", "port": getattr(conn, "port", None) or 3306}
    for key in ("user", "password", "socket", "ssl_mode", "ssl_ca", "ssl_cert", "ssl_key", "ssl_cipher", "ssh_host",
                "ssh_user", "ssh_port"):
        value = getattr(conn, key, None)
        if value is not None and value != "":
            out[key] = value
    return out


def _scan_python_tracebacks(physical_lines):
    """Find CPython traceback and syntax-error blocks referencing <string>, plus total block count.

    mysqlsh --py runs stdin via PyRun_StringFlags(..., Py_file_input) and calls
    PyErr_Print() on failure (mysqlshdk/scripting/python_context.cc:752-758),
    emitting ``Traceback (most recent call last):`` followed by
    ``  File "<string>", line <n>, in <module>`` frames and the adjacent
    exception line, or ``  File "<string>", line <n>`` for a SyntaxError.
    Only physical lines matched in full supply a location; blank or progress
    lines break adjacency between frames and the exception line. Returns
    ``(blocks, total_blocks)`` where ``blocks`` holds tuples of
    ``(stdin_line, raw_exc_line, exc_line_index)`` and ``total_blocks`` counts
    every traceback-shaped block.
    """
    blocks = []
    total_blocks = 0
    index = 0
    total = len(physical_lines)
    while index < total:
        line = physical_lines[index]
        if _PY_TRACEBACK.fullmatch(line):
            j = index + 1
            stdin_line = None
            has_frame = False
            while j < total:
                current = physical_lines[j]
                frame = _PY_STDIN_FRAME.fullmatch(current)
                if frame:
                    if stdin_line is None:
                        stdin_line = int(frame.group(1))
                    has_frame = True
                    j += 1
                    continue
                if _PY_ANY_FRAME.fullmatch(current):
                    has_frame = True
                    j += 1
                    continue
                if has_frame and _PY_FRAME_DETAIL.fullmatch(current):
                    j += 1
                    continue
                break
            if has_frame:
                total_blocks += 1
                exc_line = ""
                exc_index = None
                if j < total:
                    stripped = physical_lines[j].rstrip("\r")
                    if (stripped and not stripped[0].isspace() and
                            not re.match(r"(?:NOTE|WARNING|INFO):", stripped, re.I) and
                            _PY_EXC_LINE.match(stripped)):
                        exc_line = stripped
                        exc_index = j
                if stdin_line is not None:
                    blocks.append((stdin_line, exc_line, exc_index))
                index = j + (1 if exc_index is not None else 0)
                continue
            index += 1
            continue
        syntax = _PY_SYNTAX_FRAME.fullmatch(line)
        if syntax:
            j = index + 1
            while j < total and _PY_FRAME_DETAIL.fullmatch(physical_lines[j]):
                j += 1
            if j < total:
                raw = physical_lines[j].rstrip("\r")
                if raw and not raw[0].isspace() and _PY_SYNTAX_EXC.match(raw):
                    total_blocks += 1
                    blocks.append((int(syntax.group(1)), raw, j))
                    index = j + 1
                    continue
        index += 1
    return blocks, total_blocks


def _parse_python_tracebacks(physical_lines):
    """Find CPython traceback and syntax-error blocks referencing <string>."""
    return _scan_python_tracebacks(physical_lines)[0]


def _ends_with_identity_mismatch(stderr):
    """True only when the final non-empty stderr line is the guard's RuntimeError."""
    text = _ANSI.sub("", stderr or "")
    for raw in reversed(text.split("\n")):
        cleaned = raw.rstrip("\r").strip()
        if cleaned:
            return cleaned == "RuntimeError: " + IDENTITY_MISMATCH_MARKER
    return False


def _is_guard_mismatch(stderr):
    """True when stderr holds one line-1 guard traceback raising MYFLAMES_IDENTITY_MISMATCH."""
    text = _ANSI.sub("", stderr or "")
    blocks, total_blocks = _scan_python_tracebacks(text.split("\n"))
    if len(blocks) != 1 or total_blocks != 1:
        return False
    where, raw_message, _ = blocks[0]
    return (where == 1 and raw_message.strip() == "RuntimeError: " + IDENTITY_MISMATCH_MARKER and
            _ends_with_identity_mismatch(text))


def error_text(stderr, stdout="", password=None):
    """The error reviewed_writes reads, using stderr exception evidence only.

    stdout contains AdminAPI progress and may echo instance or cluster names.
    Neither a statement location nor an exception number can come from it.
    Machine provenance (source, code, line) comes only from a single top-level
    exception summary prefix in raw stderr; multiple traceback-shaped blocks
    leave the statement location and provenance unknown. Display text is
    redacted across the complete raw stderr before any line splitting or
    whitespace normalization.
    """
    text = _ANSI.sub("", stderr or "")
    redacted_text = _redact_shell_text(text, password) if password else text
    # Split physical output lines only. Unicode separators in an echoed
    # server label must not change which exception is adjacent to a traceback.
    physical_lines = text.split("\n")
    redacted_physical_lines = redacted_text.split("\n")

    def display_for(raw_line, line_index, want_traceback):
        if not raw_line:
            return ""
        if not password:
            return " ".join(raw_line.split())
        if line_index is not None and len(redacted_physical_lines) == len(physical_lines):
            return " ".join(redacted_physical_lines[line_index].split())
        # Password contained a newline and altered line counts when redacting
        # the whole text: locate the corresponding line in redacted_physical_lines.
        if want_traceback:
            rblocks = _parse_python_tracebacks(redacted_physical_lines)
            if rblocks:
                chosen = next((block for block in rblocks if block[1]), rblocks[0])
                return " ".join(chosen[1].split())
        for raw in redacted_physical_lines:
            cleaned = raw.rstrip("\r")
            norm = " ".join(cleaned.split())
            if norm and (_PY_EXC_LINE.match(cleaned) or _BARE_MYSQL_PREFIX.match(norm)):
                return norm
        if line_index is not None and redacted_physical_lines:
            bounded = min(line_index, len(redacted_physical_lines) - 1)
            return " ".join(redacted_physical_lines[bounded].split())
        return " ".join(_redact_shell_text(raw_line, password).split())

    indexed = []
    for idx, raw in enumerate(physical_lines):
        norm = " ".join(raw.split())
        if norm and not re.match(r"(?:NOTE|WARNING|INFO):", norm, re.I):
            indexed.append((idx, raw.rstrip("\r"), norm))
    if not indexed:
        return None

    blocks, total_blocks = _scan_python_tracebacks(physical_lines)
    ambiguous_blocks = total_blocks > 1
    if len(blocks) == 1 and not ambiguous_blocks:
        where, raw_message, msg_index = blocks[0]
        exception = bool(raw_message)
        bare_code = None
    elif blocks:
        # More than one traceback-shaped block leaves the statement location
        # and top-level exception provenance unknown.
        where = None
        chosen = next((block for block in blocks if block[1]), blocks[0])
        _, raw_message, msg_index = chosen
        exception = True
        bare_code = None
    else:
        where = None
        exc_entry = next((entry for entry in indexed if _PY_EXC_LINE.match(entry[1])), None)
        if exc_entry is not None:
            msg_index, raw_message, _ = exc_entry
            exception = True
            bare_code = None
        else:
            bare_entry = next(((entry, _BARE_MYSQL_PREFIX.match(entry[2])) for entry in indexed
                               if _BARE_MYSQL_PREFIX.match(entry[2])), None)
            if bare_entry is None:
                return None
            (msg_index, raw_message, _), bare_match = bare_entry
            exception = False
            bare_code = int(bare_match.group(1))

    # Provenance and numeric codes come only from a single top-level summary's
    # own prefix (mysqlsh.Error / mysqlsh.DBError, or bare initial
    # "MySQL Error N" from src/mysqlsh/main.cc:633-645). Embedded numbers in
    # exception bodies are data and never supply a code.
    summary_raw = " ".join(raw_message.split())
    if ambiguous_blocks:
        source, typed_code = "unknown", None
    else:
        shell_typed = _PY_SHELL_TYPED.match(summary_raw)
        mysql_typed = _PY_MYSQL_TYPED.match(summary_raw)
        if shell_typed:
            source, typed_code = "mysqlsh", int(shell_typed.group(1))
        elif mysql_typed:
            source, typed_code = "mysql", int(mysql_typed.group(1))
        elif bare_code is not None:
            source, typed_code = "mysql", bare_code
        else:
            source, typed_code = "unknown", None
    code = typed_code if typed_code is not None else 0
    info = {"source": source, "code": typed_code, "line": where, "stage": "unknown"}

    message = display_for(raw_message, msg_index, want_traceback=bool(blocks))
    message = re.sub(r"^ERROR:\s*", "", message.strip())
    if where is None and bare_code is not None and not exception and not ambiguous_blocks and bare_code in CONNECT_ERRORS:
        # src/mysqlsh/main.cc:633-645 prints this bare database error when
        # opening the first session fails. An AdminAPI-wrapped connect error
        # can occur after earlier steps ran and proves no such thing.
        return _ShellText("ERROR %d: %s" % (code, message),
                          error_info=dict(info, source="mysql", code=code, stage="connection"))
    if where is None:
        # A number alone does not prove that the first statement failed. Do
        # not synthesize the ERROR/line framing used for definite outcomes,
        # or let embedded server text supply that framing to the parsers.
        message = _scrub_location_framing(message)
        if not message:
            return _ShellText("The statement location and outcome are unknown.", error_info=info)
        return _ShellText("%s; the statement location and outcome are unknown." % message, error_info=info)
    return _ShellText("ERROR %d at line %d: %s" % (code, where, message), error_info=info)


class ShellWriter(object):
    """*conn* whose ``run_write`` runs MySQL Shell instead of the mysql client
    (every other attribute is the connection's)."""

    def __init__(self, conn, shell, progress=None):
        from .reviewed_writes import Refusal
        if getattr(conn, "ssh_host", None):
            raise Refusal("MySQL Shell changes are not run over an SSH connection: MySQL Shell would "
                          "connect to the other members directly, outside the tunnel, with this connection's "
                          "user and password; nothing was sent.", "shell_unavailable")
        mode = (getattr(conn, 'ssl_mode', None) or 'PREFERRED').upper()
        if mode == 'VERIFY_IDENTITY':
            raise Refusal('MySQL Shell changes are not offered when TLS mode is VERIFY_IDENTITY: '
                          'MySQL Shell checks the certificate authority on its sessions to other members, '
                          'not their host names. Use VERIFY_CA, or run the change in MySQL Shell. '
                          'Nothing was sent.', "shell_unavailable")
        if mode == 'REQUIRED':
            raise Refusal('MySQL Shell changes are not offered when TLS mode is REQUIRED without CA '
                          'verification: MySQL Shell falls back to PREFERRED on its sessions to other '
                          'members. Use VERIFY_CA, or run the change in MySQL Shell. Nothing was sent.',
                          "shell_unavailable")
        self._conn = conn
        self._progress = progress
        self.stdout = ""
        self.stderr = ""
        self._shell = dict(shell or {})
        if not self._shell.get("path"):
            raise Refusal("MySQL Shell (mysqlsh) is not installed here, so nothing was sent.", "shell_unavailable")

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def argv(self, defaults):
        """The MySQL Shell command line after the option file: Python mode, no
        prompts (--no-wizard), nothing printed at start."""
        from .lifecycle import _shell_plugin_flags
        return defaults + _shell_plugin_flags(self._shell) + ["--py", "--no-wizard", "--quiet-start=2"]

    def run_write(self, script, extra_flags=None, timeout=None, idle_timeout=None):
        from . import dbops, lifecycle
        from .connection_groups import ProfileReadError
        from .connector import _run_bounded, checked_shell_program
        from .reviewed_writes import Refusal
        # Consent precedes all credential access and is checked again at spawn
        # after option-file creation and executable validation may have waited.
        guard = getattr(self._conn, "_login_guard", None)
        if guard is not None:
            guard()
        script = script or ""
        guarded_identity = _check_clusterset_script(script, self._shell)
        clusterset_identity = guarded_identity["adminapi"] if guarded_identity is not None else None
        if not _has_guard_ack(script):
            raise Refusal(
                "MySQL Shell scripts must start with the derived identity guard acknowledgement. "
                "Nothing was sent. Review again.",
                "identity_unavailable",
            )
        _probe_instance_target(self._conn, script)
        password = getattr(self._conn, "password", None)
        progress_pattern = _multiline_progress_pattern(password)
        guard_token = _GUARD_OK_PREFIX + secrets.token_hex(16)
        guard_bytes = guard_token.encode("ascii")
        prefix_bytes = _GUARD_OK_PREFIX.encode("ascii")
        guard_seen = False
        guard_prefix_seen = False
        guard_tail = bytearray()
        prefix_tail = bytearray()
        pending = {"stdout": bytearray(), "stderr": bytearray()}
        dropping = {"stdout": False, "stderr": False}
        started = False
        groups = getattr(self._conn, "_tool_groups", None)

        def spawned():
            nonlocal started
            started = True

        def shutdown_error(stdout=b"", stderr=b""):
            from .clusterset_execution import SHELL_SHUTDOWN_MESSAGE
            clean_stdout = _strip_guard_token(stdout.decode("utf-8", "replace"), guard_token)
            self.stdout = _redact_shell_text(clean_stdout, password)
            self.stderr = _ShellText(_redact_shell_text(stderr.decode("utf-8", "replace"), password),
                                     error_info={"source": "workspace", "code": None,
                                                 "line": None, "stage": "shutdown"})
            record = getattr(self._conn, "_shell_shutdown_audit", None)
            if record is not None:
                record()
            error = ConnectorError(SHELL_SHUTDOWN_MESSAGE)
            error.guarded_unknown = True
            return error

        def output(stream, chunk):
            nonlocal guard_seen, guard_prefix_seen
            if stream == "stdout":
                # Scan the complete live stdout byte stream before any display
                # line cap or tail retention can drop the guard line.
                if not guard_seen:
                    window = bytes(guard_tail) + chunk
                    if guard_bytes in window:
                        guard_seen = True
                        guard_prefix_seen = True
                        guard_tail.clear()
                        prefix_tail.clear()
                    else:
                        keep = len(guard_bytes) - 1
                        guard_tail[:] = window[-keep:] if keep > 0 else b""
                if not guard_prefix_seen:
                    pwindow = bytes(prefix_tail) + chunk
                    if prefix_bytes in pwindow:
                        guard_prefix_seen = True
                        prefix_tail.clear()
                    else:
                        pkeep = len(prefix_bytes) - 1
                        prefix_tail[:] = pwindow[-pkeep:] if pkeep > 0 else b""
            if self._progress is None or not hasattr(self._progress, "emit"):
                return
            pending[stream].extend(chunk)
            while b"\n" in pending[stream]:
                line, _, rest = pending[stream].partition(b"\n")
                pending[stream][:] = rest
                if stream == "stdout" and line.rstrip(b"\r") == guard_bytes:
                    continue
                if dropping[stream] or len(line) > 8192:
                    dropping[stream] = False
                    self._progress.emit("[Long MySQL Shell progress line omitted]", stream)
                    continue
                decoded = line.decode("utf-8", "replace")
                if stream == "stdout":
                    decoded = decoded.replace(guard_token, "")
                clean = _redact_shell_progress_line(decoded, password, progress_pattern)
                self._progress.emit(clean, stream)
            if len(pending[stream]) > 8192:
                # Do not publish fragments: a password can cross a chunk.
                pending[stream].clear()
                dropping[stream] = True
        tool = {"name": "mysqlsh", "path": self._shell["path"], "engine": "mysql"}
        try:
            with contextlib.ExitStack() as stack:
                argv, env = stack.enter_context(lifecycle._credentials(_connection(self._conn), tool))
                # Pass the per-run guard value only in the child environment,
                # never in the reviewed script or command-line arguments.
                env = dict(env, **{GUARD_OK_ENV: guard_token})
                if guarded_identity is not None and guarded_identity.get("target_instance") is not None:
                    # No secret enters the reviewed script, argv, output or
                    # environment. Only this private file's path is exported.
                    credential_dir = stack.enter_context(tempfile.TemporaryDirectory(prefix="myflames-shell-target-"))
                    os.chmod(credential_dir, 0o700)
                    path = os.path.join(credential_dir, "password.json")
                    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        json.dump(password or "", handle, ensure_ascii=True)
                    env = dict(env, MYFLAMES_SHELL_PASSWORD_FILE=path)
                argv[0] = checked_shell_program(self._shell["path"], self._shell.get("realpath"))
                command = self.argv(argv)
                lifecycle._require_shell_python_mode(command)
                if guard is not None:
                    guard()
                    self._conn._group_login_started = True
                stream_args = {"on_output": output}
                if idle_timeout is not None:
                    stream_args["idle_timeout"] = idle_timeout
                if groups is not None:
                    stream_args["tool_groups"] = groups
                proc = _run_bounded(command, timeout or 120, input=script.encode("utf-8"),
                                    env=env, kill_tree=True, on_spawn=spawned, **stream_args)
        except subprocess.TimeoutExpired as exc:
            if started and groups is not None and groups.closed:
                raise shutdown_error(exc.output or b"", exc.stderr or b"") from None
            # Only idle-enabled calls retain bounded timeout output. Redact
            # before exposing it; incomplete output is never status evidence.
            clean_stdout = _strip_guard_token((exc.output or b"").decode("utf-8", "replace"), guard_token)
            self.stdout = _redact_shell_text(clean_stdout, password)
            self.stderr = _redact_shell_text((exc.stderr or b"").decode("utf-8", "replace"), password)
            if getattr(exc, "idle_timeout", None) is not None:
                error = ConnectorError("MySQL Shell produced no output for %ss; the client was stopped and "
                                       "the outcome is unknown." % exc.idle_timeout)
            else:
                error = ConnectorError("MySQL Shell timed out after %ss; the outcome is unknown." % (timeout or 120))
            error.guarded_unknown = True
            raise error from None
        except (Refusal, ProfileReadError):
            raise
        except (ConnectorError, ValueError, OSError) as exc:
            if started and groups is not None and groups.closed:
                raise shutdown_error(getattr(exc, "output", None) or b"",
                                     getattr(exc, "stderr", None) or b"") from None
            message = _redact_shell_text(str(exc), password)
            if not started:
                # Includes option-file writes, executable validation, Python
                # mode enforcement and a failed Popen. Message wording is not
                # proof of a no-send.
                raise Refusal("MySQL Shell could not be started (%s). Nothing was sent." % message,
                              "shell_unavailable") from None
            # In particular, credential cleanup can fail after Shell ran.
            # Never let local exception text (including a file path) supply
            # the server ERROR/line framing used to prove an unsent refusal.
            message = re.sub(r"\bERROR(?=\s+\d)", "error code", message, flags=re.I)
            message = re.sub(r"\bat line(?=\s+\d)", "at input line", message, flags=re.I)
            error = ConnectorError("MySQL Shell failed after starting (%s); the outcome is unknown." % message)
            error.guarded_unknown = True
            raise error from None
        if started and groups is not None and groups.closed:
            # Shutdown can kill the group just as the last pipe closes. A
            # signal or even a zero exit is not a fully observed completion.
            raise shutdown_error(proc.stdout or b"", proc.stderr or b"")
        raw_stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
        raw_stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
        if guard_token in raw_stdout:
            guard_seen = True
            guard_prefix_seen = True
        elif _GUARD_OK_PREFIX in raw_stdout:
            guard_prefix_seen = True
        stdout = _strip_guard_token(raw_stdout, guard_token)
        line = error_text(raw_stderr, "", password=password) if proc.returncode > 0 else None
        raw_error_info = getattr(line, "error_info", None)
        error_info = dict(raw_error_info) if raw_error_info is not None else None
        for stream in pending:
            if pending[stream]:
                output(stream, b"\n")
        if proc.returncode < 0:
            self.stdout = _redact_shell_text(stdout, password)
            self.stderr = _ShellText(_redact_shell_text(raw_stderr, password), error_info=error_info)
            error = ConnectorError("MySQL Shell was stopped (signal %d); the outcome is unknown." % -proc.returncode)
            error.guarded_unknown = True
            raise error
        if guard_prefix_seen and not guard_seen:
            # The fixed guard prefix appeared without this run's per-run value:
            # neither success nor "nothing was sent" is established.
            self.stdout = _redact_shell_text(stdout, password)
            info = {"source": "unknown", "code": None, "line": None, "stage": "unknown"}
            self.stderr = _ShellText(_redact_shell_text(raw_stderr, password), error_info=info)
            error = ConnectorError(
                "MySQL Shell exited %d with an unmatched guard acknowledgement; the outcome is unknown."
                % proc.returncode
            )
            error.guarded_unknown = True
            raise error
        if proc.returncode > 0:
            if not guard_seen:
                # Complete stdout from a self-exited nonzero process lacked both
                # the per-run guard value and its prefix: line 2 never ran.
                self.stdout = _redact_shell_text(stdout, password)
                if error_info is not None and error_info["stage"] == "connection":
                    self.stderr = _ShellText(_redact_shell_text(raw_stderr, password), error_info=error_info)
                    error = ConnectorError(_redact_shell_text("mysqlsh exited %d: %s" % (proc.returncode, line),
                                                              password))
                    error.shell_not_connected = True
                    raise error
                info = (dict(error_info) if error_info is not None else
                        {"source": "unknown", "code": None, "line": 1, "stage": "identity_guard"})
                info["stage"] = "identity_guard"
                self.stderr = _ShellText(_redact_shell_text(raw_stderr, password), error_info=info)
                if _is_guard_mismatch(raw_stderr):
                    refusal = Refusal(dbops.TARGET_IDENTITY_MISMATCH, "identity_mismatch")
                    refusal.guard_sent = True
                    raise refusal
                detail = re.sub(r"\AERROR\s+\d{1,10}(?:\s+at line\s+\d{1,10})?:\s*", "", str(line)).strip() \
                    if line else ""
                detail = re.sub(r";\s*the statement location and outcome are unknown\.\Z", "", detail).strip()
                if not detail:
                    detail = "MySQL Shell exited %d before the identity check completed" % proc.returncode
                refusal = Refusal(
                    "The identity check could not run: %s. Nothing was sent. Refresh and review again."
                    % detail.rstrip("."),
                    "identity_unavailable",
                )
                refusal.guard_sent = True
                raise refusal
            # The per-run guard value appeared on stdout: the guard passed
            # and the reviewed action may have started. Even a located, coded
            # exception cannot prove that none of its internal steps ran.
            self.stdout = _redact_shell_text(stdout, password)
            if line is None:
                self.stderr = _ShellText(_redact_shell_text(raw_stderr, password), error_info=None)
                error = ConnectorError("MySQL Shell exited %d without an error message; the outcome is unknown."
                                       % proc.returncode)
                error.guarded_unknown = True
                raise error
            if error_info is None or error_info["stage"] == "connection" or error_info["line"] in (None, 1):
                info = (dict(error_info) if error_info is not None else
                        {"source": "unknown", "code": None, "line": None, "stage": "unknown"})
                info["stage"] = "unknown"
                info["line"] = None
                self.stderr = _ShellText(_redact_shell_text(raw_stderr, password), error_info=info)
                detail = re.sub(r"\AERROR\s+\d{1,10}(?:\s+at line\s+\d{1,10})?:\s*", "", str(line)).strip()
                detail = re.sub(r";\s*the statement location and outcome are unknown\.\Z", "", detail).strip()
                detail = _scrub_location_framing(detail)
                error = ConnectorError(_redact_shell_text(
                    "mysqlsh exited %d: %s; the statement location and outcome are unknown."
                    % (proc.returncode, detail), password))
                error.guarded_unknown = True
                raise error
            error_info["stage"] = "adminapi"
            self.stderr = _ShellText(_redact_shell_text(raw_stderr, password), error_info=error_info)
            error = ConnectorError(_redact_shell_text("mysqlsh exited %d: %s" % (proc.returncode, line), password))
            error.guarded_unknown = True
            raise error
        if not guard_seen:
            # Exit 0 without the per-run guard value is never success.
            self.stdout = _redact_shell_text(stdout, password)
            info = {"source": "unknown", "code": None, "line": None, "stage": "unknown"}
            self.stderr = _ShellText(_redact_shell_text(raw_stderr, password), error_info=info)
            error = ConnectorError("MySQL Shell exited 0 without the guard acknowledgement; the outcome is unknown.")
            error.guarded_unknown = True
            raise error
        self.stdout = _status_output(stdout, password, clusterset_identity)
        self.stderr = _ShellText(_redact_shell_text(raw_stderr, password), error_info=error_info)
        return self.stdout
