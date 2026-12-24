"""Bound Cluster configuration findings share the Full analysis rules.

Transport replays preserve the real evidence binder and SQL classification.
Variables absent from older recordings stay absent unless explicitly derived.
"""
import copy
import json
from pathlib import Path
import unittest
from unittest import mock

import _cluster_fixtures as F
from _perf_replay import replay
from _reviewed_replay import evidence_body, evidence_options
from myflames import cluster, galera_checks, server_checks
from myflames.perf_common import Reader
from test_chart_data import validate


ROOT = Path(__file__).resolve().parent.parent
CHANGES = {
    "binlog_format": "STATEMENT", "innodb_autoinc_lock_mode": "1",
    "wsrep_slave_threads": "4", "wsrep_applier_threads": "4",
    "wsrep_sst_method": "rsync", "pxc_strict_mode": "PERMISSIVE",
    "wsrep_certify_nonpk": "OFF", "wsrep_mode": "",
}


def changed_connection(name):
    return F.recorded(name, edit=F.editor((F.VARIABLES, F.pairs(**CHANGES))))[0]


class ClusterGaleraConfigTests(unittest.TestCase):
    def test_missing_status_does_not_hide_bound_configuration_problem(self):
        for name in ("galera-11.8-healthy", "pxc-8.4-healthy"):
            with self.subTest(fixture=name):
                conn = F.recorded(name, edit=F.editor(
                    (F.VARIABLES, F.pairs(binlog_format="STATEMENT")),
                    (F.WSREP, F.pairs(wsrep_ready=None))))[0]
                report = cluster.read_status(conn)
                self.assertTrue(report._galera_bound)
                self.assertIn("wsrep_ready", report["galera"]["incomplete"])
                self.assertTrue(any("wsrep_ready" in note for note in report["notes"]))
                finding = next(item for item in report["findings"] if item["id"] == "binlog_format")
                self.assertEqual(finding["status"], "problem")
                self.assertEqual(report["status"], "problem")
                self.assertIn(finding["text"], report["status_why"])

    def test_bound_mariadb_and_pxc_keep_setting_and_use_existing_packets(self):
        schema = json.loads((ROOT / "docs/schemas/cluster-1.0.json").read_text(encoding="utf-8"))
        for name, extra in (("galera-11.8-healthy", "sst_blocks_donor"),
                            ("pxc-8.4-healthy", "pxc_strict_mode")):
            with self.subTest(fixture=name):
                unchanged = F.conn(name)
                cluster.read_status(unchanged)
                conn = changed_connection(name)
                with mock.patch.object(galera_checks, "config_findings", wraps=galera_checks.config_findings) as judge:
                    report = cluster.read_status(conn)
                self.assertTrue(report._galera_bound)
                judge.assert_called_once()
                self.assertIsNone(judge.call_args[1]["tables"])
                findings = {item["id"]: item for item in report["findings"]}
                self.assertTrue({"binlog_format", "autoinc_lock_mode", extra}.issubset(findings))
                self.assertEqual(findings["binlog_format"]["setting"], "binlog_format")
                self.assertEqual(findings["autoinc_lock_mode"]["setting"], "innodb_autoinc_lock_mode")
                self.assertEqual(report["status"], "problem")
                self.assertFalse({"non_innodb_tables", "no_primary_key_certify"} & set(findings))
                validate(report, schema)
                # New names ride the existing packet, with no extra queries.
                self.assertEqual([evidence_body(sql)[0] for sql, _ in conn.calls],
                                 [evidence_body(sql)[0] for sql, _ in unchanged.calls])
                self.assertEqual(len(conn.calls), len(unchanged.calls))
                bodies = [evidence_body(sql)[0] for sql, _ in conn.calls]
                variables = [body for body in bodies if body.startswith(cluster.CLUSTER_TAG + "SHOW GLOBAL VARIABLES")]
                self.assertTrue(variables)
                for body in variables:
                    self.assertTrue(all("'%s'" % key in body for key in CHANGES))
                self.assertFalse(any("information_schema.TABLES" in sql for sql, _ in conn.calls))

    def test_unbound_rotating_route_has_no_config_findings(self):
        for name in ("galera-11.8-healthy", "pxc-8.4-healthy"):
            with self.subTest(fixture=name):
                first = changed_connection(name)
                second = F.recorded(name, edit=F.editor(
                    (F.VARIABLES, F.pairs(**CHANGES)),
                    (F.WSREP, F.pairs(wsrep_gcomm_uuid="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"))))[0]

                class Rotating(object):
                    @evidence_options
                    def run(self, sql, extra_flags=None, timeout=None):
                        body, marker = evidence_body(sql)
                        target = second if marker is not None and cluster.WSREP_STATUS_SQL in body else first
                        return target.run(sql, extra_flags=extra_flags, timeout=timeout)

                with mock.patch.object(galera_checks, "config_findings", wraps=galera_checks.config_findings) as judge:
                    result = cluster.read_status(Rotating())
                self.assertTrue(result["available"])
                self.assertFalse(result._galera_bound)
                self.assertFalse(any("setting" in finding for finding in result["findings"]))
                judge.assert_not_called()

    def test_unavailable_status_has_no_config_findings(self):
        conn = F.recorded("galera-11.8-healthy", edit=F.editor(
            (F.VARIABLES, F.pairs(**CHANGES)),
            (F.WSREP, lambda _text: F.refused("ERROR 1227 (42000): Access denied"))))[0]
        with mock.patch.object(galera_checks, "config_findings", wraps=galera_checks.config_findings) as judge:
            result = cluster.read_status(conn)
        self.assertFalse(result["available"])
        self.assertFalse(result._galera_bound)
        self.assertFalse(any("setting" in finding for finding in result["findings"]))
        judge.assert_not_called()

    def test_since_start_finding_ids_survive_with_explicit_spans(self):
        conn = F.recorded("galera-11.8-healthy", edit=F.editor((F.WSREP, F.pairs(
            wsrep_flow_control_paused="0.4", wsrep_local_cert_failures="7"))))[0]
        findings = {item["id"]: item for item in cluster.read_status(conn)["findings"]}
        self.assertIn("since start or the last statistics reset", findings["flow_control"]["text"])
        self.assertIn("since the Galera provider started", findings["cert_failures"]["text"])
        self.assertIn("Statistics resets do not clear", findings["cert_failures"]["text"])

    def test_full_analysis_keeps_separate_wsrep_and_config_checks(self):
        conn = changed_connection("galera-11.8-healthy")
        reader = Reader(conn, cluster.CLUSTER_TAG)
        server, _user = cluster._preflight(reader)
        status = reader.pairs(cluster.WSREP_STATUS_SQL)
        raw = {"status": status, "galera": {
            "variables": server.variables, "status": status,
            "members": reader.rows(cluster.WSREP_MEMBERS_SQL), "pxc": None,
        }}
        original = copy.deepcopy(raw)
        wsrep = server_checks._wsrep(server, raw)
        config = server_checks._galera_config(server, raw)
        self.assertEqual([(item["key"], item["status"]) for item in wsrep], [("wsrep", "ok")])
        self.assertEqual([(item["key"], item["status"]) for item in config], [("galera_config", "problem")])
        self.assertNotIn("binlog_format", wsrep[0]["explain"])
        self.assertIn("binlog_format", config[0]["sources"])
        self.assertEqual(raw, original)
        # The Full analysis already requested these variables before Cluster
        # added configuration findings, so its deduplicated projection is unchanged.
        self.assertTrue(set(CHANGES).issubset(set(cluster.EXTRA_VARIABLES)))
        self.assertTrue(set(server_checks.GALERA_CONFIG_VARIABLES).issubset(set(cluster.EXTRA_VARIABLES)))

    def test_full_analysis_historical_variable_projection_still_replays(self):
        # These older synthetic captures normalize the original membership
        # projection before adding configuration names. Cluster must preserve
        # that shared projection when extending its own bound preflight.
        for name in ("mariadb114", "mariadb114-no-engines"):
            with self.subTest(fixture=name):
                conn, _data = replay("report", "checks-" + name)
                result = server_checks.server_checks(conn)
                self.assertEqual(result["schema_version"], "checks-1.0")
                checks = {item["key"]: item for item in result["checks"]}
                self.assertEqual(checks["wsrep"]["status"], "watch")
                self.assertEqual(len([item for item in result["checks"] if item["key"] == "galera_config"]), 1)


if __name__ == "__main__":
    unittest.main()
