# Copyright 2026 Vinicius Grippa / myflames contributors
# SPDX-License-Identifier: Apache-2.0
"""Galera health window: rates and current-window findings from two wsrep status reads.

:func:`sample_window` reads ``SHOW GLOBAL STATUS`` for ``wsrep_`` names and uptime
twice through one identity-bound scope, *interval_s* seconds apart (1 to 60, default 5), and
passes both samples to the pure :func:`window` function to produce a
``galera-window-1.0`` report.

Why a window matters: ``wsrep_flow_control_paused`` is a fraction since the last
provider statistics reset or start, so a live flow-control stall on a long-running
node is diluted and an old stall lingers until reset. ``wsrep_local_cert_failures``
and ``wsrep_local_bf_aborts`` are cumulative since start and are never reset by
``FLUSH [GLOBAL] STATUS``. Measuring deltas over a short window isolates what is
happening now.

Verified against engine sources (Codership Galera 4.x "G/", MariaDB "Ma/",
Percona XtraDB Cluster 8.4 "P84/", Percona XtraDB Cluster 8.0 "P80/"):

* ``FLUSH GLOBAL STATUS`` (and legacy ``FLUSH STATUS`` on PXC, on MariaDB before
  11.5.1, or with ``OLD_FLUSH_STATUS`` in ``old_mode``) calls
  ``provider().reset_status()`` -> ``ReplicatorSMM::stats_reset()``
  (Ma/sql/sql_yacc.yy:15413-15423, Ma/sql/sql_reload.cc:400-405,
  Ma/sql/mysqld.cc:9653,9707; P84/sql/mysqld.cc:15632;
  G/galera/src/replicator_smm_stats.cpp:367-378). Plain ``FLUSH STATUS`` on
  MariaDB 11.5+ with default ``old_mode`` resets only the session
  (Ma/sql/sql_reload.cc:402-403, Ma/sql/mysqld.cc:9616-9628).
* Reset by ``stats_reset()``: ``wsrep_flow_control_paused``,
  ``wsrep_flow_control_sent``, ``wsrep_flow_control_recv``,
  ``wsrep_local_{recv,send}_queue_{min,max,avg}``, ``wsrep_cert_deps_distance``,
  ``wsrep_cert_index_size``, ``wsrep_apply_window`` and ``wsrep_commit_window``
  (G/gcs/src/gcs.cpp:2507-2514, G/gcs/src/gcs_sm.cpp:194-217,
  G/galerautils/src/gu_fifo.c:467-477, G/galera/src/certification.hpp:111-118,
  G/galera/src/monitor.hpp:384-388).
* Never reset by ``stats_reset()``: ``wsrep_flow_control_paused_ns`` (cumulative
  ns including any live pause: G/gcs/src/gcs_sm.cpp:167-170, G/gcs/src/gcs_sm.hpp:449),
  ``wsrep_replicated``, ``wsrep_replicated_bytes``, ``wsrep_received``,
  ``wsrep_received_bytes``, ``wsrep_local_commits``, ``wsrep_local_cert_failures``,
  ``wsrep_local_replays`` (G/galera/src/replicator_smm_stats.cpp:198-212,
  G/galera/src/replicator_smm.cpp:749-750,1089,1474,3356,
  G/galera/src/gcs_action_source.cpp:178-181), and server-side
  ``wsrep_local_bf_aborts`` (``SHOW_FUNC``: Ma/sql/mysqld.cc:8077,
  Ma/sql/wsrep_thd.cc:35-45,347; P84/sql/mysqld.cc:13574,
  P84/sql/wsrep_thd.cc:33-40,382; P80/sql/mysqld.cc:11844).
* Instantaneous gauges computed per query: ``wsrep_local_recv_queue``
  (G/galerautils/src/gu_fifo.c:442), ``wsrep_local_send_queue``
  (G/gcs/src/gcs_sm.cpp:160), ``wsrep_flow_control_active`` and
  ``wsrep_flow_control_requested`` (G/gcs/src/gcs.cpp:1906-1909,2497-2498),
  ``wsrep_last_committed`` (G/galera/src/replicator_smm.cpp:1621-1631, ``-1``
  initially at G/galera/src/replicator_smm_stats.cpp:128),
  ``wsrep_local_cached_downto`` (G/gcache/src/GCache.hpp:103-111, ``-1`` =
  ``SEQNO_ILL`` when empty at G/gcache/src/gcache_seqno.hpp:16),
  ``wsrep_open_transactions`` (G/galera/src/replicator_smm_stats.cpp:276-277).
* ``wsrep_applier_thread_count`` is exported by MariaDB
  (Ma/sql/mysqld.cc:8083); PXC 8.0 and 8.4 export only ``wsrep_thread_count``
  in status (P84/sql/mysqld.cc:13584, P80/sql/mysqld.cc:11854).
* IST donor selection in GCS reserves a safety gap of
  ``min((conf_seqno - lowest_cached_seqno) >> 7, 1 << 20)`` and rejects IST when
  ``ist_seqno < lowest_cached_seqno + safety_gap`` (G/gcs/src/gcs_group.cpp:1681-1702).
  Donor-side IST also locks ``min(cc_lowest_trx_seqno_, last_applied + 1)`` under
  STR v3 (G/galera/src/replicator_str.cpp:470-486). Write-set cache eviction is
  strictly by byte size, never by write-set count.
* ``wsrep_evs_repl_latency`` formats ``min/mean/max/std_dev/sample_count`` in
  seconds (G/galerautils/src/gu_stats.cpp:64-72, G/gcomm/src/evs_proto.cpp:3165-3174)
  and resets every ``evs.stats_report_period`` (default ``PT1M``,
  G/gcomm/src/defaults.cpp:37, G/gcomm/src/evs_proto.cpp:684-693,897-900).
* ``wsrep_evs_delayed`` formats comma-separated ``<uuid>:<addr>:<count>`` entries
  (G/gcomm/src/evs_proto.cpp:561-581), where ``<addr>`` comes from
  ``GMCast::handle_get_address`` (URI such as ``tcp://host:port``, which contains
  colons, or empty string: G/gcomm/src/gmcast.cpp:1876-1883).
"""
import math
import re
import time
import unicodedata
from urllib.parse import urlsplit

from . import cluster, dbops, health, read_cancel
from .connector import ClientAuthPluginError, ClientMissingError, ConnectorError, PartialReadError
from .perf_common import Reader, _count_text, _duration_text, _round

SCHEMA_VERSION = "galera-window-1.0"
TAG = "/*myflames:cluster*/ "
DEFAULT_INTERVAL = 5
MIN_INTERVAL, MAX_INTERVAL = 1, 60
NO_PROVIDER = "This connection has no loaded Galera or Percona XtraDB Cluster provider."
IDENTITY_UNAVAILABLE = "The Galera health window could not verify the same node for both samples."

STATUS_SQL = (
    "SHOW GLOBAL STATUS WHERE Variable_name LIKE 'wsrep!_%' ESCAPE '!' "
    "OR Variable_name IN ('Uptime', 'Uptime_since_flush_status')"
)

# Provider integer status values use WSREP_VAR_INT64 (replicator_smm_stats.cpp).
INT64_MIN, INT64_MAX = -(1 << 63), (1 << 63) - 1
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
# SHOW uptime is in whole seconds. Allow one second of quantization plus a
# small query/clock uncertainty, while still detecting 1 -> 4 over five seconds.
UPTIME_SLACK_S = 1.1

# ---- thresholds and rules ---------------------------------------------------

#: Window flow-control pause fraction thresholds: watch reuses
#: cluster.FLOW_CONTROL_WATCH (0.1, rule of thumb: the provider defines no
#: threshold); problem at 0.5 means replication spent at least half the window
#: paused.
FLOW_CONTROL_WATCH = cluster.FLOW_CONTROL_WATCH
FLOW_CONTROL_PROBLEM = 0.5
FLOW_CONTROL_LIMITS = (FLOW_CONTROL_WATCH, FLOW_CONTROL_PROBLEM)

#: Certification failures and brute-force aborts in the window: watch on any
#: occurrence, problem at >= 1 per second with at least health.MIN_EVENTS in
#: the window (mirrors health.SHOULD_BE_ZERO plus health.MIN_EVENTS).
CONFLICT_PROBLEM_PER_S = 1.0
CONFLICT_MIN_EVENTS = health.MIN_EVENTS

#: GCS IST donor selection reserves min(range >> 7, 1 << 20) seqnos above the
#: lowest cached seqno (gcs/src/gcs_group.cpp:1688-1691).
IST_SAFETY_SHIFT = 7
IST_SAFETY_CAP = 1 << 20

RULES = {
    "flow_control_now": (
        "watch when replication is paused by flow control for %s or more of the window, "
        "problem at %s or more (rule of thumb from wsrep_flow_control_paused_ns; "
        "the provider defines no threshold)"
        % (cluster.flow_percent(FLOW_CONTROL_WATCH), cluster.flow_percent(FLOW_CONTROL_PROBLEM))
    ),
    "cert_failures_now": (
        "watch when any certification failure occurs in the window, problem at %g per second or more "
        "with at least %d in the window (rule of thumb matching health.py)"
        % (CONFLICT_PROBLEM_PER_S, CONFLICT_MIN_EVENTS)
    ),
    "bf_aborts_now": (
        "watch when any brute-force abort occurs in the window, problem at %g per second or more "
        "with at least %d in the window (rule of thumb matching health.py)"
        % (CONFLICT_PROBLEM_PER_S, CONFLICT_MIN_EVENTS)
    ),
    "recv_queue_growing": (
        "watch when wsrep_local_recv_queue is above 0 in both samples and grew over the window"
    ),
    "evs_delayed": (
        "watch when wsrep_evs_delayed retains delay evidence for an identified peer"
    ),
}

#: Monotonic provider/server counters whose window delta and per-second rate are
#: reported in ``rates``. Pairs are (output_key, wsrep_status_name).
_RATE_COUNTERS = (
    ("replicated", "wsrep_replicated"),
    ("replicated_bytes", "wsrep_replicated_bytes"),
    ("received", "wsrep_received"),
    ("received_bytes", "wsrep_received_bytes"),
    ("local_commits", "wsrep_local_commits"),
    ("local_cert_failures", "wsrep_local_cert_failures"),
    ("local_bf_aborts", "wsrep_local_bf_aborts"),
    ("local_replays", "wsrep_local_replays"),
)

#: Status values reset by FLUSH GLOBAL STATUS (or FLUSH STATUS on PXC / older MariaDB).
_SINCE_RESET_NUMBERS = (
    ("local_recv_queue_min", "wsrep_local_recv_queue_min"),
    ("local_recv_queue_max", "wsrep_local_recv_queue_max"),
    ("local_recv_queue_avg", "wsrep_local_recv_queue_avg"),
    ("local_send_queue_min", "wsrep_local_send_queue_min"),
    ("local_send_queue_max", "wsrep_local_send_queue_max"),
    ("local_send_queue_avg", "wsrep_local_send_queue_avg"),
    ("cert_deps_distance", "wsrep_cert_deps_distance"),
    ("apply_window", "wsrep_apply_window"),
    ("commit_window", "wsrep_commit_window"),
)

SINCE_RESET_LABEL = (
    "Values since the last FLUSH GLOBAL STATUS (or FLUSH STATUS on PXC and MariaDB before 11.5.1) "
    "or provider start, not just this sampling window."
)

LATENCY_NOTE = (
    "EVS replication latency (wsrep_evs_repl_latency, in seconds) covers the provider's own "
    "evs.stats_report_period (default PT1M), not this sampling window."
)

DELAYED_NOTE = (
    "wsrep_evs_delayed is retained EVS delay evidence, not a list of current delays. "
    "Recovered peers remain until their score decays. The evs.auto_evict setting was not read; "
    "automatic eviction is disabled by default, and new delays are listed only while it is enabled. "
    "An empty list does not establish that peers are responsive."
)


# ---- parsing helpers (pure) -------------------------------------------------

def parse_status(rows):
    """Turn status ``(name, value)`` rows into a dict of wsrep status strings
    (plus ``Uptime`` when present). Tolerates absent names, empty input and
    dicts."""
    out = {}
    if not rows:
        return out
    items = rows.items() if isinstance(rows, dict) else rows
    for row in items:
        if not row:
            continue
        name = row[0]
        if name is None:
            continue
        name = str(name).strip()
        if not name:
            continue
        low = name.lower()
        if low in ("uptime", "uptime_since_flush_status"):
            key = "Uptime" if low == "uptime" else "Uptime_since_flush_status"
        elif low.startswith("wsrep_"):
            key = low
        else:
            continue
        value = row[1] if len(row) > 1 else ""
        out[key] = "" if value is None else str(value)
    return out


def _int(value):
    """Accept only decimal integer status values in the provider's int64 range."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    text = str(value).strip()
    if len(text) > 20 or not re.fullmatch(r"[+-]?[0-9]+", text):
        return None
    try:
        num = int(text)
    except (ValueError, OverflowError):
        return None
    return num if INT64_MIN <= num <= INT64_MAX else None


def _bounded_number(value):
    """Finite numeric gauges, with oversized integer or float inputs refused."""
    integer = _int(value)
    if integer is not None:
        return integer
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) and abs(num) <= INT64_MAX else None


def _uuid(value):
    if not isinstance(value, str) or not _UUID.fullmatch(value) or int(value.replace("-", ""), 16) == 0:
        return None
    return value.lower()


def _bool(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().upper()
    if text in ("TRUE", "ON", "1", "YES"):
        return True
    if text in ("FALSE", "OFF", "0", "NO"):
        return False
    return None


def _finite_nonneg_float(value):
    num = _bounded_number(value)
    # EVS latency originates in nanosecond durations, represented as seconds.
    if num is None or not 0 <= num <= INT64_MAX / 1e9:
        return None
    return float(num)


def _uptime(status):
    if "Uptime" in status:
        return _int(status.get("Uptime"))
    return _int(status.get("uptime"))


def _text(value, limit=128):
    """Bound retained display text, escaping controls before applying the cap.

    Parse the original evidence separately: cleaning or truncation must never
    turn a malformed value into a valid latency or peer identity.
    """
    if value is None:
        return None
    out, size = [], 0
    for character in str(value):
        if unicodedata.category(character) in ('Cc', 'Cf', 'Cs'):
            character = ('\\u%04x' if ord(character) <= 0xffff else '\\U%08x') % ord(character)
        if size + len(character) > limit:
            break
        out.append(character)
        size += len(character)
        if size == limit:
            break
    return ''.join(out)


def parse_evs_latency(text):
    """Parse ``wsrep_evs_repl_latency`` (``min/avg/max/stddev/count`` in seconds).

    Returns ``(parsed_dict, error_note_or_None)``. Always labels the scope as
    ``evs.stats_report_period``.
    """
    raw = None if text is None else str(text).strip()
    result = {
        "raw": _text(raw) if raw else None,
        "min_s": None,
        "avg_s": None,
        "max_s": None,
        "stddev_s": None,
        "count": None,
        "scope": "evs_stats_report_period",
        "note": LATENCY_NOTE,
    }
    if not raw:
        return result, None
    parts = raw.split("/")
    if len(parts) != 5:
        return result, "Could not parse wsrep_evs_repl_latency (%r): expected min/avg/max/stddev/count." % result["raw"]
    min_s = _finite_nonneg_float(parts[0])
    avg_s = _finite_nonneg_float(parts[1])
    max_s = _finite_nonneg_float(parts[2])
    stddev_s = _finite_nonneg_float(parts[3])
    count = _int(parts[4])
    if None in (min_s, avg_s, max_s, stddev_s) or count is None or count < 0:
        return result, "Could not parse wsrep_evs_repl_latency (%r): non-numeric or negative field." % result["raw"]
    result.update(min_s=min_s, avg_s=avg_s, max_s=max_s, stddev_s=stddev_s, count=count)
    return result, None


def parse_evs_delayed(text):
    """Parse ``wsrep_evs_delayed`` comma-separated ``<uuid>:<addr>:<count>`` entries.

    ``<addr>`` comes from ``GMCast::handle_get_address`` and normally contains
    colons (for example ``tcp://192.168.1.2:4567`` or an IPv6 URI), while
    ``<uuid>`` has no colons and ``<count>`` is a trailing non-negative integer.
    Returns ``(entries, malformed_items)``.
    """
    raw = "" if text is None else str(text).strip()
    if not raw:
        return [], []
    entries = []
    malformed = []
    for token in raw.split(","):
        item = token.strip()
        if not item:
            continue
        if ":" not in item:
            malformed.append(_text(item))
            continue
        uuid, rest = item.split(":", 1)
        if ":" not in rest:
            malformed.append(_text(item))
            continue
        addr, count_text = rest.rsplit(":", 1)
        uuid = _uuid(uuid.strip())
        addr = addr.strip()
        count = _int(count_text)
        # A truncated URI ending in its port must not become a valid count.
        # GMCast supplies an address URI (or an empty address), including port.
        valid_addr = not addr
        if addr:
            try:
                uri = urlsplit(addr)
                valid_addr = (uri.scheme in ("tcp", "ssl") and bool(uri.hostname)
                              and uri.port is not None and not uri.path and not uri.query
                              and not uri.fragment and uri.username is None)
            except ValueError:
                valid_addr = False
        if not uuid or not valid_addr or count is None or count < 0:
            malformed.append(_text(item))
            continue
        entries.append({"uuid": uuid, "addr": _text(addr) or None, "count": count})
    return entries, malformed


# ---- core window computation (pure) -----------------------------------------

def _valid_elapsed(elapsed_s):
    if elapsed_s is None or isinstance(elapsed_s, bool):
        return None
    try:
        value = float(elapsed_s)
    except (TypeError, ValueError, OverflowError):
        return None
    if value != value or value in (float("inf"), float("-inf")) or value <= 0:
        return None
    return value


def _divide(numerator, denominator):
    """Unknown rather than an exception or infinity for unrepresentable ratios."""
    try:
        value = numerator / denominator
    except (OverflowError, ZeroDivisionError):
        return None
    return value if math.isfinite(value) else None


def _rate_entry(delta, elapsed):
    if delta is None:
        return {"delta": None, "rate": None}, None
    if elapsed is None:
        return {"delta": delta, "rate": None}, None
    exact = _divide(delta, elapsed)
    return {"delta": delta, "rate": _round(exact, 4)}, exact


def _ist_estimate(second, applied_exact, notes):
    """Estimate write-set cache IST coverage using GCS's conservative donor rule."""
    last_committed = _int(second.get("wsrep_last_committed"))
    cached_downto = _int(second.get("wsrep_local_cached_downto"))
    applied_rounded = _round(applied_exact, 4) if applied_exact is not None else None
    out = {
        "local_cached_downto": cached_downto,
        "last_committed": last_committed,
        "cached_seqnos": None,
        "safety_gap": None,
        "safe_ist_seqno": None,
        "safe_seqnos": None,
        "applied_per_s": applied_rounded,
        "scope": "this_node_as_donor",
        "donor_coverage_estimate_s": None,
        "headline": None,
        "summary": None,
    }
    if cached_downto is None or last_committed is None:
        out["summary"] = (
            "Write-set cache IST coverage is unavailable because wsrep_local_cached_downto "
            "or wsrep_last_committed was not reported."
        )
        return out
    if cached_downto < 0:
        out["summary"] = (
            "The write-set cache is empty (wsrep_local_cached_downto is %d), "
            "so this node cannot serve IST right now." % cached_downto
        )
        return out
    if last_committed < 0:
        out["summary"] = (
            "No write set has been applied yet (wsrep_last_committed is %d), "
            "so write-set cache IST coverage cannot be estimated." % last_committed
        )
        return out
    if last_committed < cached_downto:
        out["summary"] = (
            "wsrep_last_committed (%d) is below wsrep_local_cached_downto (%d), "
            "so write-set cache IST coverage cannot be estimated." % (last_committed, cached_downto)
        )
        return out

    cached_seqnos = last_committed - cached_downto
    safety_gap = min(cached_seqnos >> IST_SAFETY_SHIFT, IST_SAFETY_CAP)
    safe_ist_seqno = cached_downto + safety_gap
    safe_seqnos = cached_seqnos - safety_gap
    out.update(
        cached_seqnos=cached_seqnos,
        safety_gap=safety_gap,
        safe_ist_seqno=safe_ist_seqno,
        safe_seqnos=safe_seqnos,
    )
    if applied_exact is None:
        out["summary"] = (
            "%s write sets are in the write-set cache (%s after GCS's IST safety gap), "
            "but the applied write-set rate is unavailable."
            % (_count_text(cached_seqnos), _count_text(safe_seqnos))
        )
        return out
    if applied_exact <= 0:
        out["summary"] = (
            "No writes were applied in the window, so write-set cache coverage time "
            "at the current rate cannot be estimated (%s write sets in cache, %s after GCS's IST safety gap)."
            % (_count_text(cached_seqnos), _count_text(safe_seqnos))
        )
        return out

    window_s = _divide(safe_seqnos, applied_exact)
    if window_s is None:
        out["summary"] = "The donor coverage estimate is unknown because its duration exceeds the supported numeric range."
        notes.append(out["summary"])
        return out
    out["donor_coverage_estimate_s"] = _round(window_s, 2)
    if 0 < window_s < 0.1:
        dur_text = "<0.1 s"
    elif 0 < window_s < 1:
        dur_text = "%.1f s" % window_s
    else:
        dur_text = _duration_text(int(round(window_s)))
    out["headline"] = (
        "A node that leaves now can rejoin from this node's write-set cache without a full copy "
        "if it returns within about %s at the current write rate." % dur_text
    )
    out["summary"] = (
        "Donor coverage estimate for another node rejoining with this node as its donor: "
        "about %s of writes at the current rate (%s write sets/s; %s of %s cached write sets "
        "after GCS's IST safety gap). The write-set cache evicts by byte size, so this assumes "
        "similar write-set sizes. IST also requires matching write-set history and an eligible donor. "
        "Only this donor is measured."
        % (dur_text, _count_text(_round(applied_exact, 2)),
           _count_text(safe_seqnos), _count_text(cached_seqnos))
    )
    return out


def _finding(findings, status, key, title, text):
    findings.append({"id": key, "status": status, "title": title, "text": text})


def _conflict_status(delta, rate_exact):
    if delta is None or delta <= 0:
        return None
    if rate_exact is not None and rate_exact >= CONFLICT_PROBLEM_PER_S and delta >= CONFLICT_MIN_EVENTS:
        return "problem"
    return "watch"


def _format_delayed_peer(entry):
    if entry.get("uuid"):
        parts = [entry["uuid"]]
        if entry.get("addr"):
            parts.append("at %s" % entry["addr"])
        if entry.get("count") is not None:
            parts.append("count %d" % entry["count"])
        return " ".join(parts)
    return str(entry.get("raw") or "unknown")


def window(first, second, elapsed_s):
    """Build a ``galera-window-1.0`` report from two wsrep status samples taken
    *elapsed_s* seconds apart on the same node. Pure (no I/O)."""
    a = parse_status(first)
    b = parse_status(second)
    elapsed = _valid_elapsed(elapsed_s)
    notes = [DELAYED_NOTE]

    up_a, up_b = _uptime(a), _uptime(b)
    restarted = up_a is not None and up_b is not None and up_b < up_a
    if restarted:
        notes.append(
            "The server restarted between the two samples (Uptime decreased from %d s to %d s), "
            "so window rates and deltas were not computed." % (up_a, up_b)
        )
    invalid_window = restarted
    if (not restarted and up_a is not None and up_b is not None and elapsed is not None
            and up_b - up_a + UPTIME_SLACK_S < elapsed):
        invalid_window = True
        notes.append(
            "Uptime advanced by %d s over %.3g s, less than elapsed time allows even with "
            "whole-second resolution slack. One server lifetime could not be established, "
            "so window rates and deltas were not computed." % (up_b - up_a, elapsed)
        )
    for name in ("wsrep_gcomm_uuid", "wsrep_local_state_uuid"):
        if name in a or name in b:
            before, after = _uuid(a.get(name)), _uuid(b.get(name))
            if before is None or after is None or before != after:
                invalid_window = True
                notes.append(
                    "%s changed or was unavailable in one sample, so window rates and deltas "
                    "were not computed across different or unverified node histories." % name
                )
    flush_a = _int(a.get("Uptime_since_flush_status"))
    flush_b = _int(b.get("Uptime_since_flush_status"))
    if (flush_a is not None and flush_b is not None and
            (flush_b < flush_a or (elapsed is not None and flush_b - flush_a + UPTIME_SLACK_S < elapsed))):
        invalid_window = True
        notes.append(
            "Uptime_since_flush_status shows a statistics reset during the window, "
            "so window rates and deltas were not computed."
        )
    if elapsed is None:
        notes.append("Elapsed time between samples was not positive, so per-second rates could not be computed.")

    backwards = []
    invalid_neg = []
    invalid_numbers = set()

    def integer(status, name):
        value = _int(status.get(name))
        if value is None and name in status and status[name] != "":
            invalid_numbers.add(name)
        return value

    def rate(name, delta):
        entry, exact = _rate_entry(delta, elapsed)
        if delta is not None and elapsed is not None and exact is None:
            notes.append("The rate for %s is unknown because the calculation exceeded the supported numeric range." % name)
        return entry, exact

    def counter_delta(name):
        before, after = integer(a, name), integer(b, name)
        if before is None or after is None:
            return None
        if before < 0 or after < 0:
            if name not in invalid_neg:
                invalid_neg.append(name)
            return None
        if invalid_window:
            return None
        if after < before:
            if name not in backwards:
                backwards.append(name)
            return None
        return after - before

    rates = {}
    exact_rates = {}
    for key, name in _RATE_COUNTERS:
        delta = counter_delta(name)
        rates[key], exact_rates[key] = rate(name, delta)

    # wsrep_last_committed: -1 is Galera's initial undefined seqno, not a count.
    lc_a, lc_b = integer(a, "wsrep_last_committed"), integer(b, "wsrep_last_committed")
    if lc_a is None or lc_b is None or invalid_window:
        lc_delta = None
    elif lc_a < 0 or lc_b < 0:
        lc_delta = None
        notes.append(
            "wsrep_last_committed was -1 (no applied write set) in at least one sample, "
            "so the applied write-set rate was not computed."
        )
    elif lc_b < lc_a:
        lc_delta = None
        backwards.append("wsrep_last_committed")
    else:
        lc_delta = lc_b - lc_a
    rates["last_committed"], exact_rates["last_committed"] = rate("wsrep_last_committed", lc_delta)

    # Flow control pause fraction from cumulative wsrep_flow_control_paused_ns.
    fc_ns_delta = counter_delta("wsrep_flow_control_paused_ns")
    rates["flow_control_paused_ns"], fc_ns_exact = rate("wsrep_flow_control_paused_ns", fc_ns_delta)
    fc_frac_exact = None
    fc_frac_reported = None
    if fc_ns_exact is not None:
        raw_frac = fc_ns_exact / 1e9
        fc_frac_exact = min(1.0, max(0.0, raw_frac))
        if 0 < fc_frac_exact < 1e-6:
            fc_frac_reported = fc_frac_exact
        else:
            fc_frac_reported = _round(fc_frac_exact, 6)
    rates["flow_control_paused"] = fc_frac_reported

    # wsrep_flow_control_sent and _recv are reset together by FLUSH [GLOBAL] STATUS:
    # report deltas only when neither went backwards.
    fc_sent_a, fc_sent_b = integer(a, "wsrep_flow_control_sent"), integer(b, "wsrep_flow_control_sent")
    fc_recv_a, fc_recv_b = integer(a, "wsrep_flow_control_recv"), integer(b, "wsrep_flow_control_recv")
    sent_back = fc_sent_a is not None and fc_sent_b is not None and fc_sent_b < fc_sent_a
    recv_back = fc_recv_a is not None and fc_recv_b is not None and fc_recv_b < fc_recv_a
    sent_neg = (fc_sent_a is not None and fc_sent_a < 0) or (fc_sent_b is not None and fc_sent_b < 0)
    recv_neg = (fc_recv_a is not None and fc_recv_a < 0) or (fc_recv_b is not None and fc_recv_b < 0)
    if sent_neg:
        invalid_neg.append("wsrep_flow_control_sent")
    if recv_neg:
        invalid_neg.append("wsrep_flow_control_recv")
    if invalid_window:
        fc_sent_delta = None
        fc_recv_delta = None
    elif sent_back or recv_back:
        fc_sent_delta = None
        fc_recv_delta = None
        notes.append(
            "wsrep_flow_control_sent or wsrep_flow_control_recv went backwards between samples "
            "(statistics reset or provider restart), so neither flow-control event delta was computed."
        )
    else:
        fc_sent_delta = (None if (fc_sent_a is None or fc_sent_b is None or sent_neg)
                         else fc_sent_b - fc_sent_a)
        fc_recv_delta = (None if (fc_recv_a is None or fc_recv_b is None or recv_neg)
                         else fc_recv_b - fc_recv_a)
    rates["flow_control_sent"], _ = rate("wsrep_flow_control_sent", fc_sent_delta)
    rates["flow_control_recv"], _ = rate("wsrep_flow_control_recv", fc_recv_delta)

    if backwards:
        notes.append(
            "Counter(s) went backwards between samples (provider restart or reset), so no rate "
            "was computed for: %s." % ", ".join(backwards)
        )
    if invalid_neg:
        notes.append(
            "Negative counter value reported for %s, so no rate was computed for it."
            % ", ".join(invalid_neg)
        )

    # Instantaneous gauges from the second sample.
    recv_q_a = integer(a, "wsrep_local_recv_queue")
    recv_q_b = integer(b, "wsrep_local_recv_queue")
    send_q_b = integer(b, "wsrep_local_send_queue")
    fc_active_a = _bool(a.get("wsrep_flow_control_active"))
    fc_requested_a = _bool(a.get("wsrep_flow_control_requested"))
    fc_active = _bool(b.get("wsrep_flow_control_active"))
    fc_requested = _bool(b.get("wsrep_flow_control_requested"))
    applier_threads = integer(b, "wsrep_applier_thread_count")
    thread_count = integer(b, "wsrep_thread_count")
    now_block = {
        "local_recv_queue": recv_q_b,
        "local_send_queue": send_q_b,
        "flow_control_active": fc_active,
        "flow_control_requested": fc_requested,
        "applier_thread_count": applier_threads,
        "thread_count": thread_count,
        "open_transactions": integer(b, "wsrep_open_transactions"),
        "last_committed": lc_b,
        "uptime_s": up_b,
    }

    # Values reset by FLUSH [GLOBAL] STATUS (labelled with their scope).
    since_reset = {
        "scope": "since_last_flush_status",
        "label": SINCE_RESET_LABEL,
    }
    raw_fc_paused = _bounded_number(b.get("wsrep_flow_control_paused"))
    if raw_fc_paused is None and b.get("wsrep_flow_control_paused"):
        invalid_numbers.add("wsrep_flow_control_paused")
    if raw_fc_paused is not None and raw_fc_paused < 0:
        since_reset["flow_control_paused"] = None
        notes.append("wsrep_flow_control_paused reported %s (provider counter overflow)." % raw_fc_paused)
    else:
        since_reset["flow_control_paused"] = raw_fc_paused
    for key, name in _SINCE_RESET_NUMBERS:
        value = _bounded_number(b.get(name))
        if value is None and b.get(name):
            invalid_numbers.add(name)
        if value is not None and value < 0 and key.endswith("_avg"):
            since_reset[key] = None
            notes.append("%s reported %s (provider counter overflow)." % (name, value))
        else:
            since_reset[key] = value

    # IST write-set cache coverage estimate.
    for sample in (a, b):
        for name in ("Uptime", "Uptime_since_flush_status", "wsrep_local_cached_downto"):
            integer(sample, name)
    if invalid_numbers:
        notes.append(
            "Invalid or out-of-range numeric status value; measurement is unknown for: %s."
            % ", ".join(sorted(invalid_numbers))
        )
    ist = _ist_estimate(b, exact_rates["last_committed"], notes)

    # EVS replication latency and delayed peers.
    latency, latency_err = parse_evs_latency(b.get("wsrep_evs_repl_latency"))
    if latency_err:
        notes.append(latency_err)
    delayed, delayed_bad = parse_evs_delayed(b.get("wsrep_evs_delayed"))
    if delayed_bad:
        notes.append(
            "wsrep_evs_delayed contained unrecognized evidence (%s); expected <uuid>:<addr>:<count>. "
            "These entries are unknown and are not counted as identified peers."
            % _text(", ".join(delayed_bad[:5]), 512)
        )

    # ---- findings (cluster.py shape and severity scale) ---------------------
    findings = []
    window_phrase = ("this %s s window" % _count_text(_round(elapsed, 1))) if elapsed is not None else "this window"
    over_phrase = ("over %s s" % _count_text(_round(elapsed, 1))) if elapsed is not None else "between samples"

    # 1. flow_control_now
    if fc_frac_exact is not None and fc_frac_exact >= FLOW_CONTROL_WATCH:
        fc_status = "problem" if fc_frac_exact >= FLOW_CONTROL_PROBLEM else "watch"
        if fc_sent_delta is not None and fc_sent_delta > 0:
            sent_text = (
                "This node sent %s flow-control pause %s in the window (wsrep_flow_control_sent), "
                "so this node triggered flow control."
                % (_count_text(fc_sent_delta), "event" if fc_sent_delta == 1 else "events")
            )
        elif fc_sent_delta == 0 and (fc_requested_a is True or fc_requested is True):
            when = "first sample" if fc_requested_a is True else "second sample"
            sent_text = (
                "The sent counter did not increase between samples (wsrep_flow_control_sent delta 0). "
                "wsrep_flow_control_requested was true in the %s, so this node had a pause request. "
                "The origin of the remaining paused time is unknown." % when
            )
        elif fc_sent_delta == 0:
            sent_text = (
                "The sent counter did not increase between samples (wsrep_flow_control_sent delta 0). "
                "The origin of the paused time is unknown; an unobserved reset can hide new local pauses."
            )
            if fc_active_a is True or fc_active is True:
                sent_text += " wsrep_flow_control_active was true in at least one sample; it does not identify the requester."
        else:
            sent_text = (
                "Whether this node sent flow-control pauses in the window is unknown because "
                "wsrep_flow_control_sent was missing or reset during the window."
            )
        _finding(
            findings, fc_status, "flow_control_now",
            "Flow control paused replication in this window",
            "Replication waited on flow control for %s of %s "
            "(from wsrep_flow_control_paused_ns). %s"
            % (cluster.flow_percent(fc_frac_exact), window_phrase, sent_text),
        )

    # 2. cert_failures_now
    cert_delta = rates["local_cert_failures"]["delta"]
    cert_exact = exact_rates["local_cert_failures"]
    cert_status = _conflict_status(cert_delta, cert_exact)
    if cert_status is not None:
        rate_part = ("%s/s, " % _count_text(_round(cert_exact, 2))) if cert_exact is not None else ""
        _finding(
            findings, cert_status, "cert_failures_now",
            "Certification failures in this window",
            "%s certification %s occurred in %s (%swsrep_local_cert_failures). "
            "A certification failure happens when a local transaction's write set conflicts with a "
            "concurrent write from another node and Galera rolls it back."
            % (_count_text(cert_delta), "failure" if cert_delta == 1 else "failures", window_phrase, rate_part),
        )

    # 3. bf_aborts_now
    bf_delta = rates["local_bf_aborts"]["delta"]
    bf_exact = exact_rates["local_bf_aborts"]
    bf_status = _conflict_status(bf_delta, bf_exact)
    if bf_status is not None:
        rate_part = ("%s/s, " % _count_text(_round(bf_exact, 2))) if bf_exact is not None else ""
        _finding(
            findings, bf_status, "bf_aborts_now",
            "Brute-force aborts in this window",
            "%s brute-force %s occurred in %s (%swsrep_local_bf_aborts). "
            "A brute-force abort happens when a high-priority replicated transaction or total-order DDL "
            "aborts a local transaction that holds a conflicting lock."
            % (_count_text(bf_delta), "abort" if bf_delta == 1 else "aborts", window_phrase, rate_part),
        )

    # 4. recv_queue_growing
    if not invalid_window and recv_q_a is not None and recv_q_b is not None and recv_q_a > 0 and recv_q_b > recv_q_a:
        if applier_threads is not None:
            applier_ctx = "wsrep_applier_thread_count is %d" % applier_threads
        elif thread_count is not None:
            applier_ctx = (
                "wsrep_applier_thread_count is not reported by this server "
                "(wsrep_thread_count is %d)" % thread_count
            )
        else:
            applier_ctx = "wsrep_applier_thread_count was not reported"
        cert_deps = since_reset.get("cert_deps_distance")
        if cert_deps is not None:
            deps_ctx = (
                "wsrep_cert_deps_distance is %s (mean seqno distance without certification "
                "dependencies since the last status reset)" % _count_text(_round(cert_deps, 2))
            )
        else:
            deps_ctx = "wsrep_cert_deps_distance was not reported"
        _finding(
            findings, "watch", "recv_queue_growing",
            "Receive queue is growing",
            "wsrep_local_recv_queue grew from %d to %d %s, so incoming write sets arrived "
            "faster than this node applied them. Context: %s; %s."
            % (recv_q_a, recv_q_b, over_phrase, applier_ctx, deps_ctx),
        )

    # 5. evs_delayed
    if delayed:
        shown = [_format_delayed_peer(entry) for entry in delayed[:10]]
        if len(delayed) > 10:
            shown.append("and %d more" % (len(delayed) - 10))
        _finding(
            findings, "watch", "evs_delayed",
            "Retained EVS peer delay evidence",
            "wsrep_evs_delayed contains retained delay evidence for %d %s (%s). Recovered peers remain "
            "until their score decays. This evidence does not establish a current delay."
            % (len(delayed), "peer" if len(delayed) == 1 else "peers", ", ".join(shown)),
        )

    return {
        "schema": SCHEMA_VERSION,
        "interval_s": _round(elapsed, 3) if elapsed is not None else None,
        "rates": rates,
        "now": now_block,
        "since_reset": since_reset,
        "ist": ist,
        "latency": latency,
        "delayed": delayed,
        "findings": findings,
        "notes": notes,
    }


# ---- cumulative findings a bound window replaces (pure) ----------------------

def superseded_findings(report):
    """The cumulative finding ids a bound health window replaces, by its shape.

    ``flow_control`` only when the window computed a current flow-control
    judgment from valid counters: both samples proved on one node, a valid
    window, and the wsrep_flow_control_paused_ns delta and rate present.
    ``cert_failures`` only when both conflict counter deltas
    (wsrep_local_cert_failures and wsrep_local_bf_aborts) were computed.
    Anything less, such as an unproved sample, a restart, a statistics reset
    or a missing counter, supersedes nothing so the cumulative findings stay
    visible. Pure (no I/O); the caller never passes client-supplied claims.
    """
    supersedes = []
    rates = report.get("rates") if isinstance(report, dict) else None
    if not isinstance(rates, dict):
        return supersedes
    paused = rates.get("flow_control_paused_ns")
    if isinstance(paused, dict) and paused.get("delta") is not None and paused.get("rate") is not None:
        supersedes.append("flow_control")
    conflicts = [rates.get("local_cert_failures"), rates.get("local_bf_aborts")]
    if all(isinstance(entry, dict) and entry.get("delta") is not None for entry in conflicts):
        supersedes.append("cert_failures")
    return supersedes


# ---- live sampling (read-only) ----------------------------------------------

class _SampleReport(dict):
    """Keep live identity proof outside the pure window report's JSON fields.

    Only sample_window can establish this proof. The HTTP handler must never
    infer availability from client input, rates or a diagnostic sentence.
    """

    def __init__(self, report, available=False, message=IDENTITY_UNAVAILABLE):
        super(_SampleReport, self).__init__(report)
        self._available = available
        self._unavailable_message = None if available else message


# Verified error numbers from MySQL/PXC share/messages_to_clients.txt,
# include/errmsg.h and MariaDB sql/share/errmsg-utf8.txt (1969).
_AUTH_ERROR_CODES = frozenset((1045, 1129, 1130, 1698, 1820, 1862, 3118, 3955))
_PRIVILEGE_ERROR_CODES = frozenset((1044, 1142, 1143, 1227, 1370))
_LOST_CONNECTION_CODES = frozenset((2006, 2013, 2055))
_CONNECT_ERROR_CODES = frozenset((2001, 2002, 2003, 2004))
_TIMEOUT_ERROR_CODES = frozenset((1969, 3024))
_MARKER_RE = re.compile(
    r"SELECT '(myflames_evidence_[0-9a-f]{32})'(?:" + re.escape(dbops._DETACHED_WSREP_FROM) + r")?;\n")


class _TransportProbe(object):
    """Observe transport failures before TargetEvidenceConnection wraps them.

    Never alters SQL, flags, output or exceptions; TargetEvidenceConnection's
    identity checks and sticky refusal semantics remain completely intact.
    """

    def __init__(self, conn):
        self._conn = conn
        self.last_error = None
        self.last_sql = None

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def run(self, sql, extra_flags=None, **kwargs):
        self.last_error = None
        self.last_sql = sql
        try:
            return self._conn.run(sql, extra_flags=extra_flags, **kwargs)
        except BaseException as exc:
            self.last_error = exc
            raise


def _diagnostic_text(exc):
    """Strip any MariaDB echoed SQL before the client's closing separator."""
    text = str(exc or "")
    boundary = text.rfind("\n--------------\n")
    if boundary >= 0:
        return text[boundary + len("\n--------------\n"):]
    return text


def _partial_completed_prefix(probe, orig):
    """True when a server-side line-2 PartialReadError carried the evidence
    prefix marker (so TargetEvidenceConnection only rejected it for identity)."""
    if not isinstance(orig, PartialReadError):
        return False
    err_match = dbops._target_error_match(str(orig))
    if not err_match or int(err_match.group(2)) != 2 or 2000 <= int(err_match.group(1)) <= 2999:
        return False
    match = _MARKER_RE.search(probe.last_sql or "")
    if not match:
        return False
    return (match.group(1) + "\n") in (orig.stdout or "")


def _sample_error(orig):
    """Classify a transport, auth, timeout or privilege failure into a plain
    sentence without exposing raw client stderr or an identity_outcome tag."""
    if isinstance(orig, ClientAuthPluginError):
        return ClientAuthPluginError(
            "Authentication failed because the selected database client cannot load the "
            "account's authentication plugin."
        )
    if isinstance(orig, ClientMissingError):
        return ClientMissingError()
    if isinstance(orig, TimeoutError):
        return ConnectorError("Reading Galera status timed out.")

    diagnostic = _diagnostic_text(orig)
    lower = diagnostic.lower()
    code = dbops.error_code(diagnostic)

    if code in _TIMEOUT_ERROR_CODES or "timed out" in lower:
        return ConnectorError("Reading Galera status timed out.")
    if code == 2059:
        return ClientAuthPluginError(
            "Authentication failed because the selected database client cannot load the "
            "account's authentication plugin."
        )
    if code in _AUTH_ERROR_CODES or "password has expired" in lower:
        return ConnectorError("Authentication failed while connecting to the database server.")
    if code in _PRIVILEGE_ERROR_CODES or "command denied" in lower:
        return ConnectorError("This account lacks the privileges required to read Galera status.")
    if code in _LOST_CONNECTION_CODES or "lost connection to" in lower:
        return ConnectorError("Lost the connection to the database server while sampling Galera status.")
    if code == 2005:
        return ConnectorError("Could not find the database server host name while sampling Galera status.")
    if code == 2026:
        return ConnectorError("TLS connection to the database server failed while sampling Galera status.")
    if code == 1040:
        return ConnectorError("The database server refused the connection because too many connections are open.")
    if (code in _CONNECT_ERROR_CODES or "can't connect" in lower
            or "cannot execute mysql client binary" in lower
            or "no tunnel was opened" in lower
            or isinstance(orig, OSError)):
        return ConnectorError("Could not connect to the database server to sample Galera status.")
    return ConnectorError("Could not read Galera status from the database server.")


def _check_interval(interval_s):
    if isinstance(interval_s, bool) or not isinstance(interval_s, int) \
            or not MIN_INTERVAL <= interval_s <= MAX_INTERVAL:
        raise ValueError("Choose a sampling interval from %d to %d seconds." % (MIN_INTERVAL, MAX_INTERVAL))
    return interval_s


def sample_window(conn, interval_s=DEFAULT_INTERVAL, sleep=None, clock=None):
    """Read two identity-bound status snapshots, *interval_s* seconds apart.

    The connector can start a new client for every read. A shared evidence
    scope binds each status body to its packet's identity and rejects changes
    between packets, including a routed endpoint reaching a different node.
    Transport, authentication, timeout and privilege failures raise a plain
    :class:`ConnectorError` (never raw client stderr) instead of being reported
    as an identity mismatch.
    """
    interval_s = _check_interval(interval_s)
    if sleep is None and read_cancel.current() is None:
        sleep = time.sleep
    clock = clock or time.monotonic
    read_cancel.check()
    probe = _TransportProbe(conn)
    bound = dbops.TargetEvidenceConnection(probe)
    reader = Reader(bound, TAG)

    def read_sample():
        try:
            sample = parse_status(reader.rows(STATUS_SQL))
            bound.check()
        except ConnectorError as exc:
            read_cancel.check()
            orig = probe.last_error
            if orig is not None:
                if (getattr(exc, "identity_outcome", None) == "identity_unavailable"
                        and _partial_completed_prefix(probe, orig)):
                    return {}, False, IDENTITY_UNAVAILABLE
                if not isinstance(orig, (ConnectorError, OSError)):
                    raise orig from None
                raise _sample_error(orig) from None
            if getattr(exc, "identity_outcome", None) != "identity_unavailable":
                raise _sample_error(exc) from None
            return {}, False, IDENTITY_UNAVAILABLE
        if not cluster.provider_loaded(bound.variables):
            return {}, False, NO_PROVIDER
        node_uuid = _uuid(sample.get("wsrep_gcomm_uuid"))
        proved = bool(node_uuid and node_uuid == _uuid((bound.variables or {}).get("wsrep_gcomm_uuid")))
        return sample, proved, IDENTITY_UNAVAILABLE

    first, first_proved, message = read_sample()
    t1 = clock()
    if not first_proved:
        report = window({}, {}, None)
        report["notes"].append(
            "The first sample's server identity and wsrep_gcomm_uuid could not be verified. "
            "Window rates and deltas were not computed."
        )
        return _SampleReport(report, message=message)
    read_cancel.wait(interval_s, sleep)
    read_cancel.check()
    second, second_proved, message = read_sample()
    t2 = clock()
    if not second_proved:
        # Do not publish unbound second-sample gauges or cache estimates.
        report = window(first, {}, t2 - t1)
        report["notes"].append(
            "The two samples could not be verified as the same server identity and wsrep_gcomm_uuid. "
            "Window rates and deltas were not computed."
        )
        return _SampleReport(report, message=message)
    return _SampleReport(window(first, second, t2 - t1), available=True)
