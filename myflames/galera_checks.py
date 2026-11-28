# Copyright 2026 Vinicius Grippa / myflames contributors
# SPDX-License-Identifier: Apache-2.0
"""Galera configuration checks: judge a node's global variables, and optionally
its user tables, and return findings compatible with cluster.py plus separate
informational notes.

:func:`config_findings` is pure: no SQL, no state. The caller passes the
engine (``mariadb`` or ``mysql``), the product name from
:func:`myflames.server_info.product_identity` (for example "Percona XtraDB
Cluster"), the version string, the global variables as strings (PXC 8.0 and
8.4 have no global ``wsrep_on``: it is session-only there), optionally the
user tables as ``{"schema", "name", "engine", "has_primary_key"}`` rows (with
optional ``"has_promotable_unique_key"`` as ``bool`` or ``None`` for Percona
XtraDB Cluster unique-index promotion), and
optionally wsrep status variables (used to recognize a MariaDB node whose
global ``wsrep_on`` is OFF while a loaded provider is still connected, and to
qualify incoming replication by component and readiness).

Return value: ``{"findings": [...], "notes": [...]}``.

* Each finding is ``{"id", "status", "title", "text", "setting"}`` with status
  ``watch`` or ``problem`` only (matching ``cluster.STATUSES`` and
  ``cluster._RANK``).
* Each note is ``{"id", "text", "setting"}`` for informational observations
  and withheld judgments when a required variable is absent or invalid.

``RULES`` names every rule in one line, like health.py. Runtime values are
judged as observed regardless of what startup checks permit (for example,
raising ``wsrep_slave_threads`` or ``pxc_strict_mode`` at runtime, or changing
global ``binlog_format`` in a session with ``wsrep_on`` OFF). Engine source
citations live in code comments (mariadb-server 13.0 trunk,
percona-xtradb-cluster 8.4, percona-xtradb-cluster-8.0).
"""
import re

from . import server_info

#: One line per rule, like health.py's RULES.
RULES = {
    "wsrep_off": ("problem when MariaDB global wsrep_on is OFF while a loaded Galera provider "
                  "stays connected (new sessions inherit wsrep_on OFF and write locally without "
                  "replicating); note when unreadable"),
    "sst_blocks_donor": ("watch when wsrep_sst_method is rsync or rsync_wan (on MariaDB or non-PXC "
                         "MySQL Galera): the donor stops writes for the whole transfer"),
    "pxc_strict_mode": ("watch when pxc_strict_mode is DISABLED or PERMISSIVE (ENFORCING checks are "
                        "off or only warn); note when MASTER (keeps ENFORCING but allows four things) "
                        "or when unreadable"),
    "non_innodb_tables": ("problem when non-InnoDB writes fail or can stay unreplicated (PXC "
                          "ENFORCING/MASTER refuses checked first-table DML but omits multi-table "
                          "DELETE and non-first tables in multi-table UPDATE; MariaDB global "
                          "wsrep_on OFF or missing REPLICATE_MYISAM/ARIA); watch when MyISAM or "
                          "Aria replicates through total order isolation without certification for "
                          "sessions with replication enabled (MariaDB requires both global and "
                          "session wsrep_on ON); note when dependent settings are unreadable"),
    "no_primary_key_certify": ("InnoDB tables without a primary key: problem when PXC ENFORCING/MASTER "
                               "rejects checked DML before certification (requires "
                               "has_promotable_unique_key=False) or wsrep_certify_nonPK is OFF "
                               "(error 1213); watch when wsrep_certify_nonPK is ON (full-row hash "
                               "fallback); note when PXC promotes a suitable non-NULL unique index "
                               "or when dependent settings or promotion metadata are absent or "
                               "unreadable"),
    "wsrep_mode_required_pk": ("note when a MariaDB 10.6+ node's wsrep_mode lacks "
                               "REQUIRED_PRIMARY_KEY or when wsrep_mode is unreadable"),
    "autoinc_lock_mode": ("problem for unsafe runtime combinations (multiple appliers with mode != 2 "
                          "on MariaDB, MySQL Galera or PXC in any strict mode, or PXC "
                          "ENFORCING/MASTER with mode != 2); watch for single-applier PXC "
                          "PERMISSIVE with mode != 2; note for single-applier MariaDB/MySQL "
                          "Galera/PXC DISABLED or unreadable settings"),
    "binlog_format": ("problem when global binlog_format is not ROW (can be changed at runtime in a "
                      "session with wsrep_on OFF); note when binlog_format is unreadable"),
    "applier_threads": ("note only: report the applier thread count under the server's variable name "
                        "(wsrep_slave_threads on MariaDB, wsrep_applier_threads on PXC)"),
}

# MariaDB builds may prepend the "5.5.5-" replication handshake prefix before
# the real 10.x/11.x version (same handling as server_info.unsupported_version_note).
_VERSION = re.compile(r"^\s*(?:5\.5\.5-)?(\d+)\.(\d+)")
_INT_RE = re.compile(r"^[+-]?\d+$")

#: MariaDB wsrep_mode Sys_var_set flags (mariadb-server/sql/sys_vars.cc:6631-6642).
_MARIADB_WSREP_MODES = frozenset((
    "STRICT_REPLICATION",
    "BINLOG_ROW_FORMAT_ONLY",
    "REQUIRED_PRIMARY_KEY",
    "REPLICATE_MYISAM",
    "REPLICATE_ARIA",
    "DISALLOW_LOCAL_GTID",
    "BF_ABORT_MARIABACKUP",
    "APPLIER_SKIP_FK_CHECKS_IN_IST",
))

#: Non-InnoDB engines MariaDB replicates through total order isolation when the
#: matching wsrep_mode flag and global and session wsrep_on are on
#: (mariadb-server/sql/wsrep_mysqld.cc:1481-1532, sql/wsrep_mysqld.h:242).
_REPLICATE_FLAG = {"myisam": "REPLICATE_MYISAM", "aria": "REPLICATE_ARIA"}

#: PXC pxc_strict_mode enum values (percona-xtradb-cluster/sql/sys_vars.cc:8599-8606,
#: percona-xtradb-cluster-8.0/sql/sys_vars.cc:8821-8828).
_PXC_STRICT_MODES = frozenset(("DISABLED", "PERMISSIVE", "ENFORCING", "MASTER"))

#: Valid global binlog_format values (mariadb-server/sql/sys_vars.cc:710-719,
#: percona-xtradb-cluster/sql/sys_vars.cc:1452-1473).
_BINLOG_FORMATS = frozenset(("ROW", "STATEMENT", "MIXED"))

_MAX_NAMES = 10


def _parse_bool(mapping, key):
    """Return ('absent', None), ('valid', bool), or ('malformed', text)."""
    if key not in mapping or mapping[key] is None:
        return "absent", None
    value = mapping[key]
    if isinstance(value, bool):
        return "valid", value
    text = str(value).strip().upper()
    if text in ("ON", "1", "YES", "TRUE"):
        return "valid", True
    if text in ("OFF", "0", "NO", "FALSE"):
        return "valid", False
    return "malformed", text


def _parse_int(mapping, key, min_value=None, max_value=None):
    """Return ('absent', None), ('valid', int), or ('malformed', raw)."""
    if key not in mapping or mapping[key] is None:
        return "absent", None
    value = mapping[key]
    if isinstance(value, bool):
        return "malformed", str(value)
    raw = str(value).strip()
    if not _INT_RE.match(raw):
        return "malformed", raw
    num = int(raw)
    if (min_value is not None and num < min_value) or (max_value is not None and num > max_value):
        return "malformed", raw
    return "valid", num


def _parse_enum(mapping, key, allowed):
    """Return ('absent', None), ('valid', upper_str), or ('malformed', raw)."""
    if key not in mapping or mapping[key] is None:
        return "absent", None
    raw = str(mapping[key]).strip()
    upper = raw.upper()
    if upper in allowed:
        return "valid", upper
    return "malformed", raw


def _parse_wsrep_mode(mapping, key="wsrep_mode"):
    """Parse MariaDB's comma-separated wsrep_mode SET value.

    Empty string is a valid empty set (MariaDB default). Whitespace around
    commas is accepted; empty comma slots or unknown flags are malformed.
    """
    if key not in mapping or mapping[key] is None:
        return "absent", None
    raw = str(mapping[key]).strip()
    if raw == "":
        return "valid", frozenset()
    flags = set()
    for part in raw.split(","):
        token = part.strip().upper()
        if not token or token not in _MARIADB_WSREP_MODES:
            return "malformed", raw
        flags.add(token)
    return "valid", frozenset(flags)


def _parse_nonempty_lower(mapping, key):
    """Return ('absent', None), ('valid', lower_str), or ('malformed', '')."""
    if key not in mapping or mapping[key] is None:
        return "absent", None
    text = str(mapping[key]).strip().lower()
    if not text:
        return "malformed", ""
    return "valid", text


def _unreadable(setting, state, raw):
    """Plain phrase distinguishing absent, empty and invalid setting values."""
    if state == "absent":
        return "%s was not reported" % setting
    if raw == "":
        return "%s is empty" % setting
    return "%s has an invalid value" % setting


def _version_at_least(version, major, minor):
    match = _VERSION.match(str(version or ""))
    if not match:
        return False
    return (int(match.group(1)), int(match.group(2))) >= (major, minor)


def _is_pxc(engine, product, var):
    if engine == "mariadb":
        return False
    return product == server_info.PXC_PRODUCT or "pxc_strict_mode" in var


def _provider_loaded(var):
    """wsrep_provider names a library (not absent, empty, or 'none')."""
    provider = var.get("wsrep_provider")
    if provider is None:
        return False
    text = str(provider).strip()
    return bool(text) and text.lower() != "none"


def _provider_connected(stat):
    """True when wsrep status reports an active connection or cluster size."""
    if not stat:
        return False
    conn_state, conn_val = _parse_bool(stat, "wsrep_connected")
    if conn_state == "valid" and conn_val is True:
        return True
    size_state, size_val = _parse_int(stat, "wsrep_cluster_size", min_value=0)
    return size_state == "valid" and size_val > 0


def _galera_enabled(var, stat=None):
    """True for a Galera node: uses server_info.galera_enabled when present,
    else checks global wsrep_on (MariaDB) and wsrep_provider (PXC has no
    global wsrep_on: percona-xtradb-cluster/sql/sys_vars.cc:8384-8388).

    MariaDB allows SET GLOBAL wsrep_on=OFF without disconnecting a loaded
    provider (mariadb-server/sql/wsrep_var.cc:167-218; myflames/cluster.py:933-962),
    so wsrep_on=OFF with a loaded, connected provider is still checked.
    """
    helper = getattr(server_info, "galera_enabled", None)
    if helper is not None:
        if helper(var):
            return True
        return _provider_loaded(var) and _provider_connected(stat)
    on_state, on_val = _parse_bool(var, "wsrep_on")
    if on_state == "valid":
        if on_val:
            return True
        return _provider_loaded(var) and _provider_connected(stat)
    if on_state == "absent":
        return _provider_loaded(var)
    return _provider_loaded(var) and _provider_connected(stat)


def _finding(rule, status, title, text, setting):
    return {"id": rule, "status": status, "title": title, "text": text, "setting": setting}


def _note(rule, text, setting):
    return {"id": rule, "text": text, "setting": setting}


def _names(tables):
    """Up to _MAX_NAMES 'schema.name' strings, then a count when cut."""
    shown = ["%s.%s" % (t.get("schema"), t.get("name")) for t in tables[:_MAX_NAMES]]
    text = ", ".join(shown)
    if len(tables) > _MAX_NAMES:
        text += " and %d more" % (len(tables) - _MAX_NAMES)
    return text


def _count_word(tables, word):
    return "%d %s%s" % (len(tables), word, "" if len(tables) == 1 else "s")


def _check_wsrep_on(var, stat, findings, notes):
    """Report MariaDB global wsrep_on=OFF while a loaded provider stays connected.

    On MariaDB, SET GLOBAL wsrep_on=OFF leaves the loaded provider connected so
    the node can keep applying remote writes in a ready Primary component,
    while new sessions inherit wsrep_on=OFF (and SET SESSION wsrep_on=ON is
    refused while global wsrep_on is OFF: mariadb-server/sql/wsrep_var.cc:112-218).
    Table-opening replication
    checks and commit hooks are gated by WSREP(thd), which checks
    thd->variables.wsrep_on (mariadb-server/sql/wsrep_on.h:31-35,
    sql/sql_base.cc:4919, sql/wsrep_trans_observer.h:208). Existing sessions
    that connected while global wsrep_on was ON keep their session flag,
    but TOI also needs global WSREP_ON (sql/wsrep_mysqld.h:242).
    A connected provider alone is insufficient: s_connected explicitly sets
    non-Primary and wsrep_ready=false (sql/wsrep_server_service.cc:354-379).
    """
    state, on = _parse_bool(var, "wsrep_on")
    if state != "valid":
        notes.append(_note(
            "wsrep_off",
            "%s, so whether new sessions replicate to the cluster could not be checked."
            % _unreadable("wsrep_on", state, on),
            "wsrep_on"))
        return
    if on is False:
        conn_state, connected = _parse_bool(stat, "wsrep_connected")
        ready_state, ready = _parse_bool(stat, "wsrep_ready")
        component = str(stat.get("wsrep_cluster_status") or "").strip().lower()
        if (conn_state == "valid" and connected is True and component == "primary"
                and ready_state == "valid" and ready is True):
            incoming = ("This node reports wsrep_connected ON, a Primary component and wsrep_ready ON, "
                        "so it can receive and apply writes from that component.")
        else:
            incoming = "Provider connectivity alone does not establish replication from other nodes."
            if component in ("primary", "non-primary", "disconnected"):
                label = {"primary": "Primary", "non-primary": "non-Primary", "disconnected": "Disconnected"}
                incoming += " The reported component is %s." % label[component]
            if ready_state == "valid" and ready is False:
                incoming += " This node reports wsrep_ready OFF."
        findings.append(_finding(
            "wsrep_off", "problem",
            "Global wsrep_on is OFF",
            ("Global wsrep_on is OFF: new sessions inherit wsrep_on OFF "
             "(and cannot enable session wsrep_on while global wsrep_on is OFF), so their writes "
             "stay local and can diverge from the cluster. Existing sessions can retain wsrep_on ON, "
             "but MyISAM and Aria writes can still stay local because total order isolation also "
             "requires global wsrep_on ON. " + incoming),
            "wsrep_on"))


def _check_sst(engine, var, findings, notes):
    """Check whether wsrep_sst_method blocks writes on the donor.

    rsync (and rsync_wan, installed from the same script,
    mariadb-server/scripts/CMakeLists.txt:325) emits 'flush tables' and holds
    FLUSH TABLES WITH READ LOCK for the whole transfer
    (mariadb-server/scripts/wsrep_sst_rsync.sh:346,643;
    mariadb-server/sql/wsrep_sst.cc:1925,1960,2114-2158;
    percona-xtradb-cluster/scripts/wsrep_sst_rsync.sh:248).

    MariaDB's mariabackup SST runs mariadb-backup --backup --galera-info
    (mariadb-server/scripts/wsrep_sst_mariabackup.sh:1076,1211), which uses
    MariaDB backup stages: BACKUP STAGE START, BACKUP STAGE FLUSH (flushing
    and locking non-transactional tables), BACKUP STAGE BLOCK_DDL (waiting for
    non-transactional writes, flushing non-transactional tables and blocking
    DDL) and BACKUP STAGE BLOCK_COMMIT (briefly blocking commits at the end
    while copying final logs, system tables and coordinates), then BACKUP
    STAGE END (mariadb-server/extra/mariabackup/xtrabackup.cc:5140-5472,
    extra/mariabackup/backup_mysql.cc:914-1014, sql/backup.cc:162-470).

    PXC is skipped here: PXC refuses rsync and mysqldump at startup
    (percona-xtradb-cluster/sql/mysqld.cc:7357-7371,
    percona-xtradb-cluster-8.0/sql/mysqld.cc:5714-5728) and permits only
    xtrabackup-v2 dynamically (sql/wsrep_sst.cc:126-145).
    """
    state, method = _parse_nonempty_lower(var, "wsrep_sst_method")
    if state != "valid":
        notes.append(_note(
            "sst_blocks_donor",
            "%s, so whether state snapshot transfers block donor writes could not be checked."
            % _unreadable("wsrep_sst_method", state, method),
            "wsrep_sst_method"))
        return
    if method not in ("rsync", "rsync_wan"):
        return
    if engine == "mariadb":
        text = (
            "With wsrep_sst_method set to %s, a node that donates a state transfer holds FLUSH "
            "TABLES WITH READ LOCK for the whole transfer, so the donor stops writes until the "
            "joiner has every file. Switching to mariabackup keeps InnoDB DML running during the "
            "main copy: it uses MariaDB backup stages to flush and lock non-transactional tables, "
            "block DDL, and hold BACKUP STAGE BLOCK_COMMIT briefly at the end." % method
        )
    else:
        text = (
            "With wsrep_sst_method set to %s, a node that donates a state transfer holds FLUSH "
            "TABLES WITH READ LOCK for the whole transfer, so the donor stops writes until the "
            "joiner has every file." % method
        )
    findings.append(_finding(
        "sst_blocks_donor", "watch",
        "wsrep_sst_method is %s" % method,
        text,
        "wsrep_sst_method"))


def _check_pxc_strict_mode(var, findings, notes):
    """Judge pxc_strict_mode on Percona XtraDB Cluster.

    Enum values: DISABLED, PERMISSIVE, ENFORCING (default), MASTER
    (percona-xtradb-cluster/sql/sys_vars.cc:8599-8606;
    percona-xtradb-cluster-8.0/sql/sys_vars.cc:8821-8828).
    MASTER differs from ENFORCING on four checks where MASTER allows what
    ENFORCING refuses: LOCK TABLES / FLUSH TABLES WITH READ LOCK / FOR EXPORT
    (sql/sql_parse.cc:1824-1861), GET_LOCK / RELEASE_LOCK
    (sql/item_func.cc:5507-5534,5644-5671), HANDLER OPEN
    (sql/sql_handler.cc:143-175), and SERIALIZABLE isolation
    (sql/sys_vars.cc:5430-5466).
    """
    state, mode = _parse_enum(var, "pxc_strict_mode", _PXC_STRICT_MODES)
    if state != "valid":
        notes.append(_note(
            "pxc_strict_mode",
            "%s, so Percona XtraDB Cluster strict-mode enforcement could not be checked."
            % _unreadable("pxc_strict_mode", state, mode),
            "pxc_strict_mode"))
        return
    if mode in ("DISABLED", "PERMISSIVE"):
        how = ("only warns where ENFORCING refuses" if mode == "PERMISSIVE"
               else "skips the checks ENFORCING refuses")
        findings.append(_finding(
            "pxc_strict_mode", "watch",
            "pxc_strict_mode is %s" % mode,
            ("With pxc_strict_mode set to %s the server %s: writes to non-InnoDB tables, writes to "
             "tables without a primary key, LOCK TABLES, GET_LOCK, CREATE TABLE AS SELECT and "
             "DISCARD or IMPORT TABLESPACE, among others." % (mode, how)),
            "pxc_strict_mode"))
        return
    if mode == "MASTER":
        notes.append(_note(
            "pxc_strict_mode",
            ("pxc_strict_mode is MASTER: it keeps the ENFORCING checks but allows the four things "
             "ENFORCING refuses (LOCK TABLES and FLUSH TABLES with READ LOCK or FOR EXPORT, "
             "GET_LOCK and RELEASE_LOCK, HANDLER OPEN, and the SERIALIZABLE transaction isolation "
             "level)."),
            "pxc_strict_mode"))


def _check_non_innodb(engine, product, var, tables, findings, notes):
    """Judge user tables outside InnoDB.

    MariaDB (mariadb-server/sql/wsrep_on.h:31-35, sql/sql_base.cc:4919-4924,
    sql/wsrep_mysqld.cc:1481-1575): wsrep_check_mode_after_open_table is gated
    by WSREP(thd) (thd->variables.wsrep_on). When global and session wsrep_on are ON,
    MyISAM and Aria replicate via TOI (without certification) only when
    wsrep_mode includes REPLICATE_MYISAM or REPLICATE_ARIA; MEMORY and other
    non-InnoDB engines never replicate. TOI also checks global WSREP_ON
    (sql/wsrep_mysqld.h:242, sql/wsrep_var.cc:103-110), so global wsrep_on OFF
    can leave these writes local even in existing sessions with wsrep_on ON.

    PXC 8.0 and 8.4 (percona-xtradb-cluster/sql/sql_base.cc:6215,6234-6303,
    6363-6372, sql/parse_tree_nodes.cc:923;
    percona-xtradb-cluster-8.0/sql/sql_base.cc:6123-6192,6252-6261,
    sql/parse_tree_nodes.cc:862): under ENFORCING or MASTER, PXC refuses DML
    when a non-InnoDB user table is the first table (tables == *start) of a
    checked statement, but is_dml_stmt omits SQLCOM_DELETE_MULTI and the check
    inspects only *start for SQLCOM_UPDATE_MULTI, so non-InnoDB writes through
    those statements can still pass and stay unreplicated on this node. Under
    PERMISSIVE (warns) or DISABLED (allows), wsrep_replicate_myisam is a
    session variable whose global value is only the default for new sessions
    (percona-xtradb-cluster/sql/sys_vars.cc:8507-8511,
    percona-xtradb-cluster-8.0/sql/sys_vars.cc:8729-8733), and sql_base.cc:6363
    checks thd->variables.wsrep_replicate_myisam.
    """
    non_innodb = [
        t for t in tables
        if str(t.get("engine") or "").strip().lower() not in ("", "innodb")
    ]
    if not non_innodb:
        return

    is_pxc = _is_pxc(engine, product, var)
    if is_pxc:
        strict_state, strict = _parse_enum(var, "pxc_strict_mode", _PXC_STRICT_MODES)
        if strict_state != "valid":
            notes.append(_note(
                "non_innodb_tables",
                ("%s outside InnoDB (%s) could not be judged because %s."
                 % (_count_word(non_innodb, "table"), _names(non_innodb),
                    _unreadable("pxc_strict_mode", strict_state, strict))),
                "pxc_strict_mode"))
            return
        if strict in ("ENFORCING", "MASTER"):
            findings.append(_finding(
                "non_innodb_tables", "problem",
                "Tables outside InnoDB",
                ("%s outside InnoDB: %s. With pxc_strict_mode set to %s, Percona XtraDB Cluster "
                 "refuses DML when a non-InnoDB table is the first table of a checked statement, "
                 "so ordinary writes fail rather than replicating. The strict-mode check omits "
                 "multi-table DELETE and inspects only the first table of a multi-table UPDATE, "
                 "so writes through those statements can still pass and stay unreplicated on this "
                 "node." % (_count_word(non_innodb, "table"), _names(non_innodb), strict)),
                "pxc_strict_mode"))
            return
        _check_mysql_non_innodb(var, non_innodb, strict, findings, notes)
        return

    if engine == "mariadb":
        _check_mariadb_non_innodb(var, non_innodb, findings, notes)
        return

    _check_mysql_non_innodb(var, non_innodb, None, findings, notes)


def _check_mariadb_non_innodb(var, non_innodb, findings, notes):
    mode_state, mode_flags = _parse_wsrep_mode(var, "wsrep_mode")
    on_state, wsrep_on = _parse_bool(var, "wsrep_on")
    replicated, never, unknown = [], [], []
    for table in non_innodb:
        table_engine = str(table.get("engine") or "").strip().lower()
        flag = _REPLICATE_FLAG.get(table_engine)
        if flag:
            if mode_state != "valid":
                unknown.append(table)
            elif flag in mode_flags:
                replicated.append((table, flag))
            else:
                never.append(table)
        else:
            never.append(table)

    if unknown:
        engines_text = ", ".join(sorted(set(str(t.get("engine")).upper() for t in unknown)))
        notes.append(_note(
            "non_innodb_tables",
            ("%s (%s) could not be judged because %s: %s."
             % (_count_word(unknown, "table"), engines_text,
                _unreadable("wsrep_mode", mode_state, mode_flags), _names(unknown))),
            "wsrep_mode"))

    if replicated and on_state != "valid":
        rep_tables = [table for table, _flag in replicated]
        rep_flags = ", ".join(sorted(set(flag for _table, flag in replicated)))
        engines_text = ", ".join(sorted(set(str(t.get("engine")).upper() for t in rep_tables)))
        notes.append(_note(
            "non_innodb_tables",
            ("%s (%s) could not be judged for replication under %s because %s: %s."
             % (_count_word(rep_tables, "table"), engines_text, rep_flags,
                _unreadable("wsrep_on", on_state, wsrep_on), _names(rep_tables))),
            "wsrep_on"))
        replicated = []

    if not replicated and not never:
        return
    parts = []
    if never:
        parts.append(
            "%s outside InnoDB; writes to %s never replicate and stay on this node: %s."
            % (_count_word(never, "table"), "it" if len(never) == 1 else "them", _names(never)))
    by_flag = {}
    for table, flag in replicated:
        by_flag.setdefault(flag, []).append(table)
    for flag in sorted(by_flag):
        group = by_flag[flag]
        engines_text = ", ".join(sorted(set(str(t.get("engine")).upper() for t in group)))
        if wsrep_on is False:
            parts.append(
                "%s (%s) do%s not replicate for new sessions because global wsrep_on is OFF "
                "(new sessions inherit wsrep_on OFF and write locally). Writes from existing sessions "
                "that kept wsrep_on ON can stay local too: total order isolation requires both "
                "global and session wsrep_on ON, even though wsrep_mode includes %s: %s."
                % (_count_word(group, "table"), engines_text,
                   "es" if len(group) == 1 else "", flag, _names(group)))
        else:
            parts.append(
                "%s (%s) replicate%s through total order isolation, without certification, for "
                "sessions with both global and session wsrep_on ON because wsrep_mode includes %s; "
                "a session that sets wsrep_on OFF still writes locally without replicating: %s."
                % (_count_word(group, "table"), engines_text,
                   "s" if len(group) == 1 else "", flag, _names(group)))
    has_problem = bool(never or (replicated and wsrep_on is False))
    status = "problem" if has_problem else "watch"
    title = "Tables outside InnoDB" if has_problem else "Non-InnoDB tables replicate without certification"
    setting = "wsrep_on" if (replicated and wsrep_on is False and not never) else "wsrep_mode"
    findings.append(_finding("non_innodb_tables", status, title, " ".join(parts), setting))


def _check_mysql_non_innodb(var, non_innodb, pxc_strict, findings, notes):
    rep_state, rep_myisam = _parse_bool(var, "wsrep_replicate_myisam")
    myisam_on, myisam_off, other_never, unknown_myisam = [], [], [], []
    for table in non_innodb:
        table_engine = str(table.get("engine") or "").strip().lower()
        if table_engine == "myisam":
            if rep_state != "valid":
                unknown_myisam.append(table)
            elif rep_myisam:
                myisam_on.append(table)
            else:
                myisam_off.append(table)
        else:
            other_never.append(table)

    if unknown_myisam:
        notes.append(_note(
            "non_innodb_tables",
            ("%s (MYISAM) could not be judged because %s: %s."
             % (_count_word(unknown_myisam, "table"),
                _unreadable("wsrep_replicate_myisam", rep_state, rep_myisam),
                _names(unknown_myisam))),
            "wsrep_replicate_myisam"))

    if not myisam_on and not myisam_off and not other_never:
        return

    permissive_note = (
        " (pxc_strict_mode is PERMISSIVE, so the server warns and allows DML)"
        if pxc_strict == "PERMISSIVE" else ""
    )
    parts = []
    if other_never:
        parts.append(
            "%s outside InnoDB; writes to %s never replicate and stay on this node%s: %s."
            % (_count_word(other_never, "table"),
               "it" if len(other_never) == 1 else "them",
               permissive_note, _names(other_never)))
    if myisam_off:
        parts.append(
            "%s (MYISAM) outside InnoDB; with global wsrep_replicate_myisam OFF (the default "
            "for new sessions), writes to %s do not replicate and stay on this node unless a "
            "session enables it%s: %s."
            % (_count_word(myisam_off, "table"),
               "it" if len(myisam_off) == 1 else "them",
               permissive_note, _names(myisam_off)))
    if myisam_on:
        parts.append(
            "%s (MYISAM) replicate%s through total order isolation, without certification, for "
            "sessions that inherit the global wsrep_replicate_myisam=ON default (the default "
            "for new sessions); because wsrep_replicate_myisam is a session variable, a session "
            "can override it to OFF and leave writes unreplicated on this node%s: %s."
            % (_count_word(myisam_on, "table"),
               "s" if len(myisam_on) == 1 else "",
               permissive_note, _names(myisam_on)))

    has_problem = bool(other_never or myisam_off)
    status = "problem" if has_problem else "watch"
    title = "Tables outside InnoDB" if has_problem else "Non-InnoDB tables replicate without certification"
    setting = ("wsrep_replicate_myisam" if (myisam_on or myisam_off)
               else ("pxc_strict_mode" if pxc_strict else "wsrep_replicate_myisam"))
    findings.append(_finding("non_innodb_tables", status, title, " ".join(parts), setting))


def _check_no_primary_key(engine, product, version, var, tables, findings, notes):
    """Judge InnoDB tables without an explicit primary key.

    PXC 8.0 and 8.4 (percona-xtradb-cluster/sql/dd_table_share.cc:235-256,
    344-364,488-503, sql/sql_base.cc:6305-6355, sql/wsrep_trans_observer.h:95-107;
    percona-xtradb-cluster-8.0/sql/dd_table_share.cc:232-253,339-359,483-498,
    sql/sql_base.cc:6194-6244): PXC promotes a suitable non-NULL unique index
    to TABLE_SHARE.primary_key, so neither the strict-mode check nor
    wsrep_check_pk() rejects such tables. When no promotable unique index
    exists (TABLE_SHARE.primary_key == MAX_KEY), ENFORCING or MASTER rejects
    DML before certification when the table is the first table of a checked
    statement (omitting SQLCOM_DELETE_MULTI and non-first tables in
    SQLCOM_UPDATE_MULTI); PERMISSIVE warns and proceeds; DISABLED skips the
    check. When has_promotable_unique_key is absent or None, the PXC verdict is
    withheld as unknown.

    When DML reaches certification (MariaDB, non-PXC MySQL Galera, or PXC
    PERMISSIVE/DISABLED):
    * wsrep_certify_nonPK=OFF aborts writes in wsrep_check_pk() with error
      1213 / ER_LOCK_DEADLOCK (mariadb-server/sql/wsrep_trans_observer.h:112-128,
      percona-xtradb-cluster/sql/wsrep_trans_observer.h:95-107).
    * wsrep_certify_nonPK=ON appends suitable keys first (such as non-NULL
      unique indexes) and falls back to hashing the full row only when no
      suitable key was appended (mariadb-server/storage/innobase/handler/
      ha_innodb.cc:10294-10339; percona-xtradb-cluster/storage/innobase/
      handler/ha_innodb.cc:13245-13282).
    """
    del version  # PXC 8.0 and 8.4 enforce sql_base.cc strict checks identically.
    no_pk = [
        t for t in tables
        if str(t.get("engine") or "").strip().lower() == "innodb" and not t.get("has_primary_key")
    ]
    if not no_pk:
        return

    is_pxc = _is_pxc(engine, product, var)
    strict = None
    if is_pxc:
        promoted = [t for t in no_pk if t.get("has_promotable_unique_key") is True]
        confirmed = [t for t in no_pk if t.get("has_promotable_unique_key") is False]
        unknown_meta = [t for t in no_pk if not isinstance(t.get("has_promotable_unique_key"), bool)]

        if promoted:
            p_count = _count_word(promoted, "InnoDB table")
            p_have = "has" if len(promoted) == 1 else "have"
            p_pronoun = "it" if len(promoted) == 1 else "them"
            notes.append(_note(
                "no_primary_key_certify",
                ("%s %s no declared primary key but %s a promotable non-NULL unique index: %s. "
                 "Percona XtraDB Cluster promotes such a unique index to the table's internal "
                 "primary key (TABLE_SHARE.primary_key), so strict mode and wsrep_certify_nonPK "
                 "do not reject DML on %s."
                 % (p_count, p_have, p_have, _names(promoted), p_pronoun)),
                "pxc_strict_mode"))

        remaining = confirmed + unknown_meta
        if not remaining:
            return

        strict_state, strict = _parse_enum(var, "pxc_strict_mode", _PXC_STRICT_MODES)
        if strict_state != "valid":
            r_count = _count_word(remaining, "InnoDB table")
            r_have = "has" if len(remaining) == 1 else "have"
            notes.append(_note(
                "no_primary_key_certify",
                ("%s %s no primary key (%s), but %s, so whether Percona XtraDB Cluster rejects "
                 "DML before certification could not be determined."
                 % (r_count, r_have, _names(remaining),
                    _unreadable("pxc_strict_mode", strict_state, strict))),
                "pxc_strict_mode"))
            return

        if unknown_meta:
            u_count = _count_word(unknown_meta, "InnoDB table")
            u_have = "has" if len(unknown_meta) == 1 else "have"
            u_pronoun = "it" if len(unknown_meta) == 1 else "them"
            has_invalid = any(
                "has_promotable_unique_key" in t and t.get("has_promotable_unique_key") is not None
                for t in unknown_meta
            )
            has_absent = any(
                "has_promotable_unique_key" not in t or t.get("has_promotable_unique_key") is None
                for t in unknown_meta
            )
            if has_invalid and has_absent:
                meta_reason = "has_promotable_unique_key was absent or invalid"
            elif has_invalid:
                meta_reason = "has_promotable_unique_key had an invalid value"
            else:
                meta_reason = (
                    "whether %s %s a promotable non-NULL unique index was not reported"
                    % ("it" if len(unknown_meta) == 1 else "they", u_have)
                )
            u_setting = ("pxc_strict_mode" if strict in ("ENFORCING", "MASTER")
                         else "wsrep_certify_nonPK")
            notes.append(_note(
                "no_primary_key_certify",
                ("%s %s no declared primary key (%s), and %s. Because Percona XtraDB Cluster "
                 "promotes a suitable non-NULL unique index to the table's primary key, the DML "
                 "verdict for %s under pxc_strict_mode=%s is unknown."
                 % (u_count, u_have, _names(unknown_meta), meta_reason, u_pronoun, strict)),
                u_setting))

        if not confirmed:
            return
        no_pk = confirmed

    names = _names(no_pk)
    count = _count_word(no_pk, "InnoDB table")
    have = "has" if len(no_pk) == 1 else "have"
    pronoun = "it" if len(no_pk) == 1 else "them"

    if is_pxc and strict in ("ENFORCING", "MASTER"):
        findings.append(_finding(
            "no_primary_key_certify", "problem",
            "InnoDB tables without a primary key",
            ("%s %s no primary key and no promotable non-NULL unique index: %s. With "
             "pxc_strict_mode set to %s, Percona XtraDB Cluster rejects DML on %s before "
             "certification when %s %s the first table of a checked statement (multi-table "
             "DELETE and non-first tables in multi-table UPDATE are not checked there)."
             % (count, have, names, strict, pronoun,
                "it" if len(no_pk) == 1 else "they",
                "is" if len(no_pk) == 1 else "are")),
            "pxc_strict_mode"))
        return

    certify_state, certify = _parse_bool(var, "wsrep_certify_nonpk")
    if certify_state != "valid":
        prefix = (
            "pxc_strict_mode is %s, and " % strict if strict else ""
        )
        notes.append(_note(
            "no_primary_key_certify",
            ("%s %s no primary key (%s); %s%s, so whether writes are certified or fail with "
             "error 1213 could not be determined."
             % (count, have, names, prefix,
                _unreadable("wsrep_certify_nonPK", certify_state, certify))),
            "wsrep_certify_nonPK"))
        return

    maria_wsrep_off = False
    if engine == "mariadb":
        on_state, wsrep_on = _parse_bool(var, "wsrep_on")
        maria_wsrep_off = (on_state == "valid" and wsrep_on is False)

    if strict == "PERMISSIVE":
        mode_prefix = "pxc_strict_mode is PERMISSIVE (warns on DML), and "
    elif strict == "DISABLED":
        mode_prefix = "pxc_strict_mode is DISABLED, and "
    elif maria_wsrep_off:
        mode_prefix = (
            "Global wsrep_on is OFF, so new sessions write locally without certification; "
            "for any existing session with wsrep_on ON, "
        )
    else:
        mode_prefix = ""

    if certify is False:
        if maria_wsrep_off:
            text = (
                "%s %s no primary key: %s. %swsrep_certify_nonPK is OFF, so writes to %s "
                "fail with error 1213." % (count, have, names, mode_prefix, pronoun)
            )
        else:
            text = (
                "%s %s no primary key: %s. %swsrep_certify_nonPK is OFF, so every write to %s "
                "fails with error 1213." % (count, have, names, mode_prefix, pronoun)
            )
        findings.append(_finding(
            "no_primary_key_certify", "problem",
            "InnoDB tables without a primary key",
            text,
            "wsrep_certify_nonPK"))
        return

    if maria_wsrep_off:
        certify_clause = (
            "%swsrep_certify_nonPK is ON, so the server falls back to certifying writes to %s by "
            "a hash of the whole row when no suitable key is appended." % (mode_prefix, pronoun)
        )
    elif mode_prefix:
        certify_clause = (
            "%swith wsrep_certify_nonPK ON the server falls back to certifying writes to %s by "
            "a hash of the whole row when no suitable key is appended." % (mode_prefix, pronoun)
        )
    else:
        certify_clause = (
            "With wsrep_certify_nonPK ON, the server falls back to certifying writes to %s by "
            "a hash of the whole row when no suitable key is appended." % pronoun
        )
    findings.append(_finding(
        "no_primary_key_certify", "watch",
        "InnoDB tables without a primary key",
        "%s %s no primary key: %s. %s" % (count, have, names, certify_clause),
        "wsrep_certify_nonPK"))


def _check_required_pk(version, var, notes):
    """Note when MariaDB 10.6+ wsrep_mode lacks REQUIRED_PRIMARY_KEY.

    Added in MariaDB 10.6.0 (mariadb-server/sql/sys_vars.cc:6631-6650,
    mariadb-server/sql/wsrep_mysqld.cc:1595-1617).
    """
    if not _version_at_least(version, 10, 6):
        return
    state, flags = _parse_wsrep_mode(var, "wsrep_mode")
    if state != "valid":
        notes.append(_note(
            "wsrep_mode_required_pk",
            "%s, so whether wsrep_mode includes REQUIRED_PRIMARY_KEY could not be checked."
            % _unreadable("wsrep_mode", state, flags),
            "wsrep_mode"))
        return
    if "REQUIRED_PRIMARY_KEY" in flags:
        return
    notes.append(_note(
        "wsrep_mode_required_pk",
        ("wsrep_mode does not include REQUIRED_PRIMARY_KEY, so CREATE TABLE without a primary "
         "key is still allowed. With the flag on, MariaDB refuses to create such tables."),
        "wsrep_mode"))


def _parse_pxc_applier_threads(var):
    """Return (setting, state, count) for PXC applier threads, checking the
    deprecated wsrep_slave_threads alias when wsrep_applier_threads is absent."""
    state, count = _parse_int(var, "wsrep_applier_threads", min_value=1)
    if state == "valid":
        return "wsrep_applier_threads", state, count
    if state == "absent":
        alias_state, alias_count = _parse_int(var, "wsrep_slave_threads", min_value=1)
        if alias_state == "valid":
            return "wsrep_slave_threads", alias_state, alias_count
    return "wsrep_applier_threads", state, count


def _check_autoinc(engine, product, var, findings, notes):
    """Judge observed innodb_autoinc_lock_mode regardless of startup checks.

    * MariaDB checks wsrep_slave_threads > 1 vs innodb_autoinc_lock_mode != 2
      at startup (mariadb-server/sql/wsrep_check_opts.cc:28-40), but dynamic
      SET GLOBAL wsrep_slave_threads (sql/wsrep_var.cc:775-816,1202-1223) does
      not repeat that check, so a running node can have mode != 2 with > 1
      applier threads.
    * PXC checks innodb_autoinc_lock_mode != 2 at InnoDB startup (aborts in
      ENFORCING/MASTER, warns in PERMISSIVE, ignores in DISABLED;
      percona-xtradb-cluster/storage/innobase/handler/ha_innodb.cc:6006-6030;
      8.0:5764-5788), while wsrep_check_opts.cc and dynamic SET GLOBAL
      wsrep_applier_threads (sql/wsrep_var.cc:679-691) and SET GLOBAL
      pxc_strict_mode (sql/wsrep_var.cc:922-1007) do not check
      innodb_autoinc_lock_mode. At runtime in any strict mode, InnoDB's
      innobase_lock_autoinc() (ha_innodb.cc:10025-10087,10595,11439;
      8.0:9830-9892) acquires table-level LOCK_AUTO_INC in modes 0 and 1
      (including for replicated ROW applies, whose sql_command is not
      SQLCOM_INSERT/REPLACE), so wsrep_applier_threads > 1 with mode != 2
      risks auto-increment deadlocks even in DISABLED or PERMISSIVE.
    """
    mode_state, mode = _parse_int(var, "innodb_autoinc_lock_mode", min_value=0, max_value=2)
    if mode_state != "valid":
        notes.append(_note(
            "autoinc_lock_mode",
            "%s, so the auto-increment lock mode could not be checked."
            % _unreadable("innodb_autoinc_lock_mode", mode_state, mode),
            "innodb_autoinc_lock_mode"))
        return
    if mode == 2:
        return

    if _is_pxc(engine, product, var):
        strict_state, strict = _parse_enum(var, "pxc_strict_mode", _PXC_STRICT_MODES)
        threads_setting, threads_state, threads = _parse_pxc_applier_threads(var)
        if strict_state == "valid" and strict in ("ENFORCING", "MASTER"):
            parallel_extra = (
                " With %s set to %d, parallel appliers also risk runtime auto-increment deadlocks "
                "because InnoDB acquires table-level AUTO-INC locks in modes 0 and 1."
                % (threads_setting, threads)
                if threads_state == "valid" and threads > 1 else ""
            )
            findings.append(_finding(
                "autoinc_lock_mode", "problem",
                "innodb_autoinc_lock_mode is %d in %s mode" % (mode, strict),
                ("innodb_autoinc_lock_mode is %d while pxc_strict_mode is %s (possible after "
                 "starting in PERMISSIVE or DISABLED and switching pxc_strict_mode at runtime). "
                 "Percona XtraDB Cluster requires innodb_autoinc_lock_mode=2 (needs a restart) "
                 "and aborts startup with this combination.%s" % (mode, strict, parallel_extra)),
                "innodb_autoinc_lock_mode"))
            return
        if threads_state == "valid" and threads > 1:
            if strict_state == "valid" and strict == "DISABLED":
                strict_clause = (
                    "pxc_strict_mode is DISABLED, so startup does not check it; ENFORCING or "
                    "MASTER refuses to start with it."
                )
            elif strict_state == "valid" and strict == "PERMISSIVE":
                strict_clause = (
                    "pxc_strict_mode is PERMISSIVE, so startup only warns; ENFORCING or MASTER "
                    "refuses to start with it."
                )
            else:
                strict_clause = (
                    "%s, so how pxc_strict_mode treats it at startup could not be checked."
                    % _unreadable("pxc_strict_mode", strict_state, strict)
                )
            findings.append(_finding(
                "autoinc_lock_mode", "problem",
                "innodb_autoinc_lock_mode is %d with %d applier threads" % (mode, threads),
                ("innodb_autoinc_lock_mode is %d while %s is %d. At runtime InnoDB acquires "
                 "table-level AUTO-INC locks in modes 0 and 1 (including for replicated ROW "
                 "applies), so parallel applier threads risk auto-increment deadlocks regardless "
                 "of pxc_strict_mode, and %s can be raised dynamically without checking "
                 "innodb_autoinc_lock_mode. %s Changing innodb_autoinc_lock_mode to 2 requires a "
                 "restart." % (mode, threads_setting, threads, threads_setting, strict_clause)),
                "innodb_autoinc_lock_mode"))
            return
        if strict_state != "valid":
            notes.append(_note(
                "autoinc_lock_mode",
                ("innodb_autoinc_lock_mode is %d, but %s, so how pxc_strict_mode treats it "
                 "could not be checked; Galera requires innodb_autoinc_lock_mode=2 (needs a "
                 "restart)." % (mode, _unreadable("pxc_strict_mode", strict_state, strict))),
                "pxc_strict_mode"))
            return
        if strict == "PERMISSIVE":
            findings.append(_finding(
                "autoinc_lock_mode", "watch",
                "innodb_autoinc_lock_mode is %d" % mode,
                ("innodb_autoinc_lock_mode is %d. pxc_strict_mode is PERMISSIVE, so the server "
                 "only warned at startup; ENFORCING or MASTER refuses to start with this value, "
                 "and changing it to 2 requires a restart." % mode),
                "innodb_autoinc_lock_mode"))
            if threads_state != "valid":
                notes.append(_note(
                    "autoinc_lock_mode",
                    ("innodb_autoinc_lock_mode is %d, but %s, so whether parallel appliers are "
                     "running without interleaved auto-increment locking could not be checked."
                     % (mode, _unreadable(threads_setting, threads_state, threads))),
                    threads_setting))
            return
        if threads_state != "valid":
            notes.append(_note(
                "autoinc_lock_mode",
                ("innodb_autoinc_lock_mode is %d with pxc_strict_mode DISABLED, and %s, so "
                 "whether parallel appliers are running without interleaved auto-increment "
                 "locking could not be checked; ENFORCING or MASTER refuses to start with it, "
                 "and changing it to 2 requires a restart."
                 % (mode, _unreadable(threads_setting, threads_state, threads))),
                threads_setting))
            return
        notes.append(_note(
            "autoinc_lock_mode",
            ("innodb_autoinc_lock_mode is %d with one applier thread (%s=1) and pxc_strict_mode "
             "DISABLED, so startup does not check it; raising %s above 1 or switching to "
             "ENFORCING or MASTER requires innodb_autoinc_lock_mode=2 and a restart."
             % (mode, threads_setting, threads_setting)),
            "innodb_autoinc_lock_mode"))
        return

    setting = "wsrep_slave_threads"
    if engine != "mariadb" and var.get("wsrep_applier_threads") is not None:
        setting = "wsrep_applier_threads"
    threads_state, threads = _parse_int(var, setting, min_value=1)
    if threads_state != "valid":
        notes.append(_note(
            "autoinc_lock_mode",
            ("innodb_autoinc_lock_mode is %d, but %s, so whether parallel appliers are running "
             "without interleaved auto-increment locking could not be checked."
             % (mode, _unreadable(setting, threads_state, threads))),
            setting))
        return
    if threads > 1:
        server_name = "MariaDB" if engine == "mariadb" else "The server"
        findings.append(_finding(
            "autoinc_lock_mode", "problem",
            "innodb_autoinc_lock_mode is %d with %d applier threads" % (mode, threads),
            ("innodb_autoinc_lock_mode is %d while %s is %d. Parallel applying requires "
             "innodb_autoinc_lock_mode=2 to avoid auto-increment deadlocks; %s can be raised at "
             "runtime without repeating the startup check, and changing innodb_autoinc_lock_mode "
             "requires a restart (%s refuses to start with this combination)."
             % (mode, setting, threads, setting, server_name)),
            "innodb_autoinc_lock_mode"))
        return
    notes.append(_note(
        "autoinc_lock_mode",
        ("innodb_autoinc_lock_mode is %d with one applier thread (%s=1). Raising %s above 1 "
         "requires innodb_autoinc_lock_mode=2 and a restart."
         % (mode, setting, setting)),
        "innodb_autoinc_lock_mode"))


def _check_binlog_format(var, findings, notes):
    """Judge observed global binlog_format.

    Both MariaDB (mariadb-server/sql/wsrep_check_opts.cc:88-99) and PXC
    (percona-xtradb-cluster/sql/mysqld.cc:7313-7327, 8.0:5670-5684) refuse a
    non-ROW binlog_format at startup, but the runtime SET GLOBAL guards check
    WSREP(thd) (mariadb-server/sql/sys_vars.cc:641-665, wsrep_on.h:31-35;
    percona-xtradb-cluster/sql/sys_vars.cc:1460-1472, wsrep_mysqld.h:279-281),
    which depends on the session's wsrep_on. An administrator with wsrep_on OFF
    in their session can change global binlog_format while the node runs.
    """
    state, fmt = _parse_enum(var, "binlog_format", _BINLOG_FORMATS)
    if state != "valid":
        notes.append(_note(
            "binlog_format",
            "%s, so the global binary-log format could not be checked (Galera requires ROW)."
            % _unreadable("binlog_format", state, fmt),
            "binlog_format"))
        return
    if fmt == "ROW":
        return
    findings.append(_finding(
        "binlog_format", "problem",
        "binlog_format is %s" % fmt,
        ("Global binlog_format is %s instead of ROW (possible at runtime when an administrator "
         "changes it in a session with wsrep_on OFF). Galera supports only ROW binary logging; "
         "new sessions inherit this format, and the server refuses to start with it." % fmt),
        "binlog_format"))


def _check_applier_threads(engine, product, var, notes):
    """Report the configured applier thread count as a note.

    * MariaDB: wsrep_slave_threads only (mariadb-server/sql/sys_vars.cc:6438-6444,
      VALID_RANGE(1, 512)).
    * PXC 8.0 and 8.4: wsrep_applier_threads primary, wsrep_slave_threads a
      Sys_var_deprecated_alias (percona-xtradb-cluster/sql/sys_vars.cc:8273-8280,
      percona-xtradb-cluster-8.0/sql/sys_vars.cc:8495-8502, VALID_RANGE(1, 512)).
    * Non-PXC MySQL Galera: report whichever of wsrep_applier_threads or
      wsrep_slave_threads is present without assuming PXC's alias wording.
    """
    if engine == "mariadb":
        state, count = _parse_int(var, "wsrep_slave_threads", min_value=1)
        if state != "valid":
            notes.append(_note(
                "applier_threads",
                "%s, so the applier thread count could not be read."
                % _unreadable("wsrep_slave_threads", state, count),
                "wsrep_slave_threads"))
            return
        notes.append(_note(
            "applier_threads",
            "This node applies with wsrep_slave_threads set to %d." % count,
            "wsrep_slave_threads"))
        return

    if _is_pxc(engine, product, var):
        state, count = _parse_int(var, "wsrep_applier_threads", min_value=1)
        if state == "valid":
            notes.append(_note(
                "applier_threads",
                ("This node applies with wsrep_applier_threads set to %d "
                 "(wsrep_slave_threads is a deprecated alias for it)." % count),
                "wsrep_applier_threads"))
            return
        if state == "absent":
            alias_state, alias_count = _parse_int(var, "wsrep_slave_threads", min_value=1)
            if alias_state == "valid":
                notes.append(_note(
                    "applier_threads",
                    ("This node applies with wsrep_slave_threads set to %d "
                     "(deprecated alias for wsrep_applier_threads)." % alias_count),
                    "wsrep_slave_threads"))
                return
        notes.append(_note(
            "applier_threads",
            "%s, so the applier thread count could not be read."
            % _unreadable("wsrep_applier_threads", state, count),
            "wsrep_applier_threads"))
        return

    setting = ("wsrep_applier_threads" if var.get("wsrep_applier_threads") is not None
               else "wsrep_slave_threads")
    state, count = _parse_int(var, setting, min_value=1)
    if state != "valid":
        notes.append(_note(
            "applier_threads",
            "%s, so the applier thread count could not be read."
            % _unreadable(setting, state, count),
            setting))
        return
    notes.append(_note(
        "applier_threads",
        "This node applies with %s set to %d." % (setting, count),
        setting))


def config_findings(engine, product, version, variables, tables=None, status=None):
    """Configuration findings and notes for a Galera node, or empty lists for
    a server that is not one.

    ``variables`` are global variables (matched case-insensitively; ``None``
    values are treated as absent). ``tables`` is an optional list of user
    tables as ``{"schema", "name", "engine", "has_primary_key"}`` rows (with
    optional ``"has_promotable_unique_key"`` as ``bool`` or ``None`` for PXC
    unique-index promotion); the two table rules run only when it is given.
    ``status`` is an optional dict of wsrep status variables (used to recognize
    MariaDB with global ``wsrep_on`` OFF while a loaded provider stays
    connected, and to qualify incoming replication by component and readiness).
    """
    var = {}
    for name, value in (variables or {}).items():
        var[str(name).lower()] = value
    stat = {}
    for name, value in (status or {}).items():
        stat[str(name).lower()] = value
    if not _galera_enabled(var, stat):
        return {"findings": [], "notes": []}

    findings = []
    notes = []
    is_pxc = _is_pxc(engine, product, var)
    if engine == "mariadb":
        _check_wsrep_on(var, stat, findings, notes)
        _check_sst(engine, var, findings, notes)
        _check_required_pk(version, var, notes)
    elif is_pxc:
        _check_pxc_strict_mode(var, findings, notes)
    else:
        _check_sst(engine, var, findings, notes)

    if tables is not None:
        _check_non_innodb(engine, product, var, tables, findings, notes)
        _check_no_primary_key(engine, product, version, var, tables, findings, notes)

    _check_autoinc(engine, product, var, findings, notes)
    _check_binlog_format(var, findings, notes)
    _check_applier_threads(engine, product, var, notes)
    return {"findings": findings, "notes": notes}
