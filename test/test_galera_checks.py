"""galera_checks judges Galera configuration from recorded global variables.

Base variable sets come from the live recordings in test/fixtures/cluster
(MariaDB 11.8 galera-healthy-galera-1, PXC 8.4 pxc-healthy-pxc-1); the 10.11,
11.4 and 8.0 sets are the same recordings with the version string changed,
since the rules here read only variables both versions share. Only globals
from SHOW are used, never the PXC session's @@wsrep_on (the identity query
returns it, but PXC has no global wsrep_on).
"""
import ast
import sys
import copy
import json
import unittest
from pathlib import Path
from unittest import mock

from myflames import cluster, galera_checks, server_info

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "cluster"
MODULE_PATH = Path(galera_checks.__file__).resolve()
TEST_PATH = Path(__file__).resolve()


def _recording(name):
    with (FIXTURES / (name + ".json")).open(encoding="utf-8") as handle:
        return json.load(handle)["queries"]


def _mariadb_variables(version):
    queries = _recording("galera-healthy-galera-1")
    identity = dict(zip(queries["identity"]["columns"], queries["identity"]["rows"][0]))
    variables = dict(queries["wsrep_variables"]["rows"])
    variables["version"] = version
    variables["version_comment"] = identity["version_comment"]
    return variables


def _pxc_variables(version):
    queries = _recording("pxc-healthy-pxc-1")
    identity = dict(zip(queries["identity"]["columns"], queries["identity"]["rows"][0]))
    variables = dict(queries["wsrep_variables"]["rows"])
    variables.update(dict(queries["pxc_variables"]["rows"]))
    variables["version"] = version
    variables["version_comment"] = identity["version_comment"]
    variables.pop("wsrep_on", None)  # PXC has no global wsrep_on
    return variables


MARIADB = "MariaDB"
PXC = "Percona XtraDB Cluster"
MYSQL_GALERA = "MySQL"

SETS = {
    "mariadb-10.11": ("mariadb", MARIADB, "10.11.13-MariaDB-ubu2204", _mariadb_variables("10.11.13-MariaDB-ubu2204")),
    "mariadb-11.4": ("mariadb", MARIADB, "11.4.8-MariaDB-ubu2404", _mariadb_variables("11.4.8-MariaDB-ubu2404")),
    "mariadb-11.8": ("mariadb", MARIADB, "11.8.9-MariaDB-ubu2404-log", _mariadb_variables("11.8.9-MariaDB-ubu2404-log")),
    "pxc-8.0": ("mysql", PXC, "8.0.44-35.1", _pxc_variables("8.0.44-35.1")),
    "pxc-8.4": ("mysql", PXC, "8.4.11-11.1", _pxc_variables("8.4.11-11.1")),
}
MARIADB_SETS = [name for name in SETS if name.startswith("mariadb")]
PXC_SETS = [name for name in SETS if name.startswith("pxc")]


def _mysql_galera_variables():
    return {
        "version": "8.0.39",
        "version_comment": "MySQL Community Server - GPL",
        "wsrep_provider": "/usr/lib/galera/libgalera_smm.so",
        "wsrep_sst_method": "rsync",
        "wsrep_certify_nonPK": "ON",
        "wsrep_replicate_myisam": "OFF",
        "wsrep_slave_threads": "2",
        "innodb_autoinc_lock_mode": "2",
        "binlog_format": "ROW",
    }


def check(name, change=None, tables=None, status=None, drop=()):
    engine, product, version, variables = SETS[name]
    variables = copy.deepcopy(variables)
    for key in drop:
        variables.pop(key, None)
        variables.pop(key.lower(), None)
    if change:
        variables.update(change)
    return galera_checks.config_findings(engine, product, version, variables,
                                         tables=tables, status=status)


def findings(name, change=None, tables=None, status=None, drop=()):
    return check(name, change=change, tables=tables, status=status, drop=drop)["findings"]


def notes(name, change=None, tables=None, status=None, drop=()):
    return check(name, change=change, tables=tables, status=status, drop=drop)["notes"]


def by_id(items, rule):
    return [item for item in items if item["id"] == rule]


_UNSET = object()


def table(engine, name, pk=True, schema="app", has_promotable_unique_key=_UNSET):
    row = {"schema": schema, "name": name, "engine": engine, "has_primary_key": pk}
    if has_promotable_unique_key is not _UNSET:
        row["has_promotable_unique_key"] = has_promotable_unique_key
    return row


def _cluster_report(items):
    return {
        "kind": "galera",
        "available": True,
        "message": None,
        "cluster": {"quorum": True},
        "members": [{"name": "node-1", "status": "ok"}],
        "summary": {"members": 0, "ok": 0, "watch": 0, "problem": 0, "unknown": 0},
        "findings": copy.deepcopy(items),
        "status_why": [],
        "galera": {"incomplete": []},
    }


def _all_scenario_results():
    """Exercise every branch (findings, notes, missing and malformed values)
    across MariaDB, PXC 8.0/8.4 and non-PXC MySQL Galera."""
    results = []
    mixed_tables = [
        table("MyISAM", "m1"),
        table("Aria", "a1"),
        table("MEMORY", "x1"),
        table("InnoDB", "nopk", pk=False),
        table("InnoDB", "nopk_confirmed", pk=False, has_promotable_unique_key=False),
        table("InnoDB", "nopk_promoted", pk=False, has_promotable_unique_key=True),
        table("InnoDB", "good", pk=True),
    ]
    many_tables = [table("MEMORY", "mem_%d" % n) for n in range(12)] + [
        table("InnoDB", "npk_%d" % n, pk=False, has_promotable_unique_key=False) for n in range(11)
    ]
    for name in SETS:
        results.append(check(name))
        results.append(check(name, {"binlog_format": "ROW", "innodb_autoinc_lock_mode": "2"}))
        results.append(check(name, {"binlog_format": "STATEMENT", "innodb_autoinc_lock_mode": "1"},
                             tables=mixed_tables))
        results.append(check(name, {"binlog_format": "MIXED", "innodb_autoinc_lock_mode": "0"},
                             tables=many_tables))
        results.append(check(name, {"binlog_format": "BOGUS", "innodb_autoinc_lock_mode": "9",
                                    "wsrep_certify_nonPK": "maybe", "wsrep_sst_method": ""},
                             tables=mixed_tables))
        results.append(check(name, drop=("wsrep_mode", "wsrep_certify_nonPK", "wsrep_replicate_myisam",
                                         "pxc_strict_mode", "wsrep_sst_method", "wsrep_slave_threads",
                                         "wsrep_applier_threads"),
                             tables=mixed_tables))
    for name in MARIADB_SETS:
        results.append(check(name, {"wsrep_sst_method": "rsync", "wsrep_slave_threads": "4",
                                    "innodb_autoinc_lock_mode": "1"}))
        results.append(check(name, {"wsrep_sst_method": "rsync_wan", "wsrep_slave_threads": "1",
                                    "innodb_autoinc_lock_mode": "0"}))
        results.append(check(name, {"wsrep_sst_method": "mariabackup",
                                    "wsrep_mode": " REPLICATE_MYISAM , REPLICATE_ARIA , REQUIRED_PRIMARY_KEY "},
                             tables=mixed_tables))
        results.append(check(name, {"wsrep_mode": "NOT_A_FLAG", "wsrep_slave_threads": ""},
                             tables=mixed_tables))
        results.append(check(name, {"wsrep_on": "OFF"}, status={"wsrep_connected": "ON"}))
        results.append(check(name, {"wsrep_on": "OFF", "wsrep_mode": "REPLICATE_MYISAM,REPLICATE_ARIA"},
                             tables=mixed_tables, status={"wsrep_connected": "ON"}))
        results.append(check(name, {"wsrep_on": "BOGUS", "wsrep_mode": "REPLICATE_MYISAM"},
                             tables=mixed_tables, status={"wsrep_connected": "ON"}))
    for name in PXC_SETS:
        for mode in ("ENFORCING", "MASTER", "PERMISSIVE", "DISABLED", "INVALID"):
            results.append(check(name, {"pxc_strict_mode": mode, "wsrep_replicate_myisam": "ON",
                                        "wsrep_certify_nonPK": "ON", "innodb_autoinc_lock_mode": "1",
                                        "wsrep_applier_threads": "1"},
                                 tables=mixed_tables))
            results.append(check(name, {"pxc_strict_mode": mode, "wsrep_replicate_myisam": "OFF",
                                        "wsrep_certify_nonPK": "OFF", "innodb_autoinc_lock_mode": "0",
                                        "wsrep_applier_threads": "4"},
                                 tables=mixed_tables))
    results.append(galera_checks.config_findings(
        "mysql", MYSQL_GALERA, "8.0.39", _mysql_galera_variables(), tables=mixed_tables))
    results.append(galera_checks.config_findings(
        "mysql", MYSQL_GALERA, "8.0.39",
        dict(_mysql_galera_variables(), wsrep_replicate_myisam="ON", innodb_autoinc_lock_mode="1",
             binlog_format="STATEMENT"),
        tables=mixed_tables))
    return results


class ShapeAndContractTest(unittest.TestCase):
    def test_result_shape_and_severity_contract(self):
        for res in _all_scenario_results():
            self.assertEqual({"findings", "notes"}, set(res))
            for item in res["findings"]:
                self.assertEqual({"id", "status", "title", "text", "setting"}, set(item))
                self.assertIn(item["status"], ("watch", "problem"))
                self.assertIn(item["status"], cluster.STATUSES)
                self.assertIn(item["status"], cluster._RANK)
                self.assertIn(item["id"], galera_checks.RULES)
                self.assertNotIn("source", item)
                self.assertTrue(item["title"])
                self.assertTrue(item["text"])
                self.assertTrue(item["setting"])
            for note in res["notes"]:
                self.assertEqual({"id", "text", "setting"}, set(note))
                self.assertIn(note["id"], galera_checks.RULES)
                self.assertNotIn("source", note)
                self.assertTrue(note["text"])
                self.assertTrue(note["setting"])

    def test_rules_cover_every_known_id(self):
        self.assertEqual({
            "wsrep_off", "sst_blocks_donor", "pxc_strict_mode", "non_innodb_tables",
            "no_primary_key_certify", "wsrep_mode_required_pk", "autoinc_lock_mode",
            "binlog_format", "applier_threads",
        }, set(galera_checks.RULES))

    def test_every_finding_passes_cluster_finish_and_at_or_worse(self):
        all_findings = []
        seen_ids = set()
        for res in _all_scenario_results():
            for item in res["findings"]:
                all_findings.append(item)
                seen_ids.add(item["id"])
                report = _cluster_report([item])
                cluster._finish(report)
                self.assertEqual(item["status"], report["status"])
                self.assertIn(report["status"], cluster.STATUSES)
                self.assertEqual(1, len(cluster.at_or_worse(report, "watch")))
                expected_problem = 1 if item["status"] == "problem" else 0
                self.assertEqual(expected_problem, len(cluster.at_or_worse(report, "problem")))
        # Every finding-producing rule is covered through cluster._finish.
        self.assertEqual({
            "wsrep_off", "sst_blocks_donor", "pxc_strict_mode", "non_innodb_tables",
            "no_primary_key_certify", "autoinc_lock_mode", "binlog_format",
        }, seen_ids)
        # Combined mixed findings sort problems before watches.
        combined = _cluster_report(all_findings)
        cluster._finish(combined)
        self.assertEqual("problem", combined["status"])
        ranks = [cluster._RANK[f["status"]] for f in combined["findings"]]
        self.assertEqual(sorted(ranks, reverse=True), ranks)
        # A notes-only result leaves cluster status ok.
        clean = check("pxc-8.4", {"pxc_strict_mode": "MASTER", "binlog_format": "ROW",
                                  "innodb_autoinc_lock_mode": "2"})
        self.assertEqual([], clean["findings"])
        self.assertTrue(clean["notes"])
        ok_report = _cluster_report(clean["findings"])
        cluster._finish(ok_report)
        self.assertEqual("ok", ok_report["status"])

    def test_no_local_scratch_paths_in_module_or_output(self):
        source = MODULE_PATH.read_text(encoding="utf-8")
        self.assertNotIn("local/", source)
        for res in _all_scenario_results():
            for item in res["findings"]:
                self.assertNotIn("local/", item["title"].lower())
                self.assertNotIn("local/", item["text"].lower())
            for note in res["notes"]:
                self.assertNotIn("local/", note["text"].lower())


class ProjectInvariantsTest(unittest.TestCase):
    def test_python_37_syntax(self):
        for path in (MODULE_PATH, TEST_PATH):
            source = path.read_text(encoding="utf-8")
            if sys.version_info >= (3, 8):
                ast.parse(source, filename=str(path), feature_version=(3, 7))
            else:
                ast.parse(source, filename=str(path))  # The interpreter itself is 3.7.

    def test_no_em_dash_or_gcache_in_emitted_strings_or_rules(self):
        for rule_id, desc in galera_checks.RULES.items():
            self.assertNotIn("\u2014", desc, rule_id)
            self.assertNotIn("gcache", desc.lower(), rule_id)
        for res in _all_scenario_results():
            for item in res["findings"]:
                for field in ("title", "text", "setting"):
                    self.assertNotIn("\u2014", item[field], (item["id"], field))
                    self.assertNotIn("gcache", item[field].lower(), (item["id"], field))
            for note in res["notes"]:
                for field in ("text", "setting"):
                    self.assertNotIn("\u2014", note[field], (note["id"], field))
                    self.assertNotIn("gcache", note[field].lower(), (note["id"], field))

    def test_no_em_dash_or_gcache_in_module_string_literals(self):
        tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"), filename=str(MODULE_PATH))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertNotIn("\u2014", node.value)
                self.assertNotIn("gcache", node.value.lower())


class GaleraDetectionTest(unittest.TestCase):
    def test_mariadb_with_wsrep_off_and_not_connected_returns_empty(self):
        res = check("mariadb-11.8", {"wsrep_on": "OFF"})
        self.assertEqual({"findings": [], "notes": []}, res)
        res = check("mariadb-11.8", {"wsrep_on": "OFF"},
                    status={"wsrep_connected": "OFF", "wsrep_cluster_size": "0"})
        self.assertEqual({"findings": [], "notes": []}, res)

    def test_mariadb_with_wsrep_off_and_connected_provider_is_checked(self):
        for stat in ({"wsrep_connected": "ON"}, {"WSREP_CLUSTER_SIZE": "3"}):
            res = check("mariadb-11.8", {"wsrep_on": "OFF", "wsrep_sst_method": "rsync"},
                        status=stat)
            self.assertEqual(1, len(by_id(res["findings"], "sst_blocks_donor")), stat)
            self.assertEqual(1, len(by_id(res["notes"], "applier_threads")), stat)
            wsrep_off = by_id(res["findings"], "wsrep_off")
            self.assertEqual(1, len(wsrep_off), stat)
            self.assertEqual("problem", wsrep_off[0]["status"])
            self.assertEqual("wsrep_on", wsrep_off[0]["setting"])
            self.assertIn("new sessions", wsrep_off[0]["text"].lower())
            self.assertIn("local", wsrep_off[0]["text"].lower())

    def test_mariadb_with_unreadable_wsrep_on_and_connected_provider_emits_note(self):
        res = check("mariadb-11.8", {"wsrep_on": "BOGUS"}, status={"wsrep_connected": "ON"})
        self.assertEqual([], by_id(res["findings"], "wsrep_off"))
        note = by_id(res["notes"], "wsrep_off")
        self.assertEqual(1, len(note))
        self.assertEqual("wsrep_on", note[0]["setting"])
        self.assertIn("invalid", note[0]["text"])

    def test_connected_non_primary_provider_does_not_establish_incoming_replication(self):
        # M/sql/wsrep_server_service.cc:366-370 sets exactly this combination
        # for s_connected, including when isolated from the Primary component.
        stat = {"wsrep_connected": "ON", "wsrep_cluster_status": "non-Primary",
                "wsrep_ready": "OFF"}
        res = check("mariadb-11.8", {"wsrep_on": "OFF"}, status=stat)
        text = by_id(res["findings"], "wsrep_off")[0]["text"]
        self.assertNotIn("receives and applies", text)
        self.assertIn("non-Primary", text)
        self.assertIn("wsrep_ready OFF", text)
        self.assertIn("connectivity alone does not establish replication", text)

    def test_wsrep_off_requires_connected_primary_and_ready_for_incoming_claim(self):
        complete = {"wsrep_connected": "ON", "wsrep_cluster_status": "Primary",
                    "wsrep_ready": "ON", "wsrep_cluster_size": "3"}
        for setting, values in (
                ("wsrep_connected", (None, "OFF", "BOGUS")),
                ("wsrep_cluster_status", (None, "non-Primary", "Disconnected", "BOGUS")),
                ("wsrep_ready", (None, "OFF", "BOGUS"))):
            for value in values:
                stat = dict(complete)
                if value is None:
                    stat.pop(setting)
                else:
                    stat[setting] = value
                with self.subTest(setting=setting, value=value):
                    res = check("mariadb-11.8", {"wsrep_on": "OFF"}, status=stat)
                    text = by_id(res["findings"], "wsrep_off")[0]["text"]
                    self.assertNotIn("receives and applies", text)
                    self.assertNotIn("can receive and apply", text)
                    self.assertIn("connectivity alone does not establish replication", text)
        for stat in (complete, {key.upper(): value for key, value in complete.items()}):
            res = check("mariadb-11.8", {"wsrep_on": "OFF"}, status=stat)
            text = by_id(res["findings"], "wsrep_off")[0]["text"]
            self.assertIn("can receive and apply", text)
            self.assertIn("Primary", text)
            self.assertIn("wsrep_ready ON", text)

    def test_provider_connection_without_component_or_readiness_withholds_incoming_claim(self):
        for stat in ({"wsrep_connected": "ON"}, {"wsrep_cluster_size": "3"}):
            with self.subTest(status=stat):
                res = check("mariadb-11.8", {"wsrep_on": "OFF"}, status=stat)
                text = by_id(res["findings"], "wsrep_off")[0]["text"]
                self.assertNotIn("receives and applies", text)
                self.assertIn("connectivity alone does not establish replication", text)

    def test_mariadb_with_wsrep_off_and_no_provider_is_empty_even_with_status(self):
        res = check("mariadb-11.8", {"wsrep_on": "OFF", "wsrep_provider": "none"},
                    status={"wsrep_connected": "ON"})
        self.assertEqual({"findings": [], "notes": []}, res)

    def test_plain_mysql_without_wsrep_variables_returns_empty(self):
        variables = {"version": "8.4.11", "version_comment": "MySQL Community Server - GPL"}
        self.assertEqual({"findings": [], "notes": []},
                         galera_checks.config_findings("mysql", "MySQL", "8.4.11", variables))

    def test_mariadb_without_provider_returns_empty(self):
        res = check("mariadb-11.4", {"wsrep_provider": "none"}, drop=("wsrep_on",))
        self.assertEqual({"findings": [], "notes": []}, res)

    def test_pxc_variables_carry_no_global_wsrep_on(self):
        for name in PXC_SETS:
            self.assertNotIn("wsrep_on", SETS[name][3])

    def test_pxc_is_judged_through_wsrep_provider(self):
        res = check("pxc-8.4")
        self.assertTrue(res["notes"] or res["findings"])
        self.assertEqual({"findings": [], "notes": []}, check("pxc-8.4", {"wsrep_provider": "none"}))

    def test_uses_server_info_galera_enabled_when_present(self):
        with mock.patch.object(server_info, "galera_enabled", return_value=False, create=True) as helper:
            res = check("pxc-8.4")
            self.assertEqual({"findings": [], "notes": []}, res)
            self.assertTrue(helper.called)
        with mock.patch.object(server_info, "galera_enabled", return_value=True, create=True) as helper:
            res = galera_checks.config_findings(
                "mysql", PXC, "8.4.11-11.1",
                {"pxc_strict_mode": "PERMISSIVE", "binlog_format": "ROW", "innodb_autoinc_lock_mode": "2"})
            self.assertEqual(1, len(by_id(res["findings"], "pxc_strict_mode")))
            self.assertTrue(helper.called)

    def test_non_pxc_mysql_galera_is_handled_without_pxc_assumptions(self):
        variables = _mysql_galera_variables()
        res = galera_checks.config_findings(
            "mysql", MYSQL_GALERA, "8.0.39", variables,
            tables=[table("InnoDB", "npk", pk=False), table("MyISAM", "m1")])
        self.assertEqual([], by_id(res["findings"], "pxc_strict_mode"))
        self.assertEqual([], by_id(res["notes"], "pxc_strict_mode"))
        self.assertEqual([], by_id(res["notes"], "wsrep_mode_required_pk"))
        sst = by_id(res["findings"], "sst_blocks_donor")
        self.assertEqual(1, len(sst))
        self.assertNotIn("mariabackup", sst[0]["text"])
        applier = by_id(res["notes"], "applier_threads")
        self.assertEqual(1, len(applier))
        self.assertEqual("wsrep_slave_threads", applier[0]["setting"])
        self.assertNotIn("deprecated alias", applier[0]["text"])
        npk = by_id(res["findings"], "no_primary_key_certify")
        self.assertEqual(1, len(npk))
        self.assertEqual("watch", npk[0]["status"])
        self.assertIn("falls back", npk[0]["text"])


class SstBlocksDonorTest(unittest.TestCase):
    def test_rsync_watches_on_mariadb_with_precise_mariabackup_locking(self):
        for name in MARIADB_SETS:
            hit = by_id(findings(name, {"wsrep_sst_method": "rsync"}), "sst_blocks_donor")
            self.assertEqual(1, len(hit), name)
            self.assertEqual("watch", hit[0]["status"])
            self.assertEqual("wsrep_sst_method", hit[0]["setting"])
            self.assertIn("mariabackup", hit[0]["text"])
            self.assertIn("BACKUP STAGE BLOCK_COMMIT", hit[0]["text"])
            self.assertIn("non-transactional", hit[0]["text"])
            self.assertNotIn("blocks only DDL", hit[0]["text"])

    def test_rsync_wan_watches_on_mariadb(self):
        hit = by_id(findings("mariadb-11.8", {"wsrep_sst_method": "rsync_wan"}), "sst_blocks_donor")
        self.assertEqual(1, len(hit))
        self.assertEqual("watch", hit[0]["status"])

    def test_mariabackup_is_quiet_on_mariadb(self):
        for name in MARIADB_SETS:
            res = check(name, {"wsrep_sst_method": "mariabackup"})
            self.assertEqual([], by_id(res["findings"], "sst_blocks_donor"), name)
            self.assertEqual([], by_id(res["notes"], "sst_blocks_donor"), name)

    def test_missing_or_empty_sst_method_notes_instead_of_assuming(self):
        absent = check("mariadb-11.8", drop=("wsrep_sst_method",))
        self.assertEqual([], by_id(absent["findings"], "sst_blocks_donor"))
        note = by_id(absent["notes"], "sst_blocks_donor")
        self.assertEqual(1, len(note))
        self.assertIn("not reported", note[0]["text"])

        empty = check("mariadb-11.8", {"wsrep_sst_method": "   "})
        self.assertEqual([], by_id(empty["findings"], "sst_blocks_donor"))
        note = by_id(empty["notes"], "sst_blocks_donor")
        self.assertEqual(1, len(note))
        self.assertIn("empty", note[0]["text"])

    def test_pxc_never_reports_it(self):
        for name in PXC_SETS:
            res = check(name, {"wsrep_sst_method": "rsync"})
            self.assertEqual([], by_id(res["findings"], "sst_blocks_donor"), name)
            self.assertEqual([], by_id(res["notes"], "sst_blocks_donor"), name)


class PxcStrictModeTest(unittest.TestCase):
    def test_enforcing_is_quiet(self):
        for name in PXC_SETS:
            self.assertEqual("ENFORCING", SETS[name][3]["pxc_strict_mode"])
            res = check(name)
            self.assertEqual([], by_id(res["findings"], "pxc_strict_mode"), name)
            self.assertEqual([], by_id(res["notes"], "pxc_strict_mode"), name)

    def test_disabled_and_permissive_watch(self):
        for name in PXC_SETS:
            for mode in ("DISABLED", "PERMISSIVE"):
                hit = by_id(findings(name, {"pxc_strict_mode": mode}), "pxc_strict_mode")
                self.assertEqual(1, len(hit), (name, mode))
                self.assertEqual("watch", hit[0]["status"])
                self.assertIn("non-InnoDB", hit[0]["text"])
                self.assertIn("GET_LOCK", hit[0]["text"])

    def test_master_is_a_note_and_names_the_four_allowed(self):
        for name in PXC_SETS:
            res = check(name, {"pxc_strict_mode": "MASTER"})
            self.assertEqual([], by_id(res["findings"], "pxc_strict_mode"), name)
            hit = by_id(res["notes"], "pxc_strict_mode")
            self.assertEqual(1, len(hit), name)
            self.assertEqual("pxc_strict_mode", hit[0]["setting"])
            for allowed in ("LOCK TABLES", "GET_LOCK", "HANDLER", "SERIALIZABLE"):
                self.assertIn(allowed, hit[0]["text"])

    def test_absent_and_malformed_pxc_strict_mode_emit_notes(self):
        absent = check("pxc-8.4", drop=("pxc_strict_mode",))
        self.assertEqual([], by_id(absent["findings"], "pxc_strict_mode"))
        note = by_id(absent["notes"], "pxc_strict_mode")
        self.assertEqual(1, len(note))
        self.assertIn("not reported", note[0]["text"])

        bad = check("pxc-8.4", {"pxc_strict_mode": "UNKNOWN_MODE"})
        self.assertEqual([], by_id(bad["findings"], "pxc_strict_mode"))
        note = by_id(bad["notes"], "pxc_strict_mode")
        self.assertEqual(1, len(note))
        self.assertIn("invalid", note[0]["text"])

    def test_mariadb_never_reports_it(self):
        for name in MARIADB_SETS:
            res = check(name)
            self.assertEqual([], by_id(res["findings"], "pxc_strict_mode"), name)
            self.assertEqual([], by_id(res["notes"], "pxc_strict_mode"), name)


class NonInnodbTablesTest(unittest.TestCase):
    def test_myisam_without_the_flag_is_a_problem_on_mariadb(self):
        for name in MARIADB_SETS:
            hit = by_id(findings(name, tables=[table("MyISAM", "t1")]), "non_innodb_tables")
            self.assertEqual(1, len(hit), name)
            self.assertEqual("problem", hit[0]["status"])
            self.assertIn("app.t1", hit[0]["text"])

    def test_myisam_with_replicate_myisam_watches_on_mariadb_including_whitespace(self):
        for raw in ("REPLICATE_MYISAM", " STRICT_REPLICATION , REPLICATE_MYISAM "):
            hit = by_id(findings("mariadb-11.4", {"wsrep_mode": raw},
                                 tables=[table("MyISAM", "t1")]), "non_innodb_tables")
            self.assertEqual(1, len(hit), raw)
            self.assertEqual("watch", hit[0]["status"])
            self.assertIn("REPLICATE_MYISAM", hit[0]["text"])
            self.assertIn("without certification", hit[0]["text"])
            self.assertIn("wsrep_on", hit[0]["text"])
            self.assertIn("locally", hit[0]["text"].lower())

    def test_mariadb_wsrep_off_conditions_replicate_myisam_and_aria_as_problem(self):
        for flag, eng in (("REPLICATE_MYISAM", "MyISAM"), ("REPLICATE_ARIA", "Aria")):
            res = check("mariadb-11.8", {"wsrep_on": "OFF", "wsrep_mode": flag},
                        tables=[table(eng, "t1")], status={"wsrep_connected": "ON"})
            off_hit = by_id(res["findings"], "wsrep_off")
            self.assertEqual(1, len(off_hit), flag)
            self.assertEqual("problem", off_hit[0]["status"])
            hit = by_id(res["findings"], "non_innodb_tables")
            self.assertEqual(1, len(hit), flag)
            self.assertEqual("problem", hit[0]["status"], flag)
            self.assertIn("wsrep_on", hit[0]["text"])
            self.assertIn("new sessions", hit[0]["text"].lower())
            self.assertIn("local", hit[0]["text"].lower())
            self.assertIn(flag, hit[0]["text"])
            self.assertIn("existing session", hit[0]["text"].lower())

    def test_mariadb_toi_requires_global_and_session_wsrep_on_for_both_engines(self):
        # M/sql/wsrep_mysqld.h:242 gates TOI on both WSREP_ON and WSREP(thd).
        for flag, eng in (("REPLICATE_MYISAM", "MyISAM"), ("REPLICATE_ARIA", "Aria")):
            for global_on in ("OFF", "ON"):
                with self.subTest(flag=flag, global_wsrep_on=global_on):
                    res = check("mariadb-11.8", {"wsrep_on": global_on, "wsrep_mode": flag},
                                tables=[table(eng, "t1")], status={"wsrep_connected": "ON"})
                    hit = by_id(res["findings"], "non_innodb_tables")[0]
                    text = hit["text"]
                    self.assertIn("global and session wsrep_on", text)
                    if global_on == "OFF":
                        self.assertEqual("problem", hit["status"])
                        self.assertIn("existing sessions", text)
                        self.assertIn("can stay local", text)
                        self.assertNotIn("still replicates through total order isolation", text)
                    else:
                        self.assertEqual("watch", hit["status"])
                        self.assertIn("without certification", text)
                        self.assertIn("session that sets wsrep_on OFF", text)

    def test_mariadb_unreadable_wsrep_on_withholds_replicate_myisam_claim(self):
        res = check("mariadb-11.8", {"wsrep_on": "BOGUS", "wsrep_mode": "REPLICATE_MYISAM"},
                    tables=[table("MyISAM", "t1")], status={"wsrep_connected": "ON"})
        self.assertEqual([], by_id(res["findings"], "non_innodb_tables"))
        note = by_id(res["notes"], "non_innodb_tables")
        self.assertEqual(1, len(note))
        self.assertEqual("wsrep_on", note[0]["setting"])
        self.assertIn("wsrep_on", note[0]["text"])

    def test_aria_needs_its_own_flag_on_mariadb(self):
        with_flag = by_id(findings("mariadb-11.8", {"wsrep_mode": "REPLICATE_ARIA"},
                                   tables=[table("Aria", "t1")]), "non_innodb_tables")
        self.assertEqual("watch", with_flag[0]["status"])
        other_flag = by_id(findings("mariadb-11.8", {"wsrep_mode": "REPLICATE_MYISAM"},
                                    tables=[table("Aria", "t1")]), "non_innodb_tables")
        self.assertEqual("problem", other_flag[0]["status"])

    def test_mariadb_missing_or_malformed_wsrep_mode_withholds_myisam_conclusion(self):
        for res in (
            check("mariadb-11.8", drop=("wsrep_mode",), tables=[table("MyISAM", "t1")]),
            check("mariadb-11.8", {"wsrep_mode": None}, tables=[table("Aria", "a1")]),
            check("mariadb-11.8", {"wsrep_mode": "BOGUS"}, tables=[table("MyISAM", "t1")]),
            check("mariadb-11.8", {"wsrep_mode": "REPLICATE_MYISAM,"}, tables=[table("MyISAM", "t1")]),
        ):
            self.assertEqual([], by_id(res["findings"], "non_innodb_tables"))
            note = by_id(res["notes"], "non_innodb_tables")
            self.assertEqual(1, len(note))
            self.assertEqual("wsrep_mode", note[0]["setting"])
            self.assertIn("wsrep_mode", note[0]["text"])

    def test_mariadb_memory_still_problems_when_wsrep_mode_missing(self):
        res = check("mariadb-11.8", drop=("wsrep_mode",),
                    tables=[table("MEMORY", "x1"), table("MyISAM", "m1")])
        hit = by_id(res["findings"], "non_innodb_tables")
        self.assertEqual(1, len(hit))
        self.assertEqual("problem", hit[0]["status"])
        self.assertIn("app.x1", hit[0]["text"])
        self.assertNotIn("app.m1", hit[0]["text"])
        note = by_id(res["notes"], "non_innodb_tables")
        self.assertEqual(1, len(note))
        self.assertIn("app.m1", note[0]["text"])

    def test_pxc_enforcing_and_master_qualify_dml_refusal_and_warn_unreplicated(self):
        for name in PXC_SETS:
            for mode in ("ENFORCING", "MASTER"):
                for eng in ("MyISAM", "MEMORY"):
                    hit = by_id(findings(name, {"pxc_strict_mode": mode},
                                         tables=[table(eng, "t1")]), "non_innodb_tables")
                    self.assertEqual(1, len(hit), (name, mode, eng))
                    self.assertEqual("problem", hit[0]["status"])
                    self.assertEqual("pxc_strict_mode", hit[0]["setting"])
                    text = hit[0]["text"]
                    self.assertIn("refuses DML", text)
                    self.assertIn("multi-table DELETE", text)
                    self.assertIn("multi-table UPDATE", text)
                    self.assertIn("first table", text)
                    self.assertIn("unreplicated", text.lower())

    def test_pxc_permissive_and_disabled_myisam_warns_about_session_override(self):
        for name in PXC_SETS:
            for mode in ("PERMISSIVE", "DISABLED"):
                off = by_id(findings(name, {"pxc_strict_mode": mode, "wsrep_replicate_myisam": "OFF"},
                                     tables=[table("MyISAM", "t1")]), "non_innodb_tables")
                self.assertEqual("problem", off[0]["status"], (name, mode))
                self.assertIn("default for new sessions", off[0]["text"])

                on = by_id(findings(name, {"pxc_strict_mode": mode, "wsrep_replicate_myisam": "ON"},
                                    tables=[table("MyISAM", "t1")]), "non_innodb_tables")
                self.assertEqual("watch", on[0]["status"], (name, mode))
                self.assertIn("session variable", on[0]["text"])
                self.assertIn("default for new sessions", on[0]["text"])
                self.assertIn("unreplicated", on[0]["text"])

    def test_pxc_missing_or_malformed_replicate_myisam_or_strict_mode_withholds(self):
        for change, drop, expected_setting in (
            ({}, ("pxc_strict_mode",), "pxc_strict_mode"),
            ({"pxc_strict_mode": "BOGUS"}, (), "pxc_strict_mode"),
            ({"pxc_strict_mode": "PERMISSIVE"}, ("wsrep_replicate_myisam",), "wsrep_replicate_myisam"),
            ({"pxc_strict_mode": "DISABLED", "wsrep_replicate_myisam": "maybe"}, (), "wsrep_replicate_myisam"),
        ):
            res = check("pxc-8.4", change=change, drop=drop, tables=[table("MyISAM", "t1")])
            self.assertEqual([], by_id(res["findings"], "non_innodb_tables"), (change, drop))
            note = by_id(res["notes"], "non_innodb_tables")
            self.assertEqual(1, len(note), (change, drop))
            self.assertEqual(expected_setting, note[0]["setting"])

    def test_memory_never_replicates_under_mariadb_and_pxc_permissive_or_disabled(self):
        for name in MARIADB_SETS:
            hit = by_id(findings(name, tables=[table("MEMORY", "t1")]), "non_innodb_tables")
            self.assertEqual(1, len(hit), name)
            self.assertEqual("problem", hit[0]["status"])
        for name in PXC_SETS:
            for mode in ("PERMISSIVE", "DISABLED"):
                hit = by_id(findings(name, {"pxc_strict_mode": mode},
                                     tables=[table("MEMORY", "t1")]), "non_innodb_tables")
                self.assertEqual(1, len(hit), (name, mode))
                self.assertEqual("problem", hit[0]["status"])
                self.assertIn("never replicate", hit[0]["text"])

    def test_innodb_only_is_quiet(self):
        res = check("mariadb-11.8", tables=[table("InnoDB", "t1")])
        self.assertEqual([], by_id(res["findings"], "non_innodb_tables"))
        self.assertEqual([], by_id(res["notes"], "non_innodb_tables"))

    def test_names_are_capped_at_ten_with_the_count(self):
        tables = [table("MEMORY", "t%d" % n) for n in range(12)]
        hit = by_id(findings("mariadb-11.8", tables=tables), "non_innodb_tables")
        self.assertIn("12 tables", hit[0]["text"])
        self.assertIn("and 2 more", hit[0]["text"])
        self.assertNotIn("t10", hit[0]["text"])

    def test_mixed_groups_report_problem_and_both_groups(self):
        tables = [table("MyISAM", "m1"), table("MEMORY", "x1")]
        hit = by_id(findings("mariadb-11.8", {"wsrep_mode": "REPLICATE_MYISAM"}, tables=tables),
                    "non_innodb_tables")
        self.assertEqual("problem", hit[0]["status"])
        self.assertIn("app.x1", hit[0]["text"])
        self.assertIn("app.m1", hit[0]["text"])


class NoPrimaryKeyTest(unittest.TestCase):
    def test_mariadb_certify_on_watches_with_fallback_wording(self):
        for name in MARIADB_SETS:
            hit = by_id(findings(name, tables=[table("InnoDB", "t1", pk=False)]),
                        "no_primary_key_certify")
            self.assertEqual(1, len(hit), name)
            self.assertEqual("watch", hit[0]["status"])
            self.assertIn("falls back", hit[0]["text"])
            self.assertIn("no suitable key", hit[0]["text"])
            self.assertIn("hash of the whole row", hit[0]["text"])

    def test_mariadb_certify_off_is_a_problem_naming_error_1213(self):
        for name in MARIADB_SETS:
            hit = by_id(findings(name, {"wsrep_certify_nonPK": "OFF"},
                                 tables=[table("InnoDB", "t1", pk=False)]),
                        "no_primary_key_certify")
            self.assertEqual(1, len(hit), name)
            self.assertEqual("problem", hit[0]["status"])
            self.assertIn("1213", hit[0]["text"])

    def test_pxc_enforcing_and_master_reject_dml_when_no_promotable_unique_key(self):
        for name in PXC_SETS:
            for mode in ("ENFORCING", "MASTER"):
                hit = by_id(findings(name, {"pxc_strict_mode": mode, "wsrep_certify_nonPK": "ON"},
                                     tables=[table("InnoDB", "t1", pk=False,
                                                   has_promotable_unique_key=False)]),
                            "no_primary_key_certify")
                self.assertEqual(1, len(hit), (name, mode))
                self.assertEqual("problem", hit[0]["status"])
                self.assertEqual("pxc_strict_mode", hit[0]["setting"])
                self.assertIn("before certification", hit[0]["text"])
                self.assertNotIn("hash of the whole row", hit[0]["text"])

    def test_pxc_promotable_unique_key_true_is_not_rejected(self):
        for name in PXC_SETS:
            for mode in ("ENFORCING", "MASTER", "PERMISSIVE", "DISABLED"):
                for certify in ("ON", "OFF"):
                    res = check(name, {"pxc_strict_mode": mode, "wsrep_certify_nonPK": certify},
                                tables=[table("InnoDB", "u1", pk=False,
                                              has_promotable_unique_key=True)])
                    self.assertEqual([], by_id(res["findings"], "no_primary_key_certify"),
                                     (name, mode, certify))
                    note = by_id(res["notes"], "no_primary_key_certify")
                    self.assertEqual(1, len(note), (name, mode, certify))
                    self.assertIn("promotes", note[0]["text"].lower())
                    self.assertIn("app.u1", note[0]["text"])

    def test_pxc_missing_or_invalid_promotable_unique_key_reports_unknown(self):
        for name in PXC_SETS:
            for mode in ("ENFORCING", "MASTER", "PERMISSIVE", "DISABLED"):
                for tbl in (
                    table("InnoDB", "t1", pk=False),
                    table("InnoDB", "t1", pk=False, has_promotable_unique_key=None),
                    table("InnoDB", "t1", pk=False, has_promotable_unique_key="yes"),
                    table("InnoDB", "t1", pk=False, has_promotable_unique_key=1),
                ):
                    res = check(name, {"pxc_strict_mode": mode, "wsrep_certify_nonPK": "OFF"},
                                tables=[tbl])
                    self.assertEqual([], by_id(res["findings"], "no_primary_key_certify"),
                                     (name, mode, tbl))
                    note = by_id(res["notes"], "no_primary_key_certify")
                    self.assertEqual(1, len(note), (name, mode, tbl))
                    self.assertIn("unknown", note[0]["text"].lower())
                    self.assertIn("unique", note[0]["text"].lower())

    def test_pxc_mixed_promotable_unique_key_tables_are_judged_per_table(self):
        tables = [
            table("InnoDB", "no_key", pk=False, has_promotable_unique_key=False),
            table("InnoDB", "promoted", pk=False, has_promotable_unique_key=True),
            table("InnoDB", "unknown_meta", pk=False),
        ]
        res = check("pxc-8.4", {"pxc_strict_mode": "ENFORCING"}, tables=tables)
        hit = by_id(res["findings"], "no_primary_key_certify")
        self.assertEqual(1, len(hit))
        self.assertIn("app.no_key", hit[0]["text"])
        self.assertNotIn("app.promoted", hit[0]["text"])
        self.assertNotIn("app.unknown_meta", hit[0]["text"])
        pk_notes = by_id(res["notes"], "no_primary_key_certify")
        self.assertEqual(2, len(pk_notes))
        self.assertTrue(any("app.promoted" in n["text"] for n in pk_notes))
        self.assertTrue(any("app.unknown_meta" in n["text"] and "unknown" in n["text"].lower()
                            for n in pk_notes))

    def test_pxc_permissive_and_disabled_follow_certify_nonpk(self):
        for name in PXC_SETS:
            for mode in ("PERMISSIVE", "DISABLED"):
                on = by_id(findings(name, {"pxc_strict_mode": mode, "wsrep_certify_nonPK": "ON"},
                                    tables=[table("InnoDB", "t1", pk=False,
                                                  has_promotable_unique_key=False)]),
                           "no_primary_key_certify")
                self.assertEqual(1, len(on), (name, mode))
                self.assertEqual("watch", on[0]["status"])
                self.assertIn(mode, on[0]["text"])
                self.assertIn("falls back", on[0]["text"])

                off = by_id(findings(name, {"pxc_strict_mode": mode, "wsrep_certify_nonPK": "OFF"},
                                     tables=[table("InnoDB", "t1", pk=False,
                                                   has_promotable_unique_key=False)]),
                            "no_primary_key_certify")
                self.assertEqual(1, len(off), (name, mode))
                self.assertEqual("problem", off[0]["status"])
                self.assertIn("1213", off[0]["text"])

    def test_mariadb_wsrep_off_qualifies_no_primary_key_finding(self):
        off = by_id(findings("mariadb-11.8", {"wsrep_on": "OFF", "wsrep_certify_nonPK": "OFF"},
                             tables=[table("InnoDB", "t1", pk=False)],
                             status={"wsrep_connected": "ON"}),
                    "no_primary_key_certify")
        self.assertEqual(1, len(off))
        self.assertEqual("problem", off[0]["status"])
        self.assertIn("wsrep_on", off[0]["text"])
        self.assertIn("locally", off[0]["text"].lower())

        on = by_id(findings("mariadb-11.8", {"wsrep_on": "OFF", "wsrep_certify_nonPK": "ON"},
                            tables=[table("InnoDB", "t1", pk=False)],
                            status={"wsrep_connected": "ON"}),
                   "no_primary_key_certify")
        self.assertEqual(1, len(on))
        self.assertEqual("watch", on[0]["status"])
        self.assertIn("wsrep_on", on[0]["text"])
        self.assertIn("locally", on[0]["text"].lower())
        self.assertNotIn("ON, with wsrep_certify_nonPK", on[0]["text"])

    def test_absent_or_malformed_certify_or_strict_mode_withholds(self):
        for name, change, drop, setting in (
            ("mariadb-11.8", {}, ("wsrep_certify_nonPK",), "wsrep_certify_nonPK"),
            ("mariadb-11.8", {"wsrep_certify_nonPK": "invalid"}, (), "wsrep_certify_nonPK"),
            ("pxc-8.0", {"pxc_strict_mode": "PERMISSIVE"}, ("wsrep_certify_nonPK",), "wsrep_certify_nonPK"),
            ("pxc-8.4", {"pxc_strict_mode": "DISABLED", "wsrep_certify_nonPK": ""}, (), "wsrep_certify_nonPK"),
            ("pxc-8.4", {}, ("pxc_strict_mode",), "pxc_strict_mode"),
            ("pxc-8.0", {"pxc_strict_mode": "BOGUS"}, (), "pxc_strict_mode"),
        ):
            res = check(name, change=change, drop=drop,
                        tables=[table("InnoDB", "t1", pk=False, has_promotable_unique_key=False)])
            self.assertEqual([], by_id(res["findings"], "no_primary_key_certify"), (name, change, drop))
            note = by_id(res["notes"], "no_primary_key_certify")
            self.assertEqual(1, len(note), (name, change, drop))
            self.assertEqual(setting, note[0]["setting"])

    def test_tables_with_a_primary_key_are_quiet(self):
        res = check("pxc-8.4", tables=[table("InnoDB", "t1")])
        self.assertEqual([], by_id(res["findings"], "no_primary_key_certify"))
        self.assertEqual([], by_id(res["notes"], "no_primary_key_certify"))

    def test_names_are_capped_at_ten(self):
        tables = [table("InnoDB", "t%d" % n, pk=False) for n in range(11)]
        hit = by_id(findings("mariadb-10.11", tables=tables), "no_primary_key_certify")
        self.assertIn("11 InnoDB tables", hit[0]["text"])
        self.assertIn("and 1 more", hit[0]["text"])

    def test_myisam_without_a_key_is_not_listed_here(self):
        res = check("mariadb-11.8", tables=[table("MyISAM", "t1", pk=False)])
        self.assertEqual([], by_id(res["findings"], "no_primary_key_certify"))
        self.assertEqual([], by_id(res["notes"], "no_primary_key_certify"))

    def test_no_tables_argument_skips_the_table_rules(self):
        for name in SETS:
            res = check(name)
            self.assertEqual([], by_id(res["findings"], "non_innodb_tables"), name)
            self.assertEqual([], by_id(res["findings"], "no_primary_key_certify"), name)
            self.assertEqual([], by_id(res["notes"], "non_innodb_tables"), name)
            self.assertEqual([], by_id(res["notes"], "no_primary_key_certify"), name)


class RequiredPrimaryKeyTest(unittest.TestCase):
    def test_missing_flag_is_a_note_on_mariadb(self):
        for name in MARIADB_SETS:
            res = check(name)
            self.assertEqual([], by_id(res["findings"], "wsrep_mode_required_pk"), name)
            hit = by_id(res["notes"], "wsrep_mode_required_pk")
            self.assertEqual(1, len(hit), name)
            self.assertEqual("wsrep_mode", hit[0]["setting"])
            self.assertIn("REQUIRED_PRIMARY_KEY", hit[0]["text"])

    def test_present_flag_is_quiet_including_whitespace(self):
        for name in MARIADB_SETS:
            for raw in ("REQUIRED_PRIMARY_KEY", "REPLICATE_MYISAM, REQUIRED_PRIMARY_KEY "):
                res = check(name, {"wsrep_mode": raw})
                self.assertEqual([], by_id(res["findings"], "wsrep_mode_required_pk"), (name, raw))
                self.assertEqual([], by_id(res["notes"], "wsrep_mode_required_pk"), (name, raw))

    def test_555_prefix_versions_are_parsed_correctly(self):
        engine, product, _, variables = SETS["mariadb-10.11"]
        res_1011 = galera_checks.config_findings(
            engine, product, "5.5.5-10.11.13-MariaDB-ubu2204", variables)
        self.assertEqual(1, len(by_id(res_1011["notes"], "wsrep_mode_required_pk")))

        res_105 = galera_checks.config_findings(
            engine, product, "5.5.5-10.5.27-MariaDB", variables)
        self.assertEqual([], by_id(res_105["notes"], "wsrep_mode_required_pk"))

    def test_absent_or_malformed_wsrep_mode_does_not_claim_flag_missing(self):
        for res in (
            check("mariadb-11.8", drop=("wsrep_mode",)),
            check("mariadb-11.8", {"wsrep_mode": "INVALID_FLAG"}),
        ):
            self.assertEqual([], by_id(res["findings"], "wsrep_mode_required_pk"))
            note = by_id(res["notes"], "wsrep_mode_required_pk")
            self.assertEqual(1, len(note))
            self.assertIn("could not be checked", note[0]["text"])
            self.assertNotIn("still allowed", note[0]["text"])

    def test_pxc_never_reports_it(self):
        for name in PXC_SETS:
            res = check(name)
            self.assertEqual([], by_id(res["findings"], "wsrep_mode_required_pk"), name)
            self.assertEqual([], by_id(res["notes"], "wsrep_mode_required_pk"), name)

    def test_mariadb_before_10_6_is_quiet(self):
        engine, product, _, variables = SETS["mariadb-10.11"]
        res = galera_checks.config_findings(engine, product, "10.5.27-MariaDB", variables)
        self.assertEqual([], by_id(res["findings"], "wsrep_mode_required_pk"))
        self.assertEqual([], by_id(res["notes"], "wsrep_mode_required_pk"))


class AutoincLockModeTest(unittest.TestCase):
    def test_mariadb_mode_not_2_with_one_applier_is_a_note(self):
        for name in MARIADB_SETS:
            res = check(name, {"innodb_autoinc_lock_mode": "0", "wsrep_slave_threads": "1"})
            self.assertEqual([], by_id(res["findings"], "autoinc_lock_mode"), name)
            hit = by_id(res["notes"], "autoinc_lock_mode")
            self.assertEqual(1, len(hit), name)
            self.assertEqual("innodb_autoinc_lock_mode", hit[0]["setting"])
            self.assertIn("restart", hit[0]["text"])

    def test_mariadb_mode_2_is_quiet(self):
        for name in MARIADB_SETS:
            res = check(name, {"innodb_autoinc_lock_mode": "2"})
            self.assertEqual([], by_id(res["findings"], "autoinc_lock_mode"), name)
            self.assertEqual([], by_id(res["notes"], "autoinc_lock_mode"), name)

    def test_mariadb_runtime_raised_appliers_with_mode_not_2_is_a_problem(self):
        for name in MARIADB_SETS:
            hit = by_id(findings(name, {"innodb_autoinc_lock_mode": "1", "wsrep_slave_threads": "4"}),
                        "autoinc_lock_mode")
            self.assertEqual(1, len(hit), name)
            self.assertEqual("problem", hit[0]["status"])
            self.assertIn("runtime", hit[0]["text"])
            self.assertIn("restart", hit[0]["text"])

    def test_pxc_single_applier_permissive_watches_and_disabled_is_a_note(self):
        for name in PXC_SETS:
            perm = check(name, {"innodb_autoinc_lock_mode": "1", "pxc_strict_mode": "PERMISSIVE",
                                "wsrep_applier_threads": "1"})
            hit = by_id(perm["findings"], "autoinc_lock_mode")
            self.assertEqual(1, len(hit), name)
            self.assertEqual("watch", hit[0]["status"])

            dis = check(name, {"innodb_autoinc_lock_mode": "1", "pxc_strict_mode": "DISABLED",
                               "wsrep_applier_threads": "1"})
            self.assertEqual([], by_id(dis["findings"], "autoinc_lock_mode"), name)
            note = by_id(dis["notes"], "autoinc_lock_mode")
            self.assertEqual(1, len(note), name)
            self.assertIn("DISABLED", note[0]["text"])

    def test_pxc_multiple_appliers_with_mode_not_2_is_problem_in_disabled_and_permissive(self):
        for name in PXC_SETS:
            for lock_mode in ("0", "1"):
                for strict in ("DISABLED", "PERMISSIVE"):
                    res = check(name, {"innodb_autoinc_lock_mode": lock_mode,
                                       "pxc_strict_mode": strict,
                                       "wsrep_applier_threads": "4"})
                    hit = by_id(res["findings"], "autoinc_lock_mode")
                    self.assertEqual(1, len(hit), (name, lock_mode, strict))
                    self.assertEqual("problem", hit[0]["status"], (name, lock_mode, strict))
                    self.assertEqual("innodb_autoinc_lock_mode", hit[0]["setting"])
                    self.assertIn("wsrep_applier_threads", hit[0]["text"])
                    self.assertIn("deadlock", hit[0]["text"].lower())
                    self.assertIn("restart", hit[0]["text"].lower())

        # Deprecated alias wsrep_slave_threads also triggers when wsrep_applier_threads is absent.
        res_alias = check("pxc-8.4", {"innodb_autoinc_lock_mode": "1",
                                      "pxc_strict_mode": "DISABLED",
                                      "wsrep_slave_threads": "4"},
                          drop=("wsrep_applier_threads",))
        hit_alias = by_id(res_alias["findings"], "autoinc_lock_mode")
        self.assertEqual(1, len(hit_alias))
        self.assertEqual("problem", hit_alias[0]["status"])
        self.assertIn("wsrep_slave_threads", hit_alias[0]["text"])

        # Even if pxc_strict_mode is unreadable, >1 applier with mode != 2 is still a problem.
        res_unreadable = check("pxc-8.4", {"innodb_autoinc_lock_mode": "1",
                                           "wsrep_applier_threads": "4"},
                               drop=("pxc_strict_mode",))
        hit_unreadable = by_id(res_unreadable["findings"], "autoinc_lock_mode")
        self.assertEqual(1, len(hit_unreadable))
        self.assertEqual("problem", hit_unreadable[0]["status"])

    def test_pxc_unreadable_applier_threads_with_mode_not_2_notes_parallel_uncertainty(self):
        dis = check("pxc-8.4", {"innodb_autoinc_lock_mode": "1", "pxc_strict_mode": "DISABLED"},
                    drop=("wsrep_applier_threads", "wsrep_slave_threads"))
        self.assertEqual([], by_id(dis["findings"], "autoinc_lock_mode"))
        dis_note = by_id(dis["notes"], "autoinc_lock_mode")
        self.assertEqual(1, len(dis_note))
        self.assertEqual("wsrep_applier_threads", dis_note[0]["setting"])

        perm = check("pxc-8.4", {"innodb_autoinc_lock_mode": "1", "pxc_strict_mode": "PERMISSIVE"},
                     drop=("wsrep_applier_threads", "wsrep_slave_threads"))
        perm_hit = by_id(perm["findings"], "autoinc_lock_mode")
        self.assertEqual(1, len(perm_hit))
        self.assertEqual("watch", perm_hit[0]["status"])
        perm_note = by_id(perm["notes"], "autoinc_lock_mode")
        self.assertEqual(1, len(perm_note))
        self.assertEqual("wsrep_applier_threads", perm_note[0]["setting"])

    def test_pxc_runtime_switch_to_enforcing_or_master_with_mode_not_2_is_a_problem(self):
        for name in PXC_SETS:
            for mode in ("ENFORCING", "MASTER"):
                hit = by_id(findings(name, {"innodb_autoinc_lock_mode": "0",
                                            "pxc_strict_mode": mode}), "autoinc_lock_mode")
                self.assertEqual(1, len(hit), (name, mode))
                self.assertEqual("problem", hit[0]["status"])
                self.assertIn("runtime", hit[0]["text"])
                self.assertIn("restart", hit[0]["text"])

    def test_absent_or_malformed_autoinc_or_dependent_settings_emit_notes(self):
        for name, change, drop, setting in (
            ("mariadb-11.8", {}, (), "innodb_autoinc_lock_mode"),
            ("mariadb-11.8", {"innodb_autoinc_lock_mode": "9"}, (), "innodb_autoinc_lock_mode"),
            ("mariadb-11.8", {"innodb_autoinc_lock_mode": "1"}, ("wsrep_slave_threads",), "wsrep_slave_threads"),
            ("mariadb-11.8", {"innodb_autoinc_lock_mode": "1", "wsrep_slave_threads": ""}, (), "wsrep_slave_threads"),
            ("pxc-8.4", {"innodb_autoinc_lock_mode": "1", "wsrep_applier_threads": "1"}, ("pxc_strict_mode",), "pxc_strict_mode"),
            ("pxc-8.4", {"innodb_autoinc_lock_mode": "1", "wsrep_applier_threads": "1", "pxc_strict_mode": "BAD"}, (), "pxc_strict_mode"),
        ):
            res = check(name, change=change, drop=drop)
            self.assertEqual([], by_id(res["findings"], "autoinc_lock_mode"), (name, change, drop))
            note = by_id(res["notes"], "autoinc_lock_mode")
            self.assertEqual(1, len(note), (name, change, drop))
            self.assertEqual(setting, note[0]["setting"])

    def test_non_pxc_mysql_galera_judges_autoinc_with_appliers(self):
        variables = dict(_mysql_galera_variables(), innodb_autoinc_lock_mode="1", wsrep_slave_threads="4")
        res = galera_checks.config_findings("mysql", MYSQL_GALERA, "8.0.39", variables)
        hit = by_id(res["findings"], "autoinc_lock_mode")
        self.assertEqual(1, len(hit))
        self.assertEqual("problem", hit[0]["status"])

        variables["wsrep_slave_threads"] = "1"
        res = galera_checks.config_findings("mysql", MYSQL_GALERA, "8.0.39", variables)
        self.assertEqual([], by_id(res["findings"], "autoinc_lock_mode"))
        self.assertEqual(1, len(by_id(res["notes"], "autoinc_lock_mode")))


class BinlogFormatTest(unittest.TestCase):
    def test_row_is_quiet(self):
        for name in SETS:
            res = check(name, {"binlog_format": "ROW"})
            self.assertEqual([], by_id(res["findings"], "binlog_format"), name)
            self.assertEqual([], by_id(res["notes"], "binlog_format"), name)

    def test_statement_and_mixed_are_problems(self):
        for name in SETS:
            for fmt in ("STATEMENT", "MIXED"):
                hit = by_id(findings(name, {"binlog_format": fmt}), "binlog_format")
                self.assertEqual(1, len(hit), (name, fmt))
                self.assertEqual("problem", hit[0]["status"])
                self.assertEqual("binlog_format", hit[0]["setting"])
                self.assertIn(fmt, hit[0]["text"])
                self.assertIn("wsrep_on OFF", hit[0]["text"])

    def test_absent_and_malformed_binlog_format_emit_notes(self):
        absent = check("mariadb-11.8")
        self.assertEqual([], by_id(absent["findings"], "binlog_format"))
        note = by_id(absent["notes"], "binlog_format")
        self.assertEqual(1, len(note))
        self.assertIn("not reported", note[0]["text"])

        bad = check("pxc-8.4", {"binlog_format": "INVALID"})
        self.assertEqual([], by_id(bad["findings"], "binlog_format"))
        note = by_id(bad["notes"], "binlog_format")
        self.assertEqual(1, len(note))
        self.assertIn("invalid", note[0]["text"])


class ApplierThreadsTest(unittest.TestCase):
    def test_mariadb_reports_wsrep_slave_threads_as_note(self):
        for name in MARIADB_SETS:
            res = check(name)
            self.assertEqual([], by_id(res["findings"], "applier_threads"), name)
            hit = by_id(res["notes"], "applier_threads")
            self.assertEqual(1, len(hit), name)
            self.assertEqual("wsrep_slave_threads", hit[0]["setting"])
            self.assertIn("1", hit[0]["text"])

    def test_pxc_reports_wsrep_applier_threads_as_note(self):
        for name in PXC_SETS:
            res = check(name)
            self.assertEqual([], by_id(res["findings"], "applier_threads"), name)
            hit = by_id(res["notes"], "applier_threads")
            self.assertEqual(1, len(hit), name)
            self.assertEqual("wsrep_applier_threads", hit[0]["setting"])
            self.assertIn("2", hit[0]["text"])
            self.assertIn("deprecated alias", hit[0]["text"])

    def test_empty_malformed_and_missing_applier_threads_do_not_emit_blank_count(self):
        for raw, word in (("", "empty"), ("   ", "empty"), ("0", "invalid"), ("abc", "invalid")):
            res = check("mariadb-11.8", {"wsrep_slave_threads": raw})
            self.assertEqual([], by_id(res["findings"], "applier_threads"), raw)
            note = by_id(res["notes"], "applier_threads")
            self.assertEqual(1, len(note), raw)
            self.assertIn(word, note[0]["text"])
            self.assertNotIn("set to .", note[0]["text"])

        absent = check("mariadb-11.8", drop=("wsrep_slave_threads",))
        self.assertEqual([], by_id(absent["findings"], "applier_threads"))
        note = by_id(absent["notes"], "applier_threads")
        self.assertEqual(1, len(note))
        self.assertIn("not reported", note[0]["text"])


if __name__ == "__main__":
    unittest.main()
