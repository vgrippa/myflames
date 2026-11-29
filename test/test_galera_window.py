"""Tests for myflames.galera_window: two-sample Galera wsrep rates and findings.

Combines synthetic status pairs with the live MariaDB Galera and Percona
XtraDB Cluster recordings in test/fixtures/cluster/ (building second samples by
applying explicit deltas). No live server or Docker container is required.
"""
import ast
import copy
import json
import re
import threading
import unittest
from pathlib import Path
from unittest import mock

from myflames import cluster, connection_groups, connector, dbops, galera_window, health, read_cancel
from _perf_replay import FakeTime, batch
from test_chart_data import validate

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "cluster"
ROOT = Path(__file__).resolve().parent.parent
TAG = "/*myflames:cluster*/ "
EXPECTED_TOP_KEYS = {
    "schema", "interval_s", "rates", "now", "since_reset",
    "ist", "latency", "delayed", "findings", "notes",
}


def load_fixture_rows(name):
    with (FIXTURES / (name + ".json")).open(encoding="utf-8") as handle:
        data = json.load(handle)
    return data["queries"]["wsrep_status"]["rows"]


def load_fixture_status(name, uptime=3600):
    status = galera_window.parse_status(load_fixture_rows(name))
    if uptime is not None:
        status["Uptime"] = str(uptime)
    return status


def apply_deltas(base, deltas=None, overrides=None):
    """Return a copy of *base* with numeric deltas added and explicit overrides applied."""
    out = dict(base)
    for key, delta in (deltas or {}).items():
        current = int(out.get(key, "0"))
        out[key] = str(current + delta)
    for key, value in (overrides or {}).items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = str(value)
    return out


def collect_strings(obj):
    """Yield every string value inside a JSON-like structure."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for value in obj.values():
            for text in collect_strings(value):
                yield text
    elif isinstance(obj, list):
        for item in obj:
            for text in collect_strings(item):
                yield text


def assert_clean_report(testcase, report):
    testcase.assertEqual(set(report.keys()), EXPECTED_TOP_KEYS)
    testcase.assertEqual(report["schema"], "galera-window-1.0")
    json.dumps(report, allow_nan=False)
    for finding in report["findings"]:
        testcase.assertTrue({"id", "status", "title", "text"}.issubset(set(finding.keys())))
        testcase.assertIn(finding["status"], cluster.STATUSES)
        testcase.assertIn(finding["id"], galera_window.RULES)
    for text in collect_strings(report):
        testcase.assertNotIn("\u2014", text, "Em dash in user-facing text: %r" % text)
        testcase.assertNotIn("gcache", text.lower(), "Forbidden term in user-facing text: %r" % text)


def find_finding(report, finding_id):
    matches = [f for f in report["findings"] if f["id"] == finding_id]
    return matches[0] if matches else None


class FakeConn(object):
    """Minimal connection double returning canned batch status rows."""

    def __init__(self, samples, clock=None, identities=None):
        self.samples = list(samples)
        self.clock = clock
        self.calls = []
        self.identities = list(identities) if identities is not None else None

    def run(self, sql, extra_flags=None, timeout=None, **kwargs):
        self.calls.append((sql, list(extra_flags or []), timeout))
        if self.clock is not None:
            self.clock.now += self.clock.query_s
        if not self.samples:
            raise AssertionError("More status queries than canned samples")
        sample = self.samples.pop(0)
        if isinstance(sample, dict):
            rows = sorted(sample.items())
        else:
            rows = sample
        # Replay real evidence framing at the transport boundary. The binder,
        # its identity checks and SQL classification are never mocked.
        identity = (self.identities.pop(0) if self.identities is not None else {
            "server_id": "1", "hostname": "galera-1", "port": "3306",
            "version": "11.8.9-MariaDB", "wsrep_provider": "/usr/lib/galera/libgalera_smm.so",
            "wsrep_gcomm_uuid": dict(rows).get("wsrep_gcomm_uuid"),
        })
        marker = re.search(r"SELECT '(myflames_evidence_[0-9a-f]{32})';\n", sql)
        if marker:
            rows = list(identity.items()) + [(marker.group(1),)] + list(rows)
        return batch(rows)


class ParseStatusTests(unittest.TestCase):
    def test_parses_live_mariadb_and_pxc_fixtures(self):
        for name in (
            "galera-healthy-galera-1", "galera-healthy-galera-2", "galera-healthy-galera-3",
            "pxc-healthy-pxc-1", "pxc-healthy-pxc-2", "pxc-healthy-pxc-3",
        ):
            with self.subTest(fixture=name):
                rows = load_fixture_rows(name)
                parsed = galera_window.parse_status(rows)
                self.assertIn("wsrep_last_committed", parsed)
                self.assertIn("wsrep_flow_control_paused_ns", parsed)
                self.assertIn("wsrep_local_cached_downto", parsed)
                self.assertTrue(all(isinstance(v, str) for v in parsed.values()))

    def test_filters_non_wsrep_keeps_uptime_and_tolerates_missing(self):
        rows = [
            ["wsrep_replicated", "42"],
            ["Uptime", "1234"],
            ["Questions", "9999"],
            ["Threads_connected", "5"],
            ["wsrep_evs_delayed", None],
            ["wsrep_empty_only"],
            [],
            [None, "ignored"],
        ]
        parsed = galera_window.parse_status(rows)
        self.assertEqual(parsed, {
            "wsrep_replicated": "42",
            "Uptime": "1234",
            "wsrep_evs_delayed": "",
            "wsrep_empty_only": "",
        })
        self.assertEqual(galera_window.parse_status([]), {})
        self.assertEqual(galera_window.parse_status(None), {})

    def test_normalizes_lowercase_uptime_and_accepts_dict(self):
        parsed = galera_window.parse_status({"uptime": 500, "wsrep_replicated": 7, "Other": "x"})
        self.assertEqual(parsed, {"Uptime": "500", "wsrep_replicated": "7"})


class WindowRatesTests(unittest.TestCase):
    def test_normal_rates_from_live_galera_fixture(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=1000)
        second = apply_deltas(
            first,
            deltas={
                "Uptime": 5,
                "wsrep_replicated": 25,
                "wsrep_replicated_bytes": 50000,
                "wsrep_received": 40,
                "wsrep_received_bytes": 80000,
                "wsrep_local_commits": 20,
                "wsrep_local_cert_failures": 0,
                "wsrep_local_bf_aborts": 0,
                "wsrep_local_replays": 1,
                "wsrep_last_committed": 60,
                "wsrep_flow_control_paused_ns": 250000000,  # 0.25 s in 5 s = 0.05
                "wsrep_flow_control_sent": 0,
                "wsrep_flow_control_recv": 2,
            },
            overrides={
                "wsrep_local_recv_queue": "0",
                "wsrep_local_send_queue": "1",
                "wsrep_flow_control_active": "false",
                "wsrep_flow_control_requested": "false",
            },
        )
        report = galera_window.window(first, second, 5.0)
        assert_clean_report(self, report)
        self.assertEqual(report["interval_s"], 5)
        rates = report["rates"]
        self.assertEqual(rates["replicated"], {"delta": 25, "rate": 5})
        self.assertEqual(rates["replicated_bytes"], {"delta": 50000, "rate": 10000})
        self.assertEqual(rates["received"], {"delta": 40, "rate": 8})
        self.assertEqual(rates["received_bytes"], {"delta": 80000, "rate": 16000})
        self.assertEqual(rates["local_commits"], {"delta": 20, "rate": 4})
        self.assertEqual(rates["local_cert_failures"], {"delta": 0, "rate": 0})
        self.assertEqual(rates["local_bf_aborts"], {"delta": 0, "rate": 0})
        self.assertEqual(rates["local_replays"], {"delta": 1, "rate": 0.2})
        self.assertEqual(rates["last_committed"], {"delta": 60, "rate": 12})
        self.assertEqual(rates["flow_control_paused"], 0.05)
        self.assertEqual(rates["flow_control_paused_ns"], {"delta": 250000000, "rate": 50000000})
        self.assertEqual(rates["flow_control_sent"], {"delta": 0, "rate": 0})
        self.assertEqual(rates["flow_control_recv"], {"delta": 2, "rate": 0.4})
        self.assertEqual(report["now"]["local_recv_queue"], 0)
        self.assertEqual(report["now"]["local_send_queue"], 1)
        self.assertIs(report["now"]["flow_control_active"], False)
        self.assertIs(report["now"]["flow_control_requested"], False)
        self.assertEqual(report["now"]["applier_thread_count"], 1)
        self.assertEqual(report["since_reset"]["scope"], "since_last_flush_status")
        self.assertIn("FLUSH", report["since_reset"]["label"])
        self.assertEqual(report["since_reset"]["cert_deps_distance"], 1.4)
        self.assertEqual(report["since_reset"]["apply_window"], 1)
        self.assertEqual(report["since_reset"]["commit_window"], 1)
        self.assertEqual(report["since_reset"]["local_recv_queue_max"], 2)
        self.assertEqual(report["findings"], [])

    def test_normal_rates_from_live_pxc_fixture(self):
        first = load_fixture_status("pxc-healthy-pxc-2", uptime=2000)
        second = apply_deltas(
            first,
            deltas={
                "Uptime": 10,
                "wsrep_replicated": 100,
                "wsrep_replicated_bytes": 102400,
                "wsrep_received": 50,
                "wsrep_received_bytes": 51200,
                "wsrep_local_commits": 100,
                "wsrep_last_committed": 150,
            },
        )
        report = galera_window.window(first, second, 10.0)
        assert_clean_report(self, report)
        self.assertEqual(report["rates"]["replicated"], {"delta": 100, "rate": 10})
        self.assertEqual(report["rates"]["last_committed"], {"delta": 150, "rate": 15})
        # PXC status omits wsrep_applier_thread_count and reports wsrep_thread_count.
        self.assertIsNone(report["now"]["applier_thread_count"])
        self.assertEqual(report["now"]["thread_count"], 3)
        # Real scientific-notation EVS latency from pxc-healthy-pxc-2.json.
        self.assertAlmostEqual(report["latency"]["min_s"], 9.1e-05)
        self.assertAlmostEqual(report["latency"]["avg_s"], 0.000239933)
        self.assertAlmostEqual(report["latency"]["max_s"], 0.000560208)
        self.assertAlmostEqual(report["latency"]["stddev_s"], 0.000166829)
        self.assertEqual(report["latency"]["count"], 5)
        self.assertEqual(report["findings"], [])

    def test_counter_going_backwards_yields_none_and_note_never_negative(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=1000)
        first["wsrep_replicated"] = "500"
        first["wsrep_flow_control_paused_ns"] = "9000000000"
        second = apply_deltas(
            first,
            deltas={"Uptime": 5, "wsrep_received": 20, "wsrep_last_committed": 20},
            overrides={"wsrep_replicated": "10", "wsrep_flow_control_paused_ns": "100"},
        )
        report = galera_window.window(first, second, 5.0)
        assert_clean_report(self, report)
        self.assertEqual(report["rates"]["replicated"], {"delta": None, "rate": None})
        self.assertEqual(report["rates"]["flow_control_paused_ns"], {"delta": None, "rate": None})
        self.assertIsNone(report["rates"]["flow_control_paused"])
        # Other counters that did not go backwards still compute normally.
        self.assertEqual(report["rates"]["received"], {"delta": 20, "rate": 4})
        self.assertTrue(any("wsrep_replicated" in n and "wsrep_flow_control_paused_ns" in n
                            for n in report["notes"]))

    def test_flow_control_sent_or_recv_reset_withholds_both_deltas(self):
        for reset_key in ("wsrep_flow_control_sent", "wsrep_flow_control_recv"):
            with self.subTest(reset_key=reset_key):
                first = load_fixture_status("galera-healthy-galera-1", uptime=1000)
                first["wsrep_flow_control_sent"] = "10"
                first["wsrep_flow_control_recv"] = "25"
                overrides = {reset_key: "1"}
                # Keep the other counter equal or higher; reset of one still invalidates both.
                second = apply_deltas(
                    first,
                    deltas={"Uptime": 5, "wsrep_flow_control_paused_ns": 1000000000},  # 20%
                    overrides=overrides,
                )
                report = galera_window.window(first, second, 5.0)
                assert_clean_report(self, report)
                self.assertEqual(report["rates"]["flow_control_sent"], {"delta": None, "rate": None})
                self.assertEqual(report["rates"]["flow_control_recv"], {"delta": None, "rate": None})
                # paused_ns is never reset by FLUSH STATUS, so window fraction still works.
                self.assertEqual(report["rates"]["flow_control_paused"], 0.2)
                finding = find_finding(report, "flow_control_now")
                self.assertIsNotNone(finding)
                self.assertEqual(finding["status"], "watch")
                self.assertIn("unknown", finding["text"].lower())
                self.assertTrue(any("wsrep_flow_control_sent" in n for n in report["notes"]))

    def test_server_restart_invalidates_all_rates_and_recv_queue_growth(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=5000)
        first["wsrep_local_recv_queue"] = "2"
        second = apply_deltas(
            first,
            deltas={"wsrep_replicated": 10, "wsrep_local_cert_failures": 5},
            overrides={"Uptime": "3", "wsrep_local_recv_queue": "4"},
        )
        report = galera_window.window(first, second, 5.0)
        assert_clean_report(self, report)
        for key in ("replicated", "received", "local_cert_failures", "local_bf_aborts",
                    "last_committed", "flow_control_sent", "flow_control_recv"):
            self.assertEqual(report["rates"][key], {"delta": None, "rate": None}, key)
        self.assertIsNone(report["rates"]["flow_control_paused"])
        self.assertIsNone(find_finding(report, "recv_queue_growing"))
        self.assertTrue(any("restarted" in n.lower() for n in report["notes"]))

    def test_last_committed_undefined_minus_one_not_subtracted(self):
        first = {"wsrep_last_committed": "-1", "wsrep_local_cached_downto": "-1"}
        second = {"wsrep_last_committed": "5", "wsrep_local_cached_downto": "1"}
        report = galera_window.window(first, second, 5.0)
        assert_clean_report(self, report)
        self.assertEqual(report["rates"]["last_committed"], {"delta": None, "rate": None})
        self.assertTrue(any("wsrep_last_committed" in n for n in report["notes"]))

    def test_non_positive_elapsed_gives_no_rates_and_note(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=100)
        second = apply_deltas(first, deltas={"wsrep_replicated": 10})
        report = galera_window.window(first, second, 0)
        assert_clean_report(self, report)
        self.assertIsNone(report["interval_s"])
        self.assertEqual(report["rates"]["replicated"], {"delta": 10, "rate": None})
        self.assertIsNone(report["rates"]["flow_control_paused"])
        self.assertTrue(any("not positive" in n.lower() for n in report["notes"]))


class FlowControlWindowVsSinceResetTests(unittest.TestCase):
    def test_live_storm_detected_even_when_since_reset_is_diluted(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=86400)
        first["wsrep_flow_control_paused"] = "0.02"
        first["wsrep_flow_control_paused_ns"] = "1728000000000"
        second = apply_deltas(
            first,
            deltas={
                "Uptime": 5,
                "wsrep_flow_control_paused_ns": 3000000000,  # 3 s of 5 s = 60%
                "wsrep_flow_control_sent": 4,
            },
            overrides={
                "wsrep_flow_control_paused": "0.02003",  # diluted below 10%
                "wsrep_flow_control_active": "true",
                "wsrep_flow_control_requested": "true",
            },
        )
        report = galera_window.window(first, second, 5.0)
        assert_clean_report(self, report)
        self.assertEqual(report["rates"]["flow_control_paused"], 0.6)
        self.assertAlmostEqual(report["since_reset"]["flow_control_paused"], 0.02003)
        self.assertIs(report["now"]["flow_control_active"], True)
        self.assertIs(report["now"]["flow_control_requested"], True)
        finding = find_finding(report, "flow_control_now")
        self.assertIsNotNone(finding)
        self.assertEqual(finding["status"], "problem")
        self.assertIn("60%", finding["text"])
        self.assertIn("4 flow-control pause events", finding["text"])

    def test_old_storm_calm_now_does_not_alert(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=86400)
        first["wsrep_flow_control_paused"] = "0.35"
        first["wsrep_flow_control_paused_ns"] = "30240000000000"
        second = apply_deltas(
            first,
            deltas={"Uptime": 5, "wsrep_flow_control_paused_ns": 0},
            overrides={"wsrep_flow_control_paused": "0.3499"},
        )
        report = galera_window.window(first, second, 5.0)
        assert_clean_report(self, report)
        self.assertEqual(report["rates"]["flow_control_paused"], 0)
        self.assertAlmostEqual(report["since_reset"]["flow_control_paused"], 0.3499)
        self.assertIsNone(find_finding(report, "flow_control_now"))

    def test_paused_ns_clamped_to_one_on_clock_jitter(self):
        first = {"wsrep_flow_control_paused_ns": "1000"}
        second = {"wsrep_flow_control_paused_ns": str(1000 + 5200000000)}  # 5.2 s in 5.0 s
        report = galera_window.window(first, second, 5.0)
        assert_clean_report(self, report)
        self.assertEqual(report["rates"]["flow_control_paused"], 1)
        finding = find_finding(report, "flow_control_now")
        self.assertEqual(finding["status"], "problem")
        self.assertIn("100%", finding["text"])


class IstEstimateTests(unittest.TestCase):
    def test_ist_estimate_uses_conservative_gcs_safety_gap(self):
        first = load_fixture_status("pxc-healthy-pxc-1", uptime=1000)
        first["wsrep_last_committed"] = "9900"
        first["wsrep_local_cached_downto"] = "1000"
        second = apply_deltas(
            first,
            deltas={"Uptime": 5, "wsrep_last_committed": 100},  # 20 write sets/s, last_committed=10000
        )
        report = galera_window.window(first, second, 5.0)
        assert_clean_report(self, report)
        ist = report["ist"]
        # range = 10000 - 1000 = 9000; safety_gap = 9000 >> 7 = 70; safe_seqnos = 8930.
        self.assertEqual(ist["cached_seqnos"], 9000)
        self.assertEqual(ist["safety_gap"], 70)
        self.assertEqual(ist["safe_ist_seqno"], 1070)
        self.assertEqual(ist["safe_seqnos"], 8930)
        self.assertEqual(ist["applied_per_s"], 20)
        self.assertEqual(ist["donor_coverage_estimate_s"], 446.5)
        self.assertIn("writes at the current rate", ist["summary"].lower())
        self.assertIn("write-set cache", ist["summary"].lower())
        # The headline is one plain sentence; the summary keeps the detail.
        self.assertEqual(
            ist["headline"],
            "A node that leaves now can rejoin from this node's write-set cache without a full copy "
            "if it returns within about 7 min 26 s at the current write rate.")
        self.assertNotIn("GCS", ist["headline"])
        self.assertNotIn("gcache", ist["headline"].lower())

    def test_ist_safety_gap_capped_at_one_mib_seqnos(self):
        first = {"wsrep_last_committed": "200000000", "wsrep_local_cached_downto": "100"}
        second = {"wsrep_last_committed": "200000100", "wsrep_local_cached_downto": "100"}
        report = galera_window.window(first, second, 10.0)
        assert_clean_report(self, report)
        ist = report["ist"]
        self.assertEqual(ist["cached_seqnos"], 200000000)
        self.assertEqual(ist["safety_gap"], 1 << 20)
        self.assertEqual(ist["safe_seqnos"], 200000000 - (1 << 20))
        self.assertAlmostEqual(ist["donor_coverage_estimate_s"], (200000000 - (1 << 20)) / 10.0)

    def test_ist_estimate_zero_writes_in_window(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=1000)
        second = apply_deltas(first, deltas={"Uptime": 5})  # wsrep_last_committed unchanged
        report = galera_window.window(first, second, 5.0)
        assert_clean_report(self, report)
        ist = report["ist"]
        self.assertEqual(ist["cached_seqnos"], 17)
        self.assertEqual(ist["applied_per_s"], 0)
        self.assertIsNone(ist["donor_coverage_estimate_s"])
        self.assertIsNone(ist["headline"])
        self.assertIn("no writes were applied in the window", ist["summary"].lower())

    def test_ist_estimate_empty_cache_minus_one(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=1000)
        second = apply_deltas(
            first,
            deltas={"Uptime": 5, "wsrep_last_committed": 25},
            overrides={"wsrep_local_cached_downto": "-1"},
        )
        report = galera_window.window(first, second, 5.0)
        assert_clean_report(self, report)
        ist = report["ist"]
        self.assertEqual(ist["local_cached_downto"], -1)
        self.assertIsNone(ist["cached_seqnos"])
        self.assertIsNone(ist["safe_seqnos"])
        self.assertIsNone(ist["donor_coverage_estimate_s"])
        self.assertIn("empty", ist["summary"].lower())

    def test_ist_estimate_missing_values(self):
        report = galera_window.window({}, {}, 5.0)
        assert_clean_report(self, report)
        self.assertIsNone(report["ist"]["cached_seqnos"])
        self.assertIsNone(report["ist"]["donor_coverage_estimate_s"])


class EvsParsingTests(unittest.TestCase):
    def test_hostile_window_text_is_bounded_and_controls_are_escaped(self):
        import unicodedata
        uuid = '11111111-2222-3333-4444-555555555555'
        controls = '\x1b\x07\x9b\u061c\u200e\u202e\u2069\u200b\ud800'
        address = 'tcp://a' + controls + 'A' * 50000 + ':4567'
        malformed = 'not-a-peer' + controls + 'B' * 50000
        report = galera_window.window({}, {
            'wsrep_evs_repl_latency': controls + 'C' * 50000,
            'wsrep_evs_delayed': uuid + ':' + address + ':3,' + ','.join([malformed] * 6),
        }, 5)
        self.assertLessEqual(len(report['latency']['raw']), 128)
        self.assertIn('\\u001b', report['latency']['raw'])
        self.assertIn('\\u202e', report['latency']['raw'])
        self.assertEqual(len(report['delayed']), 1)
        self.assertLessEqual(len(report['delayed'][0]['addr']), 128)
        self.assertIn('\\u001b', report['delayed'][0]['addr'])
        bad_note = next(note for note in report['notes'] if note.startswith('wsrep_evs_delayed contained'))
        self.assertLess(len(bad_note), 750)
        self.assertIn('\\u001b', bad_note)
        for value in [report['latency']['raw'], report['delayed'][0]['addr']] + report['notes']:
            self.assertFalse(any(unicodedata.category(c) in ('Cc', 'Cf', 'Cs') for c in value), repr(value))
        self.assertLess(len(json.dumps(report)), 15000)

    def test_cleaned_or_truncated_display_values_never_change_parse_evidence(self):
        for value in ('0/0/0/0/\u202e1', '0/0/0/0/' + '1' * 50000):
            parsed, error = galera_window.parse_evs_latency(value)
            self.assertIsNone(parsed['count'])
            self.assertIsNotNone(error)
            self.assertLessEqual(len(parsed['raw']), 128)
        uuid = '11111111-2222-3333-4444-555555555555'
        entries, malformed = galera_window.parse_evs_delayed(uuid + '\u202e:tcp://host:4567:2')
        self.assertEqual(entries, [])
        self.assertIn('\\u202e', malformed[0])
        self.assertEqual(galera_window._text('a' * 127 + '\x1b'), 'a' * 127,
                         'The cap never splits a visible escape')
        self.assertEqual(galera_window._text('\n\t\U000e0001'), '\\u000a\\u0009\\U000e0001')

    def test_latency_zero_and_scientific_and_empty_and_malformed(self):
        zero, err = galera_window.parse_evs_latency("0/0/0/0/0")
        self.assertIsNone(err)
        self.assertEqual((zero["min_s"], zero["avg_s"], zero["max_s"], zero["stddev_s"], zero["count"]),
                         (0.0, 0.0, 0.0, 0.0, 0))
        self.assertIn("evs.stats_report_period", zero["note"])

        sci, err = galera_window.parse_evs_latency("9.1e-05/0.000239933/0.000560208/0.000166829/5")
        self.assertIsNone(err)
        self.assertAlmostEqual(sci["min_s"], 9.1e-05)
        self.assertEqual(sci["count"], 5)

        for empty in ("", "   ", None):
            parsed, err = galera_window.parse_evs_latency(empty)
            self.assertIsNone(err)
            self.assertIsNone(parsed["avg_s"])
            self.assertIsNone(parsed["count"])

        bad, err = galera_window.parse_evs_latency("1/2/3")
        self.assertIsNotNone(err)
        self.assertIsNone(bad["avg_s"])

    def test_delayed_empty_ipv4_ipv6_missing_addr_and_malformed(self):
        for empty in ("", "   ", None):
            entries, bad = galera_window.parse_evs_delayed(empty)
            self.assertEqual(entries, [])
            self.assertEqual(bad, [])

        raw = (
            "58f352a6-cc92-11f1-8b10-7672dd4ac63d:tcp://192.168.80.3:4567:2,"
            "6708ccb1-cc95-11f1-80bd-0abbf47594a8:ssl://[2001:db8::4]:4567:5,"
            "11111111-2222-3333-4444-555555555555::1"
        )
        entries, bad = galera_window.parse_evs_delayed(raw)
        self.assertEqual(bad, [])
        self.assertEqual(entries, [
            {"uuid": "58f352a6-cc92-11f1-8b10-7672dd4ac63d", "addr": "tcp://192.168.80.3:4567", "count": 2},
            {"uuid": "6708ccb1-cc95-11f1-80bd-0abbf47594a8", "addr": "ssl://[2001:db8::4]:4567", "count": 5},
            {"uuid": "11111111-2222-3333-4444-555555555555", "addr": None, "count": 1},
        ])

        bad_entries, bad_items = galera_window.parse_evs_delayed("not-a-valid-entry")
        self.assertEqual(bad_entries, [])
        self.assertEqual(bad_items, ["not-a-valid-entry"])


class FindingsThresholdEdgeTests(unittest.TestCase):
    def test_flow_control_now_edges_and_sender_variants(self):
        base = load_fixture_status("galera-healthy-galera-1", uptime=1000)
        # Just below FLOW_CONTROL_WATCH (0.1): 9.99% over 10 s.
        below = apply_deltas(base, deltas={"Uptime": 10, "wsrep_flow_control_paused_ns": 999000000})
        self.assertIsNone(find_finding(galera_window.window(base, below, 10.0), "flow_control_now"))

        # Exactly FLOW_CONTROL_WATCH (0.1) with sent delta 0: watch, origin unknown.
        at_watch = apply_deltas(base, deltas={"Uptime": 10, "wsrep_flow_control_paused_ns": 1000000000})
        report = galera_window.window(base, at_watch, 10.0)
        assert_clean_report(self, report)
        f = find_finding(report, "flow_control_now")
        self.assertEqual(f["status"], "watch")
        self.assertIn(cluster.flow_percent(0.1), f["text"])
        self.assertIn("sent counter did not increase", f["text"].lower())

        # Sent delta 0 but wsrep_flow_control_requested is true (active pause started before window).
        at_watch_req = apply_deltas(
            base,
            deltas={"Uptime": 10, "wsrep_flow_control_paused_ns": 1000000000},
            overrides={"wsrep_flow_control_requested": "true"},
        )
        f_req = find_finding(galera_window.window(base, at_watch_req, 10.0), "flow_control_now")
        self.assertEqual(f_req["status"], "watch")
        self.assertIn("wsrep_flow_control_requested", f_req["text"])

        # Just below FLOW_CONTROL_PROBLEM (0.5): 49.99%.
        below_prob = apply_deltas(base, deltas={"Uptime": 10, "wsrep_flow_control_paused_ns": 4999000000})
        self.assertEqual(find_finding(galera_window.window(base, below_prob, 10.0), "flow_control_now")["status"],
                         "watch")

        # Exactly FLOW_CONTROL_PROBLEM (0.5) with sent delta 1 -> problem, this node sent.
        at_prob = apply_deltas(
            base,
            deltas={"Uptime": 10, "wsrep_flow_control_paused_ns": 5000000000, "wsrep_flow_control_sent": 1},
        )
        report = galera_window.window(base, at_prob, 10.0)
        assert_clean_report(self, report)
        f = find_finding(report, "flow_control_now")
        self.assertEqual(f["status"], "problem")
        self.assertIn(cluster.flow_percent(0.5), f["text"])
        self.assertIn("sent 1 flow-control pause event", f["text"])

    def test_cert_failures_and_bf_aborts_threshold_edges(self):
        base = load_fixture_status("galera-healthy-galera-1", uptime=1000)
        cases = (
            ("wsrep_local_cert_failures", "cert_failures_now", "conflicts with a concurrent write"),
            ("wsrep_local_bf_aborts", "bf_aborts_now", "high-priority replicated transaction"),
        )
        for status_name, finding_id, explanation_fragment in cases:
            with self.subTest(finding=finding_id):
                # 0 in window -> no finding.
                s0 = apply_deltas(base, deltas={"Uptime": 5})
                self.assertIsNone(find_finding(galera_window.window(base, s0, 5.0), finding_id))

                # 1 in 1 s: rate == 1.0/s, but delta < health.MIN_EVENTS (5) -> watch, not problem.
                s1 = apply_deltas(base, deltas={"Uptime": 1, status_name: 1})
                r1 = galera_window.window(base, s1, 1.0)
                assert_clean_report(self, r1)
                f1 = find_finding(r1, finding_id)
                self.assertEqual(f1["status"], "watch")
                self.assertIn(explanation_fragment, f1["text"].lower())

                # 4 in 4 s: rate == 1.0/s, delta == 4 < MIN_EVENTS -> watch.
                s4 = apply_deltas(base, deltas={"Uptime": 4, status_name: health.MIN_EVENTS - 1})
                f4 = find_finding(galera_window.window(base, s4, 4.0), finding_id)
                self.assertEqual(f4["status"], "watch")

                # 5 in 6 s: delta == MIN_EVENTS, rate < 1.0/s -> watch.
                s5_slow = apply_deltas(base, deltas={"Uptime": 6, status_name: health.MIN_EVENTS})
                f5_slow = find_finding(galera_window.window(base, s5_slow, 6.0), finding_id)
                self.assertEqual(f5_slow["status"], "watch")

                # 5 in 5 s: delta == MIN_EVENTS and rate == 1.0/s -> problem!
                s5_fast = apply_deltas(base, deltas={"Uptime": 5, status_name: health.MIN_EVENTS})
                r5_fast = galera_window.window(base, s5_fast, 5.0)
                assert_clean_report(self, r5_fast)
                f5_fast = find_finding(r5_fast, finding_id)
                self.assertEqual(f5_fast["status"], "problem")
                self.assertIn(explanation_fragment, f5_fast["text"].lower())

    def test_recv_queue_growing_edges_and_context_for_mariadb_and_pxc(self):
        maria = load_fixture_status("galera-healthy-galera-1", uptime=1000)
        # 0 -> 5 does NOT fire (must be above 0 in both samples).
        r_from_zero = galera_window.window(
            apply_deltas(maria, overrides={"wsrep_local_recv_queue": "0"}),
            apply_deltas(maria, deltas={"Uptime": 5}, overrides={"wsrep_local_recv_queue": "5"}),
            5.0,
        )
        self.assertIsNone(find_finding(r_from_zero, "recv_queue_growing"))

        # 3 -> 3 does NOT fire (did not grow).
        r_flat = galera_window.window(
            apply_deltas(maria, overrides={"wsrep_local_recv_queue": "3"}),
            apply_deltas(maria, deltas={"Uptime": 5}, overrides={"wsrep_local_recv_queue": "3"}),
            5.0,
        )
        self.assertIsNone(find_finding(r_flat, "recv_queue_growing"))

        # 3 -> 2 does NOT fire (shrinking).
        r_shrink = galera_window.window(
            apply_deltas(maria, overrides={"wsrep_local_recv_queue": "3"}),
            apply_deltas(maria, deltas={"Uptime": 5}, overrides={"wsrep_local_recv_queue": "2"}),
            5.0,
        )
        self.assertIsNone(find_finding(r_shrink, "recv_queue_growing"))

        # 1 -> 4 fires watch with MariaDB wsrep_applier_thread_count and wsrep_cert_deps_distance.
        r_grow = galera_window.window(
            apply_deltas(maria, overrides={"wsrep_local_recv_queue": "1"}),
            apply_deltas(maria, deltas={"Uptime": 5}, overrides={"wsrep_local_recv_queue": "4"}),
            5.0,
        )
        assert_clean_report(self, r_grow)
        f_maria = find_finding(r_grow, "recv_queue_growing")
        self.assertEqual(f_maria["status"], "watch")
        self.assertIn("wsrep_applier_thread_count is 1", f_maria["text"])
        self.assertIn("wsrep_cert_deps_distance is 1.4", f_maria["text"])

        # PXC fixture lacks wsrep_applier_thread_count; mentions absence + wsrep_thread_count + cert_deps_distance.
        pxc = load_fixture_status("pxc-healthy-pxc-1", uptime=1000)
        r_pxc = galera_window.window(
            apply_deltas(pxc, overrides={"wsrep_local_recv_queue": "2"}),
            apply_deltas(pxc, deltas={"Uptime": 5}, overrides={"wsrep_local_recv_queue": "6"}),
            5.0,
        )
        assert_clean_report(self, r_pxc)
        f_pxc = find_finding(r_pxc, "recv_queue_growing")
        self.assertEqual(f_pxc["status"], "watch")
        self.assertIn("wsrep_applier_thread_count is not reported", f_pxc["text"])
        self.assertIn("wsrep_thread_count is 3", f_pxc["text"])
        self.assertIn("wsrep_cert_deps_distance is 1", f_pxc["text"])

    def test_evs_delayed_finding(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=1000)
        second = apply_deltas(
            first,
            deltas={"Uptime": 5},
            overrides={"wsrep_evs_delayed": "58f352a6-cc92-11f1-8b10-7672dd4ac63d:tcp://192.168.80.3:4567:2"},
        )
        report = galera_window.window(first, second, 5.0)
        assert_clean_report(self, report)
        finding = find_finding(report, "evs_delayed")
        self.assertIsNotNone(finding)
        self.assertEqual(finding["status"], "watch")
        self.assertIn("58f352a6-cc92-11f1-8b10-7672dd4ac63d", finding["text"])
        self.assertIn("tcp://192.168.80.3:4567", finding["text"])

    def test_provider_overflow_sentinels_and_malformed_evs_produce_notes(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=1000)
        second = apply_deltas(
            first,
            deltas={"Uptime": 5},
            overrides={
                "wsrep_flow_control_paused": "-1.0",
                "wsrep_local_recv_queue_avg": "-1.0",
                "wsrep_evs_repl_latency": "bad-latency",
                "wsrep_evs_delayed": "unparseable-entry",
            },
        )
        report = galera_window.window(first, second, 5.0)
        assert_clean_report(self, report)
        self.assertIsNone(report["since_reset"]["flow_control_paused"])
        self.assertIsNone(report["since_reset"]["local_recv_queue_avg"])
        self.assertIsNone(report["latency"]["avg_s"])
        self.assertEqual(report["delayed"], [])
        self.assertIsNone(find_finding(report, "evs_delayed"))
        joined = " ".join(report["notes"])
        self.assertIn("wsrep_flow_control_paused", joined)
        self.assertIn("wsrep_local_recv_queue_avg", joined)
        self.assertIn("wsrep_evs_repl_latency", joined)
        self.assertIn("wsrep_evs_delayed", joined)


class SampleWindowTests(unittest.TestCase):
    def test_first_unbound_sample_refuses_before_wait_or_second_read(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=100)
        clock = FakeTime(query_s=0)
        conn = FakeConn([first], clock=clock, identities=[{}])
        result = galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)
        self.assertIs(result._available, False)
        self.assertEqual(result._unavailable_message, galera_window.IDENTITY_UNAVAILABLE)
        self.assertEqual(len(conn.calls), 1)
        self.assertEqual(clock.slept, [])
        self.assertNotIn("_available", json.dumps(result))

    def test_no_provider_with_stale_status_uuid_refuses_before_second_read(self):
        # An identity UUID alone does not establish a loaded wsrep provider.
        first = load_fixture_status("galera-healthy-galera-1", uptime=100)
        for provider in (None, "", "none"):
            with self.subTest(provider=provider):
                clock = FakeTime(query_s=0)
                identity = {"server_id": "1", "hostname": "galera-1", "port": "3306",
                            "version": "11.8.9-MariaDB", "wsrep_provider": provider,
                            "wsrep_gcomm_uuid": first["wsrep_gcomm_uuid"]}
                if provider is None:
                    identity.pop("wsrep_provider")
                conn = FakeConn([first], clock=clock, identities=[identity])
                result = galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)
                self.assertIs(result._available, False)
                self.assertEqual(result._unavailable_message, galera_window.NO_PROVIDER)
                self.assertEqual(len(conn.calls), 1)
                self.assertEqual(clock.slept, [])

    def test_sample_window_reads_two_tagged_read_only_statements_and_sleeps(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=1000)
        second = apply_deltas(
            first,
            deltas={"Uptime": 5, "wsrep_replicated": 15, "wsrep_last_committed": 30},
        )
        clock = FakeTime(query_s=0.05)
        conn = FakeConn([first, second], clock=clock)
        report = galera_window.sample_window(conn, interval_s=5, sleep=clock.sleep, clock=clock.monotonic)
        assert_clean_report(self, report)
        self.assertIs(report._available, True)
        self.assertIsNone(report._unavailable_message)
        self.assertEqual(len(conn.calls), 2)
        self.assertEqual(clock.slept, [5])
        # Elapsed = 5.0 (sleep) + 0.05 (second query) = 5.05 s.
        self.assertEqual(report["interval_s"], 5.05)
        self.assertEqual(report["rates"]["replicated"]["delta"], 15)
        for sql, flags, _timeout in conn.calls:
            head, packet = sql.split("\n", 1)
            self.assertTrue(head.startswith("DELIMITER "), sql)
            delimiter = head[len("DELIMITER "):]
            self.assertTrue(packet.endswith(delimiter + "\n"), sql)
            self.assertEqual(packet.count(delimiter), 1)
            self.assertIn("--comments", flags)
            self.assertIn("--skip-reconnect", flags)
            self.assertIn("SHOW GLOBAL STATUS", sql)
            self.assertIn("LIKE 'wsrep!_%' ESCAPE '!'", sql)
            self.assertIn("Uptime", sql)
            # Every prefix and body statement stays read-only in one packet.
            units = dbops.split_statements(packet[:-len(delimiter) - 1])
            self.assertEqual(len(units), 4)
            for unit in units:
                self.assertTrue(unit["text"].lstrip().startswith(TAG))
                self.assertEqual(dbops.classify(unit["text"])["kind"], "read")

    def test_sample_window_uses_time_module_defaults(self):
        first = load_fixture_status("pxc-healthy-pxc-1", uptime=200)
        second = apply_deltas(first, deltas={"Uptime": 3, "wsrep_last_committed": 9})
        conn = FakeConn([first, second])
        slept = []
        with mock.patch.object(galera_window.time, "sleep", side_effect=slept.append), \
                mock.patch.object(galera_window.time, "monotonic", side_effect=[100.0, 103.0]):
            report = galera_window.sample_window(conn, interval_s=3)
        assert_clean_report(self, report)
        self.assertEqual(slept, [3])
        self.assertEqual(report["interval_s"], 3)
        self.assertEqual(report["rates"]["last_committed"], {"delta": 9, "rate": 3})

    def test_sample_window_validates_interval_bounds(self):
        conn = FakeConn([])
        for bad in (0, -5, 61, True, False, 5.5, "5", None):
            with self.subTest(interval_s=bad):
                with self.assertRaises(ValueError):
                    galera_window.sample_window(conn, interval_s=bad)
        self.assertEqual(conn.calls, [])

        # Boundary values 1 and 60 are accepted.
        for edge in (1, 60):
            with self.subTest(interval_s=edge):
                first = load_fixture_status("galera-healthy-galera-1", uptime=100)
                second = apply_deltas(first, deltas={"Uptime": edge})
                clock = FakeTime(query_s=0.0)
                c = FakeConn([first, second], clock=clock)
                report = galera_window.sample_window(c, interval_s=edge, sleep=clock.sleep, clock=clock.monotonic)
                assert_clean_report(self, report)
                self.assertEqual(clock.slept, [edge])
                self.assertEqual(report["interval_s"], edge)

    def test_sample_window_respects_read_cancel_before_and_during_window(self):
        # Cancelled after entering scope, before the first query runs.
        conn = FakeConn([])
        event = threading.Event()
        with read_cancel.scope(event):
            event.set()
            with self.assertRaises(read_cancel.CancelledRead):
                galera_window.sample_window(conn, interval_s=5)
        self.assertEqual(conn.calls, [])

        # Cancelled during sample 1: wait stops immediately without running sample 2.
        first = load_fixture_status("galera-healthy-galera-1", uptime=100)
        event2 = threading.Event()

        class CancelAfterFirstConn(FakeConn):
            def run(self, sql, extra_flags=None, timeout=None, **kwargs):
                out = super(CancelAfterFirstConn, self).run(sql, extra_flags=extra_flags, timeout=timeout, **kwargs)
                event2.set()
                return out

        conn2 = CancelAfterFirstConn([first, first])
        with read_cancel.scope(event2):
            with self.assertRaises(read_cancel.CancelledRead):
                galera_window.sample_window(conn2, interval_s=30)
        self.assertEqual(len(conn2.calls), 1)


class ReviewRegressionTests(unittest.TestCase):
    """Each review fix has a failing-before case, using real identity binding."""

    UUID = "11111111-2222-3333-4444-555555555555"
    OTHER_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    def samples(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=1000)
        first["Uptime_since_flush_status"] = "500"
        first["wsrep_gcomm_uuid"] = self.UUID
        first["wsrep_local_state_uuid"] = self.UUID
        second = apply_deltas(first, deltas={
            "Uptime": 5, "Uptime_since_flush_status": 5,
            "wsrep_replicated": 10, "wsrep_last_committed": 10,
            "wsrep_local_cert_failures": 5, "wsrep_flow_control_sent": 1,
            "wsrep_flow_control_paused_ns": 2000000000,
        })
        return first, second

    def assert_no_deltas(self, report):
        assert_clean_report(self, report)
        for key, value in report["rates"].items():
            if isinstance(value, dict):
                self.assertEqual(value, {"delta": None, "rate": None}, key)
            else:
                self.assertIsNone(value, key)
        self.assertIsNone(find_finding(report, "recv_queue_growing"))

    def test_status_names_and_flush_age_are_normalized(self):
        self.assertEqual(galera_window.parse_status([
            ("WSREP_REPLICATED", "10"), ("Wsrep_Last_Committed", "20"),
            ("UPTIME", "50"), ("uptime_SINCE_flush_STATUS", "30"),
        ]), {"wsrep_replicated": "10", "wsrep_last_committed": "20",
             "Uptime": "50", "Uptime_since_flush_status": "30"})

    def test_counters_require_decimal_int64_values(self):
        for value in ("1.0", "1e3", 1.0, True, "nan", "inf",
                      str(1 << 63), str(-(1 << 63) - 1), "9" * 310):
            with self.subTest(value=str(value)[:24]):
                self.assertIsNone(galera_window._int(value))
        for value in (0, str((1 << 63) - 1), str(-(1 << 63))):
            self.assertEqual(galera_window._int(value), int(value))

    def test_increasing_uptime_can_still_cross_a_restart(self):
        first, second = self.samples()
        first["Uptime"], second["Uptime"] = "1", "4"
        report = galera_window.window(first, second, 5)
        self.assert_no_deltas(report)
        self.assertTrue(any("Uptime" in note for note in report["notes"]))

    def test_uptime_one_second_resolution_slack_is_allowed(self):
        first, second = self.samples()
        second["Uptime"] = "1004"
        report = galera_window.window(first, second, 5.05)
        self.assertEqual(report["rates"]["replicated"]["delta"], 10)

    def test_changed_write_set_history_invalidates_all_deltas(self):
        first, second = self.samples()
        second["wsrep_local_state_uuid"] = self.OTHER_UUID
        report = galera_window.window(first, second, 5)
        self.assert_no_deltas(report)
        self.assertTrue(any("wsrep_local_state_uuid" in note for note in report["notes"]))

    def test_flush_age_catches_resets_even_when_counters_caught_up(self):
        for before, after in ((500, 2), (1, 4)):
            with self.subTest(before=before, after=after):
                first, second = self.samples()
                first["Uptime_since_flush_status"] = str(before)
                second["Uptime_since_flush_status"] = str(after)
                report = galera_window.window(first, second, 5)
                self.assert_no_deltas(report)
                self.assertTrue(any("Uptime_since_flush_status" in note for note in report["notes"]))

    def test_donor_estimate_has_explicit_scope_and_assumptions(self):
        first, second = self.samples()
        ist = galera_window.window(first, second, 5)["ist"]
        self.assertNotIn("window_s", ist)
        self.assertGreater(ist["donor_coverage_estimate_s"], 0)
        self.assertEqual(ist["scope"], "this_node_as_donor")
        for fragment in ("estimate", "another node", "this node", "current rate", "write-set sizes"):
            self.assertIn(fragment, ist["summary"].lower())

    def test_pause_requested_before_window_is_not_attributed_to_another_node(self):
        first, second = self.samples()
        first["wsrep_flow_control_requested"] = "true"
        first["wsrep_flow_control_active"] = "true"
        second["wsrep_flow_control_requested"] = "false"
        second["wsrep_flow_control_active"] = "false"
        second["wsrep_flow_control_sent"] = first["wsrep_flow_control_sent"]
        finding = find_finding(galera_window.window(first, second, 5), "flow_control_now")
        self.assertNotIn("another node was pausing", finding["text"])
        self.assertNotIn("sent no new", finding["text"])
        self.assertIn("first sample", finding["text"])
        self.assertIn("unknown", finding["text"].lower())

    def test_unobserved_flow_control_origin_remains_unknown(self):
        first, second = self.samples()
        second["wsrep_flow_control_sent"] = first["wsrep_flow_control_sent"]
        for active in ("true", "false", None):
            with self.subTest(active=active):
                for sample in (first, second):
                    sample["wsrep_flow_control_requested"] = "false"
                    sample["wsrep_flow_control_active"] = active
                finding = find_finding(galera_window.window(first, second, 5), "flow_control_now")
                self.assertIn("unknown", finding["text"].lower())
                self.assertNotIn("another node was pausing", finding["text"])
                self.assertNotIn("did not send", finding["text"])

    def test_hostile_numbers_return_unknown_with_notes(self):
        for value in ("9" * 310, str(1 << 63), "1e3", "1.0"):
            with self.subTest(value=value[:24]):
                first, second = self.samples()
                second["wsrep_replicated"] = value
                report = galera_window.window(first, second, 5)
                assert_clean_report(self, report)
                self.assertEqual(report["rates"]["replicated"], {"delta": None, "rate": None})
                self.assertTrue(any("wsrep_replicated" in note for note in report["notes"]))

    def test_tiny_elapsed_and_oversized_elapsed_never_raise(self):
        first = {"wsrep_replicated": "0", "wsrep_last_committed": "0",
                 "wsrep_flow_control_paused_ns": "0"}
        second = {"wsrep_replicated": "1", "wsrep_last_committed": "1",
                  "wsrep_local_cached_downto": "0", "wsrep_flow_control_paused_ns": "1"}
        for elapsed in (5e-324, 10 ** 400):
            with self.subTest(elapsed=str(elapsed)[:24]):
                report = galera_window.window(first, second, elapsed)
                assert_clean_report(self, report)
                self.assertIsNone(report["rates"]["replicated"]["rate"])
                self.assertIsNone(report["rates"]["flow_control_paused"])
                self.assertTrue(report["notes"])

    def test_ist_duration_overflow_is_unknown(self):
        report = galera_window.window(
            {"wsrep_last_committed": "100"},
            {"wsrep_last_committed": "101", "wsrep_local_cached_downto": "0"}, 1e308)
        assert_clean_report(self, report)
        self.assertIsNone(report["ist"]["donor_coverage_estimate_s"])
        self.assertTrue(any("estimate" in note.lower() for note in report["notes"]))

    def test_oversized_latency_and_gauges_are_unknown(self):
        for value in ("9" * 310, "1e309", "1e300"):
            with self.subTest(value=value[:24]):
                report = galera_window.window({}, {
                    "wsrep_evs_repl_latency": "/".join([value] * 4 + ["1"]),
                    "wsrep_cert_deps_distance": value,
                }, 5)
                assert_clean_report(self, report)
                self.assertIsNone(report["latency"]["avg_s"])
                self.assertIsNone(report["since_reset"]["cert_deps_distance"])
                self.assertTrue(any("wsrep_evs_repl_latency" in note for note in report["notes"]))

    def test_malformed_and_truncated_delayed_entries_are_not_peers(self):
        valid = self.UUID + ":tcp://host:4567:2"
        for bad in ("not-a-valid-entry", self.UUID + ":tcp://host:4567",
                    self.UUID + ":ssl://[2001:db8::1]:4567",
                    "invalid:tcp://host:4567:2", self.UUID + ":tcp://host:4567:1e3"):
            with self.subTest(bad=bad):
                entries, malformed = galera_window.parse_evs_delayed(bad)
                self.assertEqual(entries, [])
                self.assertEqual(malformed, [bad])
                report = galera_window.window({}, {"wsrep_evs_delayed": bad}, 5)
                self.assertEqual(report["delayed"], [])
                self.assertIsNone(find_finding(report, "evs_delayed"))
                entries, malformed = galera_window.parse_evs_delayed(valid + "," + bad)
                self.assertEqual(len(entries), 1)
                self.assertEqual(malformed, [bad])

    def test_delayed_peer_wording_explains_retention_and_disabled_default(self):
        report = galera_window.window({}, {"wsrep_evs_delayed": self.UUID + "::2"}, 5)
        finding = find_finding(report, "evs_delayed")
        self.assertIn("retained", finding["text"].lower())
        self.assertIn("recovered", finding["text"].lower())
        self.assertIn("decay", finding["text"].lower())
        notes = " ".join(galera_window.window({}, {}, 5)["notes"]).lower()
        self.assertIn("disabled by default", notes)
        self.assertIn("not read", notes)

    def test_status_query_is_mode_independent(self):
        # PXC Item_func_like::eval_escape_clause defaults to no escape under
        # NO_BACKSLASH_ESCAPES. An explicit escape overrides both defaults.
        pattern = re.search(r"LIKE '([^']*)'(?: ESCAPE '([^']*)')?", galera_window.STATUS_SQL)
        self.assertIsNotNone(pattern)
        for mode in ("", "NO_BACKSLASH_ESCAPES"):
            with self.subTest(sql_mode=mode):
                literal, explicit = pattern.groups()
                escape = explicit if explicit is not None else (None if mode else "\\")
                regex = []
                index = 0
                while index < len(literal):
                    char = literal[index]
                    if char == escape and index + 1 < len(literal):
                        index += 1
                        regex.append(re.escape(literal[index]))
                    else:
                        regex.append(".*" if char == "%" else "." if char == "_" else re.escape(char))
                    index += 1
                self.assertIsNotNone(re.fullmatch("".join(regex), "wsrep_replicated"))
                self.assertIsNone(re.fullmatch("".join(regex), "wsrepXreplicated"))
        self.assertIn("Uptime_since_flush_status", galera_window.STATUS_SQL)

    def test_sampling_rejects_changed_or_missing_bound_identity(self):
        first, second = self.samples()
        identity = {"server_id": "1", "hostname": "node-1", "port": "3306",
                    "version": "11.8.9-MariaDB", "wsrep_provider": "/usr/lib/galera/libgalera_smm.so",
                    "wsrep_gcomm_uuid": self.UUID}
        for changes in ({"hostname": "node-2"}, {"wsrep_gcomm_uuid": self.OTHER_UUID},
                        {"wsrep_gcomm_uuid": None}, {"server_id": None}):
            with self.subTest(changes=changes):
                other = dict(identity, **changes)
                clock = FakeTime(query_s=0)
                conn = FakeConn([first, second], clock=clock, identities=[identity, other])
                report = galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)
                self.assertIs(report._available, False)
                self.assert_no_deltas(report)
                self.assertTrue(any("identity" in note.lower() for note in report["notes"]))

    def test_sample_uuid_must_agree_with_its_packet_identity(self):
        first, second = self.samples()
        identity = {"server_id": "1", "hostname": "node-1", "port": "3306",
                    "version": "11.8.9-MariaDB", "wsrep_provider": "/usr/lib/galera/libgalera_smm.so",
                    "wsrep_gcomm_uuid": self.UUID}
        for uuid in (None, "00000000-0000-0000-0000-000000000000", self.OTHER_UUID, "invalid"):
            with self.subTest(uuid=uuid):
                second["wsrep_gcomm_uuid"] = uuid
                clock = FakeTime(query_s=0)
                conn = FakeConn([first, second], clock=clock, identities=[identity, identity])
                report = galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)
                self.assertIs(report._available, False)
                self.assert_no_deltas(report)
                self.assertTrue(any("identity" in note.lower() for note in report["notes"]))


class SamplingErrorClassificationTests(unittest.TestCase):
    """Transport, auth, timeout and privilege failures stay distinct from identity mismatch."""

    UUID = "11111111-2222-3333-4444-555555555555"
    OTHER_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    def _valid_sample(self):
        sample = load_fixture_status("galera-healthy-galera-1", uptime=1000)
        sample["Uptime_since_flush_status"] = "500"
        sample["wsrep_gcomm_uuid"] = self.UUID
        sample["wsrep_local_state_uuid"] = self.UUID
        return sample

    def _identity(self, **overrides):
        ident = {
            "server_id": "1", "hostname": "node-1", "port": "3306",
            "version": "11.8.9-MariaDB", "wsrep_provider": "/usr/lib/galera/libgalera_smm.so",
            "wsrep_gcomm_uuid": self.UUID,
        }
        ident.update(overrides)
        return ident

    def _make_failing_conn(self, error_factory, fail_on=1):
        first = self._valid_sample()
        ident = self._identity()

        class FailingConn(FakeConn):
            def __init__(self):
                super(FailingConn, self).__init__([first, first], identities=[ident, ident])
                self._attempt = 0

            def run(self, sql, extra_flags=None, timeout=None, **kwargs):
                self._attempt += 1
                if self._attempt == fail_on:
                    raise error_factory(sql)
                return super(FailingConn, self).run(sql, extra_flags=extra_flags, timeout=timeout, **kwargs)

        return FailingConn()

    def _assert_clean_error(self, exc, expected_words, forbidden_fragments=()):
        self.assertIsNone(getattr(exc, "identity_outcome", None))
        message = str(exc)
        self.assertTrue(message)
        self.assertNotIn("\u2014", message)
        self.assertNotIn("gcache", message.lower())
        for leak in ("mysql client exited", "ERROR ", "DELIMITER", "secret_user",
                     "db-secret.internal", "/var/run/secret.sock") + tuple(forbidden_fragments):
            self.assertNotIn(leak, message, "Client stderr leaked into message: %r" % message)
        lower = message.lower()
        self.assertTrue(any(word in lower for word in expected_words),
                        "Expected one of %r in %r" % (expected_words, message))

    def test_connection_errors_report_connection_cause_without_stderr(self):
        cases = (
            ("connect_refused",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 2003 (HY000): Can't connect to MySQL server on 'db-secret.internal:3306' (111)"),
             ("connect",)),
            ("socket_error",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 2002 (HY000): Can't connect to local server through socket '/var/run/secret.sock' (2)"),
             ("connect",)),
            ("unknown_host",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 2005 (HY000): Unknown MySQL server host 'db-secret.internal' (-2)"),
             ("host",)),
            ("lost_connection",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 2013 (HY000): Lost connection to server during query"),
             ("lost", "connection")),
            ("server_gone",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 2006 (HY000): Server has gone away"),
             ("lost", "connection")),
            ("tls_error",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 2026 (HY000): TLS/SSL error: self-signed certificate"),
             ("tls",)),
            ("too_many_connections",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 1040 (08004): Too many connections"),
             ("too many connections",)),
            ("os_error",
             lambda _sql: OSError("broken pipe to /var/run/secret.sock"),
             ("connect",)),
        )
        for label, factory, words in cases:
            for fail_on in (1, 2):
                with self.subTest(case=label, fail_on=fail_on):
                    clock = FakeTime(query_s=0)
                    conn = self._make_failing_conn(factory, fail_on=fail_on)
                    with self.assertRaises(connector.ConnectorError) as ctx:
                        galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)
                    self._assert_clean_error(ctx.exception, words, ("self-signed", "broken pipe"))

        # ClientMissingError preserves its typed subclass without stderr.
        clock = FakeTime(query_s=0)
        conn = self._make_failing_conn(
            lambda _sql: connector.ClientMissingError("missing /opt/secret/mysql"), fail_on=1)
        with self.assertRaises(connector.ClientMissingError) as ctx:
            galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)
        self._assert_clean_error(ctx.exception, ("client",), ("/opt/secret/mysql",))

    def test_authentication_errors_report_auth_cause_without_stderr(self):
        cases = (
            ("access_denied",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 1045 (28000): Access denied for user 'secret_user'@'10.0.0.5' (using password: YES)"),
             ("authentication",)),
            ("host_not_privileged",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 1130 (HY000): Host '10.0.0.5' is not allowed to connect"),
             ("authentication",)),
            ("expired_password",
             lambda _sql: connector.ConnectorError(connector.EXPIRED_PASSWORD_MESSAGE),
             ("authentication", "password")),
            ("account_locked",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 3118 (HY000): Access denied for user 'secret_user'. Account is locked."),
             ("authentication",)),
        )
        for label, factory, words in cases:
            for fail_on in (1, 2):
                with self.subTest(case=label, fail_on=fail_on):
                    clock = FakeTime(query_s=0)
                    conn = self._make_failing_conn(factory, fail_on=fail_on)
                    with self.assertRaises(connector.ConnectorError) as ctx:
                        galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)
                    self._assert_clean_error(ctx.exception, words, ("10.0.0.5",))

        # ClientAuthPluginError preserves its typed subclass and reports authentication plugin cause.
        clock = FakeTime(query_s=0)
        conn = self._make_failing_conn(
            lambda _sql: connector.ClientAuthPluginError(
                "mysql 8.0 cannot sign in: ERROR 2059 caching_sha2_password"), fail_on=1)
        with self.assertRaises(connector.ClientAuthPluginError) as ctx:
            galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)
        self._assert_clean_error(ctx.exception, ("authentication", "plugin"), ("caching_sha2_password",))

    def test_timeout_errors_report_timeout_cause_without_stderr(self):
        def partial_timeout_after_marker(sql):
            marker = re.search(r"SELECT '(myflames_evidence_[0-9a-f]{32})';\n", sql).group(1)
            prefix = batch(list(self._identity().items()) + [(marker,)])
            return connector.PartialReadError(
                "Query timed out after 5s: DELIMITER $$ /*myflames:cluster*/ SHOW GLOBAL STATUS",
                prefix,
            )

        cases = (
            ("client_timeout",
             lambda _sql: connector.ConnectorError(
                 "Query timed out after 30s: DELIMITER $$ /*myflames:cluster*/ SHOW GLOBAL VARIABLES")),
            ("partial_timeout",
             lambda _sql: connector.PartialReadError(
                 "Query timed out after 5s: DELIMITER $$ /*myflames:cluster*/ SHOW GLOBAL STATUS", "")),
            ("partial_timeout_after_marker", partial_timeout_after_marker),
            ("server_query_timeout",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 3024 (HY000) at line 2: Query execution was interrupted, maximum statement execution time exceeded")),
            ("mariadb_statement_timeout",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 1969 (70100) at line 2: Query execution was interrupted (max_statement_time exceeded)")),
            ("python_timeout",
             lambda _sql: TimeoutError("socket timed out on db-secret.internal")),
        )
        for label, factory in cases:
            for fail_on in (1, 2):
                with self.subTest(case=label, fail_on=fail_on):
                    clock = FakeTime(query_s=0)
                    conn = self._make_failing_conn(factory, fail_on=fail_on)
                    with self.assertRaises(connector.ConnectorError) as ctx:
                        galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)
                    self._assert_clean_error(ctx.exception, ("timed out",), ("SHOW GLOBAL",))

    def test_partial_lost_connection_after_marker_reports_lost_connection(self):
        def lost_after_marker(sql):
            marker = re.search(r"SELECT '(myflames_evidence_[0-9a-f]{32})';\n", sql).group(1)
            prefix = batch(list(self._identity().items()) + [(marker,)])
            return connector.PartialReadError(
                "mysql client exited 1: ERROR 2013 (HY000) at line 2: Lost connection to server during query",
                prefix,
            )

        clock = FakeTime(query_s=0)
        conn = self._make_failing_conn(lost_after_marker, fail_on=2)
        with self.assertRaises(connector.ConnectorError) as ctx:
            galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)
        self._assert_clean_error(ctx.exception, ("lost", "connection"))

    def test_privilege_errors_report_privilege_cause_without_stderr(self):
        def body_partial_priv(sql):
            marker = re.search(r"SELECT '(myflames_evidence_[0-9a-f]{32})';\n", sql).group(1)
            prefix = batch(list(self._identity().items()) + [(marker,)])
            return connector.PartialReadError(
                "mysql client exited 1: ERROR 1227 (42000) at line 2: Access denied; you need the SUPER privilege(s)",
                prefix,
            )

        cases = (
            ("prefix_connector_1227",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 1227 (42000): Access denied; you need the SUPER privilege(s)")),
            ("prefix_partial_1142",
             lambda _sql: connector.PartialReadError(
                 "mysql client exited 1: ERROR 1142 (42000) at line 2: SELECT command denied to user 'secret_user'@'%' for table 'global_status'",
                 "")),
            ("body_partial_1227", body_partial_priv),
            ("db_access_1044",
             lambda _sql: connector.ConnectorError(
                 "mysql client exited 1: ERROR 1044 (42000): Access denied for user 'secret_user'@'%' to database 'app'")),
        )
        for label, factory in cases:
            for fail_on in (1, 2):
                with self.subTest(case=label, fail_on=fail_on):
                    clock = FakeTime(query_s=0)
                    conn = self._make_failing_conn(factory, fail_on=fail_on)
                    with self.assertRaises(connector.ConnectorError) as ctx:
                        galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)
                    self._assert_clean_error(ctx.exception, ("privilege", "permission"), ("SUPER", "global_status"))

    def test_partial_read_with_changed_identity_stays_identity_mismatch(self):
        def changed_identity_partial(sql):
            marker = re.search(r"SELECT '(myflames_evidence_[0-9a-f]{32})';\n", sql).group(1)
            other = self._identity(hostname="node-2", wsrep_gcomm_uuid=self.OTHER_UUID)
            prefix = batch(list(other.items()) + [(marker,)])
            return connector.PartialReadError(
                "mysql client exited 1: ERROR 1227 (42000) at line 2: Access denied; you need the SUPER privilege(s)",
                prefix,
            )

        clock = FakeTime(query_s=0)
        conn = self._make_failing_conn(changed_identity_partial, fail_on=2)
        report = galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)
        assert_clean_report(self, report)
        self.assertEqual(report["rates"]["replicated"], {"delta": None, "rate": None})
        self.assertTrue(any("identity" in note.lower() for note in report["notes"]))

    def test_mariadb_echoed_sql_before_separator_does_not_misclassify(self):
        echo = (
            "mysql client exited 1: --------------\n"
            "SELECT 'timed out'\n"
            "--------------\n"
            "ERROR 1227 (42000) at line 2: Access denied; you need the SUPER privilege(s)"
        )
        clock = FakeTime(query_s=0)
        conn = self._make_failing_conn(lambda _sql: connector.ConnectorError(echo), fail_on=1)
        with self.assertRaises(connector.ConnectorError) as ctx:
            galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)
        self._assert_clean_error(ctx.exception, ("privilege", "permission"), ("timed out",))

    def test_profile_read_error_propagates_unchanged(self):
        clock = FakeTime(query_s=0)
        conn = self._make_failing_conn(
            lambda _sql: connection_groups.ProfileReadError("Outside the current connection group."),
            fail_on=1,
        )
        with self.assertRaises(connection_groups.ProfileReadError):
            galera_window.sample_window(conn, sleep=clock.sleep, clock=clock.monotonic)


class SupersededFindingsTests(unittest.TestCase):
    """A window supersedes cumulative findings only for judgments it computed."""

    def valid_pair(self):
        first = load_fixture_status("galera-healthy-galera-1", uptime=100)
        second = apply_deltas(first, deltas={
            "Uptime": 5, "wsrep_flow_control_paused_ns": 3000000000,
            "wsrep_local_cert_failures": 5, "wsrep_local_bf_aborts": 2})
        return first, second

    def test_valid_window_supersedes_both_cumulative_findings(self):
        first, second = self.valid_pair()
        report = galera_window.window(first, second, 5)
        self.assertEqual(galera_window.superseded_findings(report),
                         ["flow_control", "cert_failures"])

    def test_restarted_window_supersedes_nothing(self):
        first, second = self.valid_pair()
        second["Uptime"] = "10"
        report = galera_window.window(first, second, 5)
        self.assertEqual(galera_window.superseded_findings(report), [])

    def test_unproved_samples_supersede_nothing(self):
        first, _second = self.valid_pair()
        for report in (galera_window.window(first, {}, 5),
                       galera_window.window({}, {}, None)):
            with self.subTest(report=report["interval_s"]):
                self.assertEqual(galera_window.superseded_findings(report), [])

    def test_missing_counters_leave_the_matching_finding_visible(self):
        first, second = self.valid_pair()
        # No flow-control counters: only the conflict judgment was computed.
        for sample in (first, second):
            sample.pop("wsrep_flow_control_paused_ns", None)
        report = galera_window.window(first, second, 5)
        self.assertEqual(galera_window.superseded_findings(report), ["cert_failures"])
        # No conflict counters: only the flow-control judgment was computed.
        first, second = self.valid_pair()
        for name in ("wsrep_local_cert_failures", "wsrep_local_bf_aborts"):
            first.pop(name, None)
            second.pop(name, None)
        report = galera_window.window(first, second, 5)
        self.assertEqual(galera_window.superseded_findings(report), ["flow_control"])
        # Both conflict counters are required for the cumulative replacement.
        first, second = self.valid_pair()
        first.pop("wsrep_local_bf_aborts", None)
        second.pop("wsrep_local_bf_aborts", None)
        report = galera_window.window(first, second, 5)
        self.assertEqual(galera_window.superseded_findings(report), ["flow_control"])

    def test_malformed_reports_supersede_nothing(self):
        for report in (None, {}, {"rates": None}, {"rates": []}, {"rates": {"flow_control_paused_ns": None}}):
            with self.subTest(report=report):
                self.assertEqual(galera_window.superseded_findings(report), [])


class WindowSchemaTests(unittest.TestCase):
    def setUp(self):
        self.schema = json.loads((ROOT / "docs/schemas/galera-window-1.0.json").read_text(encoding="utf-8"))

    def test_schema_accepts_real_empty_and_partial_superseding_windows(self):
        cases = (
            ("restart", (), []),
            ("missing_flow_control", ("wsrep_flow_control_paused_ns",), ["cert_failures"]),
            ("missing_conflicts", ("wsrep_local_cert_failures", "wsrep_local_bf_aborts"), ["flow_control"]),
        )
        for label, missing, expected in cases:
            first = load_fixture_status("galera-healthy-galera-1", uptime=100)
            second = apply_deltas(first, deltas={"Uptime": 5})
            if label == "restart":
                second["Uptime"] = "10"
            for sample in (first, second):
                for name in missing:
                    sample.pop(name, None)
            with self.subTest(case=label):
                result = galera_window.window(first, second, 5)
                result.update(available=True, supersedes=galera_window.superseded_findings(result))
                self.assertEqual(result["supersedes"], expected)
                validate(result, self.schema)

    def response(self, first, second, elapsed):
        result = galera_window.window(first, second, elapsed)
        result.update(available=True, supersedes=["flow_control", "cert_failures"])
        return result

    def test_real_reports_with_findings_and_unknown_measurements_match_schema(self):
        for name in ("galera-healthy-galera-1", "pxc-healthy-pxc-1"):
            first = load_fixture_status(name, uptime=100)
            second = apply_deltas(first, deltas={
                "Uptime": 5, "wsrep_replicated": 10, "wsrep_local_cert_failures": 5,
                "wsrep_local_bf_aborts": 2, "wsrep_flow_control_paused_ns": 3000000000,
            }, overrides={"wsrep_local_recv_queue": 3})
            first["wsrep_local_recv_queue"] = "1"
            second["wsrep_evs_delayed"] = first["wsrep_gcomm_uuid"] + ":tcp://node:4567:2"
            with self.subTest(fixture=name):
                result = self.response(first, second, 5)
                validate(result, self.schema)
                self.assertEqual({item["id"] for item in result["findings"]}, set(galera_window.RULES))
                self.assertFalse({item["id"] for item in result["findings"]} & set(result["supersedes"]))
        for elapsed in (None, 0.00001, 60.25):
            with self.subTest(elapsed=elapsed):
                validate(self.response({}, {}, elapsed), self.schema)

    def test_unavailable_contract_and_bad_field_shapes(self):
        result = {"schema": galera_window.SCHEMA_VERSION, "available": False,
                  "message": galera_window.IDENTITY_UNAVAILABLE}
        validate(result, self.schema)
        for field, value in (("supersedes", ["flow_control", "cert_failures"]), ("rates", {})):
            with self.subTest(field=field), self.assertRaises(AssertionError):
                validate(dict(result, **{field: value}), self.schema)
        valid = self.response({}, {}, 5)
        for field, value in (("available", False), ("supersedes", ["flow_control_now"]),
                             ("rates", {}), ("now", {}), ("latency", None)):
            invalid = copy.deepcopy(valid)
            invalid[field] = value
            with self.subTest(field=field), self.assertRaises(AssertionError):
                validate(invalid, self.schema)


class Python37SyntaxTests(unittest.TestCase):
    def test_module_and_tests_are_python_37_compatible(self):
        named_expr = getattr(ast, "NamedExpr", ())
        match_stmt = getattr(ast, "Match", ())
        stdlib_patterns = (
            (re.compile(r"\.removeprefix\("), "str.removeprefix needs Python 3.9"),
            (re.compile(r"\.removesuffix\("), "str.removesuffix needs Python 3.9"),
            (re.compile(r"\bfunctools\.cache\b|from\s+functools\s+import[^\n]*\bcache\b"),
             "functools.cache needs Python 3.9"),
        )
        fstring_re = re.compile(r"(?i)(?:^|[^\w])[rub]{0,2}f(\"[^\"\n]*\"|'[^'\n]*')")
        self_doc_re = re.compile(r"=\s*[}:]")
        with_paren_re = re.compile(r"^\s*(?:async\s+)?with\s*\((?:[^()]|\([^()]*\))*\bas\b")

        for rel in ("myflames/galera_window.py", "test/test_galera_window.py"):
            path = ROOT / rel
            with self.subTest(file=rel):
                source = path.read_text(encoding="utf-8")
                try:
                    tree = ast.parse(source, filename=str(path), feature_version=(3, 7))
                except TypeError:
                    tree = ast.parse(source, filename=str(path))
                for node in ast.walk(tree):
                    self.assertFalse(isinstance(node, named_expr), "walrus operator in %s" % rel)
                    self.assertFalse(isinstance(node, match_stmt), "match statement in %s" % rel)
                    if isinstance(node, ast.arguments):
                        self.assertFalse(getattr(node, "posonlyargs", ()), "posonlyargs in %s" % rel)
                for lineno, line in enumerate(source.splitlines(), 1):
                    for pat, reason in stdlib_patterns:
                        if pat.search(line) and "stdlib_patterns" not in line and "needs Python" not in line:
                            self.fail("%s:%d: %s" % (rel, lineno, reason))
                    for m in fstring_re.finditer(line):
                        self.assertIsNone(self_doc_re.search(m.group(1)),
                                          "%s:%d: f-string '=' needs Python 3.8" % (rel, lineno))
                    self.assertIsNone(with_paren_re.match(line),
                                      "%s:%d: parenthesized with needs Python 3.10" % (rel, lineno))


if __name__ == "__main__":
    unittest.main()
