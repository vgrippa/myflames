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
its extended status. The action reuses that object. A mismatch raises
``RuntimeError("MYFLAMES_IDENTITY_MISMATCH")`` and is a refusal with no action
sent. The account comes from a 0600 option file on argv, as for every other
tool myflames runs (lifecycle._credentials): never a URI, an environment
variable or the command line. The Shell runs with an empty temporary HOME and
MYSQLSH_USER_CONFIG_HOME, so no user startup script or saved credential takes
part.

Errors are reported in the shape reviewed_writes reads (``ERROR <n> at line
<l>: <message>``):

* the Shell could not connect or log in (no statement ran): the MySQL error
  number without a line, so the send is "failed: nothing was sent";
* an exception from a statement: MySQL Shell's own number (``Shell Error (n)``)
  or the server's (``MySQL Error (n)``), else 0 (an exception without a
  number), at that statement's line. The Cluster place then reads the cluster
  again (verify_on_error) and reports "partial" when anything it can see
  changed, because an AdminAPI operation can fail after some of its steps ran;
* a time limit or a Shell that ended without an exception: no number, so the
  outcome is unknown.
"""
import contextlib
import json
import math
import os
import re
import subprocess
import tempfile

from .connector import ConnectorError

#: Errors MySQL Shell prints when it cannot open its first session: nothing ran.
#: (2006 and 2013, a lost connection, are left out: a session may have run.)
CONNECT_ERRORS = (1044, 1045, 1130, 2002, 2003, 2005, 2026, 2059, 2061)
_PY_TRACEBACK = re.compile(r"Traceback \(most recent call last\):\r?")
_PY_STDIN_FRAME = re.compile(r'  File "<string>", line ([0-9]+), in <module>\r?')
_PY_SYNTAX_FRAME = re.compile(r'  File "<string>", line ([0-9]+)\r?')
_PY_ANY_FRAME = re.compile(r'  File "[^\r\n]+", line [0-9]+, in [^\r\n]+\r?')
_PY_FRAME_DETAIL = re.compile(r'(?:    [^\r\n]*|  \[Previous line repeated [0-9]+ more times\])\r?')
_PY_SYNTAX_EXC = re.compile(r"(?:SyntaxError|IndentationError|TabError)(?::|\r?\Z)")
_PY_EXC_LINE = re.compile(r"(?:[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)|SystemExit|KeyboardInterrupt)(?::|\Z)")
_PY_SHELL_TYPED = re.compile(r"^mysqlsh\.Error: Shell Error \((\d+)\):")
_PY_MYSQL_TYPED = re.compile(r"^mysqlsh\.DBError: MySQL Error \((\d+)\):")
_SHELL_CODE = re.compile(r"Shell Error \((\d+)\)")
_MYSQL_CODE = re.compile(r"MySQL Error \(?(\d+)\)?")
_ANSI = re.compile(r"(?:\x1b|\\u001[bB]|\\x1[bB])\[[0-9;?]*[ -/]*[@-~]")
# Consume an unterminated run once, including a dangling backslash. Requiring
# a closing quote retries the same escaped suffix from each quote, quadratically.
_JSON_STRING = re.compile(r'"(?:[^"\\\r\n]|\\[^\r\n])*(?:"|\\?(?=[\r\n]|\Z))')
IDENTITY_MISMATCH_MARKER = "MYFLAMES_IDENTITY_MISMATCH"
_INSTANCE_MARKER = "r'myflames:instance "
_CLUSTERSET_MARKER = "r'myflames:clusterset "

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


def _redact_shell_text(text, password):
    """Redact JSON-escaped secrets in keys/values as well as ordinary text.

    Work on complete JSON string tokens so quotes, backslashes, Unicode and
    escaped slashes have the same meaning as the password. This also works
    on a pretty-printed status line and on malformed JSON with valid string
    tokens, without interpreting the output as instructions.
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
    return dbops.redact(text, password)


def py_literal(value, sort_keys=False):
    """Strict JSON-compatible value as a single-line pure-ASCII Python literal.

    Never concatenates untrusted text into code. Escapes '<' as \\u003c and
    uses \\uXXXX / \\UXXXXXXXX escapes so newlines, U+2028, NUL, quotes,
    triple quotes, backslashes and non-BMP characters round-trip byte-exact
    in Python 3.
    """
    if value is None:
        return "None"
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite numbers are not valid JSON values.")
        return repr(value)
    if isinstance(value, str):
        out = ['"']
        for ch in value:
            code = ord(ch)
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
        out.append('"')
        return "".join(out)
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
    return ["; ".join(guard)]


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


def _parse_python_tracebacks(physical_lines):
    """Find CPython traceback and syntax-error blocks referencing <string>.

    mysqlsh --py runs stdin via PyRun_StringFlags(..., Py_file_input) and calls
    PyErr_Print() on failure (mysqlshdk/scripting/python_context.cc:752-758),
    emitting ``Traceback (most recent call last):`` followed by
    ``  File "<string>", line <n>, in <module>`` frames and the adjacent
    exception line, or ``  File "<string>", line <n>`` for a SyntaxError.
    Only physical lines matched in full supply a location; blank or progress
    lines break adjacency between frames and the exception line.
    """
    blocks = []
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
            if stdin_line is not None:
                exc_line = ""
                if j < total:
                    raw = physical_lines[j]
                    stripped = raw.rstrip("\r")
                    if (stripped and not stripped[0].isspace() and
                            not re.match(r"(?:NOTE|WARNING|INFO):", stripped, re.I) and
                            _PY_EXC_LINE.match(stripped)):
                        exc_line = " ".join(stripped.split())
                blocks.append((stdin_line, exc_line))
                index = j + (1 if exc_line else 0)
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
                    blocks.append((int(syntax.group(1)), " ".join(raw.split())))
                    index = j + 1
                    continue
        index += 1
    return blocks


def _ends_with_identity_mismatch(stderr):
    """True only when the final non-empty stderr line is the guard's RuntimeError."""
    text = _ANSI.sub("", stderr or "")
    for raw in reversed(text.split("\n")):
        cleaned = raw.rstrip("\r").strip()
        if cleaned:
            return cleaned == "RuntimeError: " + IDENTITY_MISMATCH_MARKER
    return False


def error_text(stderr, stdout=""):
    """The error reviewed_writes reads, using stderr exception evidence only.

    stdout contains AdminAPI progress and may echo instance or cluster names.
    Neither a statement location nor an exception number can come from it.
    """
    text = _ANSI.sub("", stderr or "")
    # Split physical output lines only. Unicode separators in an echoed
    # server label must not change which exception is adjacent to a traceback.
    physical_lines = text.split("\n")
    raw_lines = [" ".join(raw.split()) for raw in physical_lines]
    lines = [line for line in raw_lines if line and not re.match(r"(?:NOTE|WARNING|INFO):", line, re.I)]
    if not lines:
        return None
    blocks = _parse_python_tracebacks(physical_lines)
    if blocks:
        # Once execution reaches line > 1, a later embedded traceback claiming
        # line 1 inside a server error message cannot override that location.
        later = [block for block in blocks if block[0] > 1]
        where, message = (later or blocks)[-1]
        shell_code = None
        mysql_code = None
        exception = bool(message)
    else:
        where = None
        shell_code = next((int(m.group(1)) for m in map(_SHELL_CODE.search, lines) if m), None)
        mysql_code = next((int(m.group(1)) for m in map(_MYSQL_CODE.search, lines) if m), None)
        exception = any(_PY_EXC_LINE.match(line) for line in lines)
        if shell_code is None and mysql_code is None and not exception:
            return None
        message = next((line for line in lines if _PY_SHELL_TYPED.match(line) or _PY_MYSQL_TYPED.match(line)), None)
        if message is None:
            message = next((line for line in lines if _SHELL_CODE.search(line) or _MYSQL_CODE.search(line)), None)
        if message is None:
            message = next((line for line in lines if _PY_EXC_LINE.match(line)), None)
        message = message if message is not None else lines[0]
    # Provenance comes only from the Python exception prefix formatted by
    # mysqlsh.Error / mysqlsh.DBError (python/packages/mysqlsh/__init__.py:40-55;
    # scripting/python_context.cc:1043-1052). Embedded numbers in a RuntimeError
    # or server text do not establish provenance.
    shell_typed = _PY_SHELL_TYPED.match(message)
    mysql_typed = _PY_MYSQL_TYPED.match(message)
    if shell_typed:
        source, typed_code = "mysqlsh", int(shell_typed.group(1))
    elif mysql_typed:
        source, typed_code = "mysql", int(mysql_typed.group(1))
    else:
        source, typed_code = "unknown", None
    if typed_code is not None:
        code = typed_code
    else:
        # An uncoded exception can mention several numbers; its final cause wins.
        message_codes = [(match, kind) for pattern, kind in ((_SHELL_CODE, "mysqlsh"), (_MYSQL_CODE, "mysql"))
                         for match in pattern.finditer(message)]
        last = max(message_codes, key=lambda item: item[0].start()) if message_codes else None
        code = int(last[0].group(1)) if last else 0
    info = {"source": source, "code": typed_code, "line": where, "stage": "unknown"}
    message = re.sub(r"^ERROR:\s*", "", message.strip())
    if (where is None and shell_code is None and code in CONNECT_ERRORS and not exception and
            re.match(r"^MySQL Error %d\b" % code, message)):
        # src/mysqlsh/main.cc:633-645 prints this bare database error when
        # opening the first session fails. An AdminAPI-wrapped connect error
        # can occur after earlier steps ran and proves no such thing.
        return _ShellText("ERROR %d: %s" % (code, message),
                          error_info=dict(info, source="mysql", code=code, stage="connection"))
    if where is None:
        # A number alone does not prove that the first statement failed. Do
        # not synthesize the ERROR/line framing used for definite outcomes,
        # or let embedded server text supply that framing to the parsers.
        message = re.sub(r"\bERROR(\s+\d+)", r"error\1", message)
        message = re.sub(r"\bat line(\s+\d+)\b", r"at input line\1", message)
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
        guarded_identity = _check_clusterset_script(script or "", self._shell)
        clusterset_identity = guarded_identity["adminapi"] if guarded_identity is not None else None
        _probe_instance_target(self._conn, script or "")
        password = getattr(self._conn, "password", None)
        pending = {"stdout": bytearray(), "stderr": bytearray()}
        dropping = {"stdout": False, "stderr": False}
        started = False
        groups = getattr(self._conn, "_tool_groups", None)

        def spawned():
            nonlocal started
            started = True

        def shutdown_error(stdout=b"", stderr=b""):
            from .clusterset_execution import SHELL_SHUTDOWN_MESSAGE
            self.stdout = _redact_shell_text(stdout.decode("utf-8", "replace"), password)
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
            if self._progress is None or not hasattr(self._progress, "emit"):
                return
            pending[stream].extend(chunk)
            while b"\n" in pending[stream]:
                line, _, rest = pending[stream].partition(b"\n")
                pending[stream][:] = rest
                if dropping[stream] or len(line) > 8192:
                    dropping[stream] = False
                    self._progress.emit("[Long MySQL Shell progress line omitted]", stream)
                    continue
                clean = _redact_shell_text(line.decode("utf-8", "replace"), password)
                self._progress.emit(clean, stream)
            if len(pending[stream]) > 8192:
                # Do not publish fragments: a password can cross a chunk.
                pending[stream].clear()
                dropping[stream] = True
        tool = {"name": "mysqlsh", "path": self._shell["path"], "engine": "mysql"}
        try:
            with contextlib.ExitStack() as stack:
                argv, env = stack.enter_context(lifecycle._credentials(_connection(self._conn), tool))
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
                if guard is not None:
                    guard()
                    self._conn._group_login_started = True
                stream_args = {"on_output": output} if self._progress is not None else {}
                if idle_timeout is not None:
                    stream_args["idle_timeout"] = idle_timeout
                if groups is not None:
                    stream_args["tool_groups"] = groups
                proc = _run_bounded(self.argv(argv), timeout or 120, input=(script or "").encode("utf-8"),
                                    env=env, kill_tree=True, on_spawn=spawned, **stream_args)
        except subprocess.TimeoutExpired as exc:
            if started and groups is not None and groups.closed:
                raise shutdown_error(exc.output or b"", exc.stderr or b"") from None
            # Only idle-enabled calls retain bounded timeout output. Redact
            # before exposing it; incomplete output is never status evidence.
            self.stdout = _redact_shell_text((exc.output or b"").decode("utf-8", "replace"), password)
            self.stderr = _redact_shell_text((exc.stderr or b"").decode("utf-8", "replace"), password)
            if getattr(exc, "idle_timeout", None) is not None:
                raise ConnectorError("MySQL Shell produced no output for %ss; the client was stopped and "
                                     "the outcome is unknown." % exc.idle_timeout) from None
            raise ConnectorError("MySQL Shell timed out after %ss; the outcome is unknown." % (timeout or 120)) \
                from None
        except (Refusal, ProfileReadError):
            raise
        except (ConnectorError, ValueError, OSError) as exc:
            if started and groups is not None and groups.closed:
                raise shutdown_error(getattr(exc, "output", None) or b"",
                                     getattr(exc, "stderr", None) or b"") from None
            message = dbops.redact(str(exc), password)
            if not started:
                # Includes option-file writes, executable validation and a
                # failed Popen. Message wording is not proof of a no-send.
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
        stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
        self.stdout = _status_output(stdout, password, clusterset_identity)
        line = error_text(stderr, stdout) if proc.returncode > 0 else None
        error_info = getattr(line, "error_info", None)
        if error_info is not None:
            error_info = dict(error_info)
            if clusterset_identity is not None and error_info["line"] == 1:
                error_info["stage"] = "identity_guard"
            elif error_info["line"] is not None and error_info["line"] > 1:
                # A call site says which AdminAPI call failed, never which
                # internal step ran. An account refresh may precede the
                # first metadata mutation (cluster_set_impl.cc:2556,2586).
                error_info["stage"] = "adminapi"
        self.stderr = _ShellText(_redact_shell_text(stderr, password), error_info=error_info)
        for stream in pending:
            if pending[stream]:
                output(stream, b"\n")
        if proc.returncode < 0:
            raise ConnectorError("MySQL Shell was stopped (signal %d); the outcome is unknown." % -proc.returncode)
        if proc.returncode != 0:
            if (line and line.startswith("ERROR 0 at line 1:") and IDENTITY_MISMATCH_MARKER in line and
                    _ends_with_identity_mismatch(stderr)):
                # Only the guard's first-line exception proves AdminAPI was
                # never called. A later exception must retain its outcome.
                raise Refusal(dbops.TARGET_IDENTITY_MISMATCH, "identity_mismatch")
            if line is None:
                raise ConnectorError("MySQL Shell exited %d without an error message; the outcome is unknown."
                                     % proc.returncode)
            raise ConnectorError(_redact_shell_text("mysqlsh exited %d: %s" % (proc.returncode, line), password))
        return self.stdout
