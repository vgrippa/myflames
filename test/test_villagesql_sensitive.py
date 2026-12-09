import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from _reviewed_replay import answer_evidence, evidence_options, guarded_packets  # noqa: E402
from myflames import (  # noqa: E402
    config_review,
    connector,
    dbops,
    extensions,
    param_compare,
    parameters,
    perf_common,
    report,
    server_info,
    topology_change,
    ui,
    variables,
    workspace_store,
)
from test_param_compare import item as compare_item, snapshot as compare_snapshot, validate as validate_schema  # noqa: E402


class _StubConn(object):
    def __init__(self, handler, options=None, identity=None):
        self._handler = handler
        self.options = dict(options or {"host": "127.0.0.1", "port": 3306, "user": "root"})
        self.engine = "mysql"
        self.password = None
        self._identity = dict(identity or {
            "server_uuid": "11111111-2222-3333-4444-555555555555",
            "version": "8.4.11-villagesql-0.0.9-dev",
            "version_comment": "Source distribution",
            "hostname": "vsql-node",
            "port": "3306",
            "server_id": "1",
        })

    @evidence_options
    def run(self, sql, extra_flags=None, timeout=None):
        answered = answer_evidence(sql, extra_flags, timeout, self._handler, self._identity)
        if answered is not None:
            return answered
        return self._handler(sql, extra_flags, timeout)

    def run_write(self, sql, **kwargs):
        if sql.startswith("DELIMITER "):
            packets = guarded_packets(sql)
            sql = "\n".join(stmt for _, stmt, _ in packets)
        return self._handler(sql, **kwargs)


def _vsql_global_header_rows(extra_rows=()):
    rows = [
        ("hostname", "vsql-node"),
        ("persisted_globals_load", "ON"),
        ("port", "3306"),
        ("server_uuid", "11111111-2222-3333-4444-555555555555"),
        ("version", "8.4.11-villagesql-0.0.9-dev"),
        ("version_comment", "Source distribution"),
        ("version_compile_os", "Linux"),
        ("villagesql_server_version", "mysql-8.4_0.0.9-dev"),
    ]
    rows.extend(extra_rows)
    return "\n".join("\t".join(str(cell) for cell in r) for r in rows) + "\n"


class VillageSqlSensitiveCatalogTests(unittest.TestCase):
    def test_villagesql_sensitive_catalog_and_dbops(self):
        self.assertTrue(hasattr(server_info, "VILLAGESQL_SENSITIVE_VARIABLES"))
        self.assertEqual(
            server_info.VILLAGESQL_SENSITIVE_VARIABLES,
            frozenset(("vsql_rest.jwt_secret", "vsql_sys_var_sensitive_test.api_token")),
        )
        for name in server_info.VILLAGESQL_SENSITIVE_VARIABLES:
            self.assertIn(name, dbops._SECRET_VARIABLES)
            self.assertTrue(dbops.sensitive(name))
            self.assertTrue(dbops.sensitive(name.upper()))
            redacted = dbops.redact("SET GLOBAL `%s` = 'tok_live_987'" % name.replace(".", "`.`"))
            self.assertNotIn("tok_live_987", redacted)
            self.assertIn("[redacted]", redacted)

    def test_audit_export_and_history_redact_villagesql_sensitive_variables(self):
        secret = "vsql_audit_secret_7741"
        sql = "SET GLOBAL vsql_sys_var_sensitive_test.api_token = '%s'" % secret
        with tempfile.TemporaryDirectory() as tmp:
            store = workspace_store.WorkspaceStore(Path(tmp) / "ws.db")
            trail = dbops.AuditTrail(store, "variable_set_global", "ui",
                                     connection={"host": "127.0.0.1", "port": 3306, "user": "root"})
            trail.outcome([sql], "refused", "invalid", "Refused")
            store.history_add({"at": "2026-12-08T00:00:00Z", "tab_id": "t1", "connection": {},
                               "engine": "mysql", "sql": sql, "status": "ok"}, 50, 1024 * 1024)
            store.saved_query_save({"schema_version": "saved-query-1.0", "name": "Rotate",
                                    "folder": "", "sql": sql, "note": "", "database": None}, 50, 1024 * 1024)
            for fmt in ("csv", "json"):
                exported = dbops.audit_export(store, fmt=fmt)["content"]
                self.assertNotIn(secret, exported)
                self.assertIn("[redacted]", exported)
            self.assertNotIn(secret, json.dumps(store.history_list()))
            self.assertNotIn(secret, json.dumps(store.saved_query_list()))


class VariablesSensitiveDetectionTests(unittest.TestCase):
    def test_read_variable_detects_missing_sensitive_variables_observer(self):
        def handler(sql, extra_flags=None, timeout=None):
            if "SHOW GLOBAL VARIABLES" in sql:
                return _vsql_global_header_rows() + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                return "myflames:info\nmyflames:persisted\n"
            if "SELECT @@`custom_ext`.`api_token`" in sql:
                raise connector.ConnectorError(
                    "ERROR 1227 (42000): Access denied; you need (at least one of) "
                    "the SENSITIVE_VARIABLES_OBSERVER privilege(s) for this operation")
            raise AssertionError("Unexpected SQL: " + sql)

        desc = variables.read_variable(_StubConn(handler), "custom_ext.api_token")
        self.assertTrue(desc["sensitive"])
        self.assertTrue(desc["exists"])
        self.assertIsNone(desc["global_value"])
        self.assertFalse(desc["persisted"]["read"])
        self.assertTrue(any("SENSITIVE_VARIABLES_OBSERVER" in n for n in desc["notes"]))
        for mode in variables.MODES:
            self.assertFalse(desc["modes"][mode]["available"], mode)
            self.assertIn("SENSITIVE_VARIABLES_OBSERVER", desc["modes"][mode]["reason"])

    def test_read_variable_unknown_1193_stays_missing_and_not_sensitive(self):
        def handler(sql, extra_flags=None, timeout=None):
            if "SHOW GLOBAL VARIABLES" in sql:
                return _vsql_global_header_rows() + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                return "myflames:info\nmyflames:persisted\n"
            if "SELECT @@`no_such`.`var`" in sql:
                raise connector.ConnectorError("ERROR 1193 (HY000): Unknown system variable 'no_such.var'")
            raise AssertionError("Unexpected SQL: " + sql)

        desc = variables.read_variable(_StubConn(handler), "no_such.var")
        self.assertFalse(desc["sensitive"])
        self.assertFalse(desc["exists"])

    def test_read_variable_call2_observer_error_marks_sensitive(self):
        def handler(sql, extra_flags=None, timeout=None):
            if "SHOW GLOBAL VARIABLES" in sql:
                return _vsql_global_header_rows() + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                raise connector.ConnectorError(
                    "ERROR 1227 (42000): Access denied; you need (at least one of) "
                    "the SENSITIVE_VARIABLES_OBSERVER privilege(s) for this operation")
            raise AssertionError("Unexpected SQL: " + sql)

        desc = variables.read_variable(_StubConn(handler), "custom_ext.api_token")
        self.assertTrue(desc["sensitive"])
        self.assertTrue(desc["exists"])
        for mode in variables.MODES:
            self.assertFalse(desc["modes"][mode]["available"])

    def test_inventory_sensitive_flows_through_read_plan_apply_audit_and_ui(self):
        old_secret = "inv-before-secret-111"
        new_secret = "inv-after-secret-222"
        name = "vsql_sys_var_sensitive_test.api_token"
        state = {"val": old_secret}

        def handler(sql, extra_flags=None, timeout=None):
            if ("SET GLOBAL %s" % name) in sql and "myflames:after" in sql:
                state["val"] = new_secret
                return ("myflames:after\n0\t%s\nmyflames:persisted\nmyflames:source\n"
                        % new_secret.encode("utf-8").hex())
            if ("SET GLOBAL %s" % name) in sql:
                state["val"] = new_secret
                return ""
            if "SHOW GLOBAL VARIABLES" in sql:
                return _vsql_global_header_rows([(name, state["val"])]) + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                return "myflames:info\nDYNAMIC\t\t\t\t\t\t\nmyflames:persisted\n"
            if "SHOW GRANTS" in sql:
                return "GRANT SYSTEM_VARIABLES_ADMIN, SENSITIVE_VARIABLES_OBSERVER ON *.* TO `root`@`localhost`\n"
            raise AssertionError("Unexpected SQL: " + sql)

        conn = _StubConn(handler)
        desc = variables.read_variable(conn, name)
        self.assertTrue(desc["sensitive"])
        self.assertEqual(desc["global_value"], "[redacted]")
        self.assertIn("value_bindings", desc)
        self.assertNotIn(old_secret, json.dumps(desc))

        refused_marker = variables.build_plan(desc, "[redacted]", "global")
        self.assertEqual(refused_marker["status"], "refused")
        self.assertEqual(refused_marker["problems"][0]["code"], "redacted_value")

        plan = variables.plan_change(conn, name, new_secret, "global", grants=True)
        self.assertEqual(plan["status"], "ready")
        self.assertIn("value_bindings", plan["expect"])

        with tempfile.TemporaryDirectory() as tmp:
            store = workspace_store.WorkspaceStore(Path(tmp) / "ws.db")
            ws = type("WS", (), {"store": store})()
            with mock.patch.object(ui, "_group_guarded_connection", return_value=mock.MagicMock(__enter__=lambda s: conn, __exit__=lambda s, *a: False)), \
                    mock.patch.object(ui, "_variable_policy", return_value=({"type": "development", "read_only": False}, {"action": "allow", "tone": "ok", "title": "", "text": "", "connection_type": "development", "read_only": False})):
                sess_rest = ui._variable_plan(
                    {"name": "vsql_rest.jwt_secret", "mode": "session", "value": new_secret,
                     "connection": {"host": "127.0.0.1", "port": 3306, "user": "root"}},
                    ws,
                )
                sess_cat = ui._variable_plan(
                    {"name": name, "mode": "session", "value": new_secret,
                     "connection": {"host": "127.0.0.1", "port": 3306, "user": "root"}},
                    ws,
                )
                global_inv = ui._variable_plan(
                    {"name": name, "mode": "global", "value": new_secret,
                     "connection": {"host": "127.0.0.1", "port": 3306, "user": "root"}},
                    ws,
                )
            for p in (sess_rest, sess_cat):
                self.assertEqual(p["status"], "refused")
                self.assertTrue(p["sensitive"])
                self.assertIsNone(p["statement"])
                self.assertIsNone(p["expect"])

            self.assertEqual(global_inv["status"], "ready")
            self.assertIn("review_token", global_inv["expect"])
            with mock.patch.object(ui, "_group_guarded_connection", return_value=mock.MagicMock(__enter__=lambda s: conn, __exit__=lambda s, *a: False)), \
                    mock.patch.object(ui, "_variable_policy", return_value=({"type": "development", "read_only": False}, {"action": "allow", "tone": "ok", "title": "", "text": "", "connection_type": "development", "read_only": False})):
                ui_refused = ui._variable_apply(
                    {"name": name, "mode": "global", "value": new_secret,
                     "confirmed": True,
                     "expect": dict(global_inv["expect"], review_token="wrong-token"),
                     "connection": {"host": "127.0.0.1", "port": 3306, "user": "root"}},
                    ws,
                )
            self.assertEqual(ui_refused["status"], "refused")
            self.assertNotIn(new_secret, json.dumps(ui_refused))
            self.assertNotIn(new_secret, json.dumps(store.audit_records()))

            audit = dbops.AuditTrail(store, "variable_set_global", "ui",
                                     connection={"host": "127.0.0.1", "port": 3306, "user": "root"})
            result = variables.apply_change(conn, plan, plan["expect"],
                                            {"action": "allow", "mode": "allow"},
                                            confirmed=True, audit=audit)
            self.assertEqual(result["status"], "changed")
            encoded_res = json.dumps(result)
            self.assertNotIn(old_secret, encoded_res)
            self.assertNotIn(new_secret, encoded_res)
            self.assertNotIn(old_secret, json.dumps(store.audit_records()))
            self.assertNotIn(new_secret, json.dumps(store.audit_records()))
            self.assertNotIn(new_secret, dbops.audit_export(store, fmt="json")["content"])


class ParametersAndCompareSensitiveTests(unittest.TestCase):
    def test_parameters_inventory_and_explicit_sensitive_names(self):
        res = parameters.compute_parameters(
            "mysql",
            (8, 4, 11),
            rows=[
                ("vsql_rest.jwt_secret", "jwt-raw-008"),
                ("vsql_sys_var_sensitive_test.api_token", "tok-raw-009"),
                ("custom_ext.from_arg", "custom-arg-val"),
                ("custom_ext.plain_two_col", "plain-observer-val"),
            ],
            info_rows=[],
            metadata_rows=[],
            persisted_rows=[],
            flavor="villagesql",
            base="mysql",
            sensitive_names=("custom_ext.from_arg",),
        )
        by_name = {i["name"]: i for i in res["items"]}
        for n in ("vsql_rest.jwt_secret", "vsql_sys_var_sensitive_test.api_token", "custom_ext.from_arg"):
            self.assertTrue(by_name[n]["sensitive"], n)
            self.assertEqual(by_name[n]["value"], "[redacted]", n)
            self.assertFalse(by_name[n]["truncated"], n)
        self.assertFalse(by_name["custom_ext.plain_two_col"]["sensitive"])
        self.assertEqual(by_name["custom_ext.plain_two_col"]["value"], "plain-observer-val")

        def handler(sql, extra_flags=None, timeout=None):
            if sql.endswith("SHOW GLOBAL VARIABLES"):
                return "vsql_sys_var_sensitive_test.api_token\tNULL\n"
            if "performance_schema.variables_info" in sql:
                return ""
            if "performance_schema.persisted_variables" in sql:
                return ""
            if "performance_schema.global_variables" in sql:
                raise AssertionError("_resolve_nulls should not query exact values for sensitive variables: " + sql)
            raise AssertionError("Unexpected SQL: " + sql)

        server = perf_common.Server({"version": "8.4.11-villagesql-0.0.9-dev",
                                     "villagesql_server_version": "mysql-8.4_0.0.9-dev"}, {"Uptime": "10"})
        rep = parameters.read_parameters(perf_common.Reader(_StubConn(handler), variables.TAG), server, [], [])
        rep_items = {i["name"]: i for i in rep["items"]}
        self.assertTrue(rep_items["vsql_sys_var_sensitive_test.api_token"]["sensitive"])

    def test_param_compare_catalog_and_server_reported_sensitive(self):
        docs = Path(__file__).resolve().parent.parent / "docs" / "schemas"
        snap_schema = json.loads((docs / "parameter-snapshot-1.0.json").read_text())
        cmp_schema = json.loads((docs / "parameter-compare-1.0.json").read_text())

        snap_a = compare_snapshot([
            compare_item("vsql_sys_var_sensitive_test.api_token", "tok-a", "string", "def-a",
                         values=["tok-a"]),
            dict(compare_item("custom_ext.api_token", "raw-a", "string", "def-a",
                              values=["raw-a"]), sensitive=True),
        ])
        snap_b = compare_snapshot([
            compare_item("vsql_sys_var_sensitive_test.api_token", "tok-b", "string", "def-b"),
            dict(compare_item("custom_ext.api_token", "raw-b", "string", "def-b"), sensitive=True),
        ])
        val_a = param_compare.validate_snapshot(snap_a)
        val_b = param_compare.validate_snapshot(snap_b)
        validate_schema(val_a, snap_schema)
        validate_schema(val_b, snap_schema)
        for row in val_a["items"]:
            self.assertTrue(row["sensitive"])
            self.assertTrue(row["redacted"])
            self.assertEqual(row["value"], "[redacted]")
            self.assertEqual(row["default"], "[redacted]")
            self.assertIsNone(row["values"])

        cmp_report = param_compare.compare(val_a, val_b)
        validate_schema(cmp_report, cmp_schema)
        by_name = {r["name"]: r for r in cmp_report["items"]}
        for name in ("vsql_sys_var_sensitive_test.api_token", "custom_ext.api_token"):
            self.assertEqual(by_name[name]["status"], "not_compared")
            self.assertNotIn("tok-a", json.dumps(cmp_report))
            self.assertNotIn("raw-a", json.dumps(cmp_report))

        many = {r["name"]: r for r in param_compare.compare_many({"a": val_a, "b": val_b})}
        self.assertEqual(many["vsql_sys_var_sensitive_test.api_token"]["status"], "missing")
        self.assertEqual(many["custom_ext.api_token"]["status"], "missing")

        cap_cfg = {
            "engine": "mysql",
            "flavor": "villagesql",
            "server_base": "mysql",
            "server_product": "VillageSQL",
            "server_version": "8.4.11-villagesql-0.0.9-dev",
            "checks": [],
            "parameters": parameters.compute_parameters(
                "mysql",
                (8, 4, 11),
                rows=[("vsql_sys_var_sensitive_test.api_token", "cap-secret-333")],
                info_rows=[],
                persisted_rows=[],
                flavor="villagesql",
                base="mysql",
            ),
        }
        with mock.patch("myflames.config_review.config_report", return_value=cap_cfg):
            captured = param_compare.capture(_StubConn(lambda *a, **k: ""),
                                             server={"host": "127.0.0.1", "port": 3306})
        validate_schema(captured, snap_schema)
        self.assertNotIn("cap-secret-333", json.dumps(captured))
        self.assertTrue(captured["items"][0]["sensitive"])
        self.assertEqual(captured["items"][0]["value"], "[redacted]")


class ExtensionsTopologyAndReportSensitiveTests(unittest.TestCase):
    def test_extensions_report_redacts_inventory_and_explicit_sensitive(self):
        self.assertIs(extensions.sensitive, dbops.sensitive)
        self.assertFalse(hasattr(extensions, "_EXTENSION_SECRET_VARIABLES"))

        def handler(sql, extra_flags=None, timeout=None):
            if "WHERE Variable_name IN (" in sql and "performance_schema" in sql:
                return ("performance_schema\tON\nversion\t8.4.11-villagesql-0.0.9-dev\n"
                        "version_comment\tSource distribution\nvillagesql_server_version\tmysql-8.4_0.0.9-dev\n")
            if "SHOW GLOBAL STATUS WHERE Variable_name = 'Uptime'" in sql:
                return "Uptime\t100\n"
            if "INFORMATION_SCHEMA.EXTENSIONS" in sql:
                return "vsql_sys_var_sensitive_test\t0.1.0\tNULL\tNULL\tNULL\tNULL\n"
            if "INFORMATION_SCHEMA.EXTENSION_REGISTRATION" in sql:
                return ""
            if "OR Variable_name LIKE '%.%'" in sql and "VARIABLES" in sql:
                return ("vsql_sys_var_sensitive_test.api_token\text-tok-secret\n"
                        "custom_ext.arg_secret\targ-sec-secret\n")
            return ""

        rep = extensions.extensions_report(_StubConn(handler), sensitive_names=("custom_ext.arg_secret",))
        encoded = json.dumps(rep)
        for sec in ("ext-tok-secret", "arg-sec-secret"):
            self.assertNotIn(sec, encoded)
        self.assertIn("Sensitive extension variable values are redacted.", rep["notes"])
        other = {v["name"]: v["value"] for v in rep["other_variables"]}
        self.assertEqual(other["custom_ext.arg_secret"], "[redacted]")

    def test_topology_change_refuses_catalog_and_server_reported_sensitive(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = workspace_store.WorkspaceStore(Path(tmp) / "ws.db")
            p = store.save("profile", {"name": "n1", "host": "127.0.0.1", "port": 3306, "user": "root",
                                       "group": "g1", "group_generation": "gen1", "type": "development"})
            with self.assertRaisesRegex(ValueError, "Sensitive variables cannot be included"):
                topology_change.plan(store, "g1", p["id"],
                                     "vsql_sys_var_sensitive_test.api_token", "x", "global", [p["id"]])

            members = [p]
            fake_plan = {
                "schema_version": variables.PLAN_SCHEMA, "name": "custom_ext.api_token", "mode": "global",
                "engine": "mysql", "status": "ready", "statement": "SET GLOBAL custom_ext.api_token = 'x'",
                "requested": "x", "value": "x", "display": "x",
                "before": {"global": "[redacted]", "session": None, "persisted": None,
                           "persisted_state": {"state": "absent", "read": True, "present": False, "value": None},
                           "source_metadata": {}},
                "variable": {"name": "custom_ext.api_token", "sensitive": True, "type": "string",
                             "global_value": "[redacted]",
                             "server_identity": {"server_uuid": "11111111-2222-3333-4444-555555555555"}},
                "expect": {"name": "custom_ext.api_token", "mode": "global",
                           "statement": "SET GLOBAL custom_ext.api_token = 'x'", "global_value": "[redacted]",
                           "session_value": None, "persisted_value": None, "persisted_state": {},
                           "source_metadata": {}, "engine": "mysql",
                           "server_version": "8.4.11-villagesql-0.0.9-dev",
                           "server_identity": {"server_uuid": "11111111-2222-3333-4444-555555555555"},
                           "value_bindings": {}},
                "effect": {}, "caveats": [], "privileges": {}, "config_line": None,
            }
            def handler(sql, extra_flags=None, timeout=None):
                return ""

            def fake_identity(conn, member):
                member.update(engine="mysql", version="8.4.11-villagesql-0.0.9-dev")
                return ({"server_uuid": "11111111-2222-3333-4444-555555555555",
                         "version": "8.4.11-villagesql-0.0.9-dev"}, None)

            def fake_member_facts(ev, member, init):
                member.update(role="primary", channels=[])

            with mock.patch.object(topology_change, "_snapshot",
                                   return_value=(members, p, "gen1", {"type": "development", "read_only": False})), \
                    mock.patch.object(topology_change, "open_group_member",
                                      return_value=mock.MagicMock(__enter__=lambda s: (_StubConn(handler), None),
                                                                  __exit__=lambda s, *a: False)), \
                    mock.patch.object(topology_change.topology_group, "_identity", side_effect=fake_identity), \
                    mock.patch.object(topology_change.topology_group, "_member_facts", side_effect=fake_member_facts), \
                    mock.patch.object(topology_change.variables, "plan_change", return_value=fake_plan):
                with self.assertRaisesRegex(ValueError, "Sensitive variables cannot be included"):
                    topology_change.plan(store, "g1", p["id"],
                                         "custom_ext.api_token", "x", "global", [p["id"]])

    def test_config_review_and_full_analysis_report_exports_redact(self):
        srv = perf_common.Server({
            "version": "8.4.11-villagesql-0.0.9-dev",
            "villagesql_server_version": "mysql-8.4_0.0.9-dev",
            "vsql_sys_var_sensitive_test.api_token": "tok_cfg_999",
        }, {"Uptime": "100"})
        cfg = config_review._Config(srv, {}, {})
        setting = cfg.setting("vsql_sys_var_sensitive_test.api_token")
        self.assertTrue(setting["sensitive"])
        self.assertEqual(setting["value"], "[redacted]")
        self.assertEqual(setting["display"], "[redacted]")

        tok = "tok_report_secret_888"
        jwt = "jwt_report_secret_777"
        self.assertNotIn(tok, report._redact("SET GLOBAL vsql_sys_var_sensitive_test.api_token = '%s'" % tok, None))

        rep = {
            "schema_version": report.SCHEMA_VERSION,
            "myflames_version": report.__version__,
            "engine": "mysql",
            "flavor": "villagesql",
            "server_base": "mysql",
            "server_product": "VillageSQL",
            "server_version": "8.4.11-villagesql-0.0.9-dev",
            "taken_at": "2026-12-08T00:00:00+00:00",
            "server": {"engine": "mysql", "flavor": "villagesql", "server_base": "mysql",
                       "server_product": "VillageSQL", "server_version": "8.4.11-villagesql-0.0.9-dev",
                       "uptime_s": 100},
            "header": {
                "server": {"engine": "mysql", "flavor": "villagesql", "server_base": "mysql",
                           "server_product": "VillageSQL", "server_version": "8.4.11-villagesql-0.0.9-dev",
                           "version": "8.4.11-villagesql-0.0.9-dev",
                           "uptime_s": 100},
                "started_at": "2026-12-08T00:00:00+00:00", "elapsed_s": 0.1, "interval": 5,
                "scope": {"schemas": None, "all_user_schemas": True, "text": "All user schemas"},
                "uptime_s": 100, "taken_at": "2026-12-08T00:00:00+00:00", "partial": False,
                "views": [], "failures": [],
            },
            "summary": {"status": "watch", "text": "1 watch", "problem": 0, "watch": 1, "ok": 0, "info": 0, "unknown": 0,
                        "counts": {"problem": 0, "watch": 1, "ok": 0, "info": 0, "unknown": 0}, "views_failed": 0},
            "look_first": None,
            "findings": [{
                "id": "config.secret_check", "family": "security", "status": "watch",
                "title": "Secret var", "headline": "Set",
                "verdict": "Saw SET GLOBAL vsql_sys_var_sensitive_test.api_token = '%s'" % tok,
                "why": "", "rule": None, "caveat": None,
                "action": {"text": "Rotate",
                           "sql": "SET GLOBAL vsql_sys_var_sensitive_test.api_token = '%s';" % tok,
                           "config": "vsql_rest.jwt_secret = %s" % jwt},
                "numbers": [],
                "settings": [{"name": "vsql_sys_var_sensitive_test.api_token", "value": tok, "display": tok}],
                "links": [], "source": None, "learn": None, "impact": None, "attribution": None,
            }],
            "sections": [{"key": "security", "title": "Security basics", "status": "watch", "summary": "1 watch", "findings": []}],
            "attribution": {
                "available": True,
                "window_text": "since start",
                "full_joins": {"statements": [{
                    "digest": "abcd1234", "select_full_join": 1, "select_full_range_join": 0,
                    "select_range_check": 0, "count": 1, "count_star": 1,
                    "sample_text": "SET GLOBAL vsql_sys_var_sensitive_test.api_token = '%s'" % tok,
                    "digest_text": "SET PERSIST vsql_rest.jwt_secret = '%s'" % jwt,
                }]},
                "full_scans": [],
            },
            "checklist": {"covered": [], "not_checked": []},
            "health_metrics": [],
            "notes": [],
        }
        for fmt in ("json", "text", "digest", "markdown", "html"):
            exported = report.export(rep, fmt)
            self.assertNotIn(tok, exported, fmt)
            self.assertNotIn(jwt, exported, fmt)
            self.assertIn("[redacted]", exported, fmt)


class AbuseCaseSensitiveFixRoundTests(unittest.TestCase):
    def _sensitive_expect(self, conn, name, value):
        plan = variables.plan_change(conn, name, value, "global", grants=True)
        self.assertEqual(plan["status"], "ready")
        return plan

    def test_f1_apply_change_early_refusals_redact_sensitive_variables(self):
        old_secret = "f1-old-secret-101"
        new_secret = "f1-early-refusal-secret-999"
        name = "vsql_sys_var_sensitive_test.api_token"

        def handler(sql, extra_flags=None, timeout=None):
            if "SHOW GLOBAL VARIABLES" in sql:
                return _vsql_global_header_rows([(name, old_secret)]) + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                return "myflames:info\nDYNAMIC\t\t\t\t\t\t\nmyflames:persisted\n"
            if "SHOW GRANTS" in sql:
                return "GRANT SYSTEM_VARIABLES_ADMIN, SENSITIVE_VARIABLES_OBSERVER ON *.* TO `root`@`localhost`\n"
            raise AssertionError("Unexpected SQL: " + sql)

        conn = _StubConn(handler)
        plan = self._sensitive_expect(conn, name, new_secret)
        req = {"name": name, "mode": "global", "requested": new_secret}

        with tempfile.TemporaryDirectory() as tmp:
            store = workspace_store.WorkspaceStore(Path(tmp) / "ws.db")

            # 1) confirmed=False (needs_confirmation)
            audit1 = dbops.AuditTrail(store, "set_global", "ui",
                                      connection={"host": "127.0.0.1", "port": 3306, "user": "root"})
            res_confirm = variables.apply_change(
                conn, req, plan["expect"],
                decision={"action": "confirm", "mode": "confirm", "text": "Confirm change."},
                confirmed=False, audit=audit1,
            )
            self.assertEqual(res_confirm["status"], "needs_confirmation")
            self.assertEqual(res_confirm["requested"], "[redacted]")
            self.assertEqual(res_confirm["plan"]["statement"], "[redacted]")

            # 2) read_only refusal
            audit2 = dbops.AuditTrail(store, "set_global", "ui",
                                      connection={"host": "127.0.0.1", "port": 3306, "user": "root"})
            res_ro = variables.apply_change(
                conn, req, plan["expect"],
                decision={"action": "refuse", "mode": "refuse", "text": "Connection is read-only."},
                confirmed=True, audit=audit2,
            )
            self.assertEqual(res_ro["status"], "refused")
            self.assertEqual(res_ro["outcome"], "read_only")
            self.assertEqual(res_ro["requested"], "[redacted]")
            self.assertEqual(res_ro["plan"]["statement"], "[redacted]")

            # 3) identity_outcome refusal from read_variable (server UUID flips between Call 1 and Call 2)
            flip_conn = None

            def id_flip(sql, extra_flags=None, timeout=None):
                if "SHOW GLOBAL VARIABLES" in sql:
                    flip_conn._identity = dict(flip_conn._identity, server_uuid="99999999-2222-3333-4444-555555555555")
                    return _vsql_global_header_rows([(name, old_secret)]) + "myflames:session\n"
                if "SELECT @@villagesql_server_version" in sql:
                    return "mysql-8.4_0.0.9-dev\n"
                return "myflames:info\nDYNAMIC\t\t\t\t\t\t\nmyflames:persisted\n"

            flip_conn = _StubConn(id_flip)
            audit3 = dbops.AuditTrail(store, "set_global", "ui",
                                      connection={"host": "127.0.0.1", "port": 3306, "user": "root"})
            res_id = variables.apply_change(
                flip_conn, req, plan["expect"],
                decision={"action": "allow", "mode": "allow"},
                confirmed=True, audit=audit3,
            )
            self.assertEqual(res_id["status"], "refused")
            self.assertIn(res_id["outcome"], ("identity_mismatch", "identity_unavailable"))
            self.assertEqual(res_id["requested"], "[redacted]")
            self.assertEqual(res_id["plan"]["statement"], "[redacted]")

            for payload in (res_confirm, res_ro, res_id, store.audit_records()):
                encoded = json.dumps(payload)
                self.assertNotIn(new_secret, encoded)
                self.assertNotIn(old_secret, encoded)
            for fmt in ("json", "csv"):
                exported = dbops.audit_export(store, fmt=fmt)["content"]
                self.assertNotIn(new_secret, exported)
                self.assertNotIn(old_secret, exported)

    def test_f4_missing_value_bindings_refuses_as_changed_variable_without_keyerror(self):
        old_secret = "f4-old-secret-111"
        new_secret = "f4-new-secret-222"
        state = {"observer": True}
        denied = ("ERROR 1227 (42000): Access denied; you need (at least one of) the "
                  "SENSITIVE_VARIABLES_OBSERVER privilege(s) for this operation")

        def handler(sql, extra_flags=None, timeout=None):
            if "SHOW GLOBAL VARIABLES" in sql:
                rows = [("custom_ext.f4_mid", old_secret)] if state["observer"] else []
                return _vsql_global_header_rows(rows) + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                return "myflames:info\n%smyflames:persisted\n" % ("DYNAMIC\t\t\t\t\t\t\n" if state["observer"] else "")
            if "SELECT @@`" in sql:
                raise connector.ConnectorError(denied)
            if "SHOW GRANTS" in sql:
                return "GRANT SYSTEM_VARIABLES_ADMIN, SENSITIVE_VARIABLES_OBSERVER ON *.* TO `root`@`localhost`\n"
            raise AssertionError("Unexpected SQL: " + sql)

        conn = _StubConn(handler)
        # Plan created while account holds SENSITIVE_VARIABLES_OBSERVER: expect lacks value_bindings.
        plan = variables.plan_change(conn, "custom_ext.f4_mid", new_secret, "global", grants=True)
        self.assertEqual(plan["status"], "ready")
        self.assertNotIn("value_bindings", plan["expect"])

        with tempfile.TemporaryDirectory() as tmp:
            store = workspace_store.WorkspaceStore(Path(tmp) / "ws.db")
            # 1) Account loses SENSITIVE_VARIABLES_OBSERVER before apply (1227 discovery): refused cleanly.
            state["observer"] = False
            audit1 = dbops.AuditTrail(store, "set_global", "ui",
                                      connection={"host": "127.0.0.1", "port": 3306, "user": "root"})
            res_1227 = variables.apply_change(
                conn,
                {"name": "custom_ext.f4_mid", "mode": "global", "requested": new_secret},
                plan["expect"],
                decision={"action": "allow", "mode": "allow"},
                confirmed=True,
                audit=audit1,
            )
            self.assertEqual(res_1227["status"], "refused")
            self.assertEqual(res_1227["requested"], "[redacted]")

            # 2) If a re-read marks the variable sensitive while still writable, missing value_bindings
            #    must refuse as changed_variable without KeyError.
            state["observer"] = True
            sens_v = dict(plan["variable"], sensitive=True, global_value="[redacted]",
                          value_bindings={k: "0" * 64 for k in variables._BOUND_VALUES})
            audit2 = dbops.AuditTrail(store, "set_global", "ui",
                                      connection={"host": "127.0.0.1", "port": 3306, "user": "root"})
            with mock.patch.object(variables, "read_variable", return_value=sens_v):
                res = variables.apply_change(
                    conn,
                    {"name": "custom_ext.f4_mid", "mode": "global", "requested": new_secret},
                    plan["expect"],
                    decision={"action": "allow", "mode": "allow"},
                    confirmed=True,
                    audit=audit2,
                )
            self.assertEqual(res["status"], "refused")
            self.assertEqual(res["outcome"], "changed_variable")
            self.assertEqual(res["requested"], "[redacted]")
            for blob in (json.dumps(res_1227), json.dumps(res), json.dumps(store.audit_records()),
                         dbops.audit_export(store, fmt="json")["content"]):
                self.assertNotIn(old_secret, blob)
                self.assertNotIn(new_secret, blob)

    def test_f4_post_discovery_exception_redacts_error_and_ui_audit(self):
        old_secret = "f4-exc-old-301"
        new_secret = "f4-exc-secret-333"
        phase = {"apply": False}
        denied = ("ERROR 1227 (42000): Access denied; you need (at least one of) the "
                  "SENSITIVE_VARIABLES_OBSERVER privilege(s) for this operation")

        def handler(sql, extra_flags=None, timeout=None):
            if "SHOW GLOBAL VARIABLES" in sql:
                rows = [("custom_ext.f4_exc", old_secret)] if not phase["apply"] else []
                return _vsql_global_header_rows(rows) + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                return "myflames:info\n%smyflames:persisted\n" % ("DYNAMIC\t\t\t\t\t\t\n" if not phase["apply"] else "")
            if "SELECT @@`" in sql:
                raise connector.ConnectorError(denied)
            if "SHOW GRANTS" in sql:
                return "GRANT SYSTEM_VARIABLES_ADMIN ON *.* TO `root`@`localhost`\n"
            raise AssertionError("Unexpected SQL: " + sql)

        conn = _StubConn(handler)
        conn_dict = {"host": "127.0.0.1", "port": 3306, "user": "root"}
        with tempfile.TemporaryDirectory() as tmp:
            store = workspace_store.WorkspaceStore(Path(tmp) / "ws.db")
            ws = type("WS", (), {"store": store})()
            policy_pair = ({"type": "development", "read_only": False},
                           {"action": "allow", "tone": "ok", "title": "", "text": "",
                            "connection_type": "development", "read_only": False})
            with mock.patch.object(ui, "_group_guarded_connection",
                                   return_value=mock.MagicMock(__enter__=lambda s: conn, __exit__=lambda s, *a: False)), \
                    mock.patch.object(ui, "_variable_policy", return_value=policy_pair):
                # Plan succeeds while account holds SENSITIVE_VARIABLES_OBSERVER.
                plan = ui._variable_plan(
                    {"name": "custom_ext.f4_exc", "mode": "global", "value": new_secret, "connection": conn_dict},
                    ws,
                )
            self.assertEqual(plan["status"], "ready")
            self.assertNotIn("value_bindings", plan["expect"])

            # Account loses SENSITIVE_VARIABLES_OBSERVER before apply (1227 discovery),
            # and an error is raised AFTER discovery inside apply_change.
            phase["apply"] = True

            # 1) Direct post-discovery ValueError: apply_change must redact the exception and
            #    set sensitive_variable=True, and ui._variable_apply must wrap audit before fail.
            def boom_plan(*args, **kwargs):
                raise ValueError("Internal boom quoting %s and %s" % (old_secret, new_secret))

            with mock.patch.object(ui, "_group_guarded_connection",
                                   return_value=mock.MagicMock(__enter__=lambda s: _StubConn(handler),
                                                               __exit__=lambda s, *a: False)), \
                    mock.patch.object(ui, "_variable_policy", return_value=policy_pair), \
                    mock.patch.object(variables, "build_plan", side_effect=boom_plan):
                with self.assertRaises(ValueError) as ctx:
                    ui._variable_apply(
                        {"name": "custom_ext.f4_exc", "mode": "global", "value": new_secret,
                         "confirmed": True, "expect": plan["expect"], "connection": conn_dict},
                        ws,
                    )
            self.assertNotIn(old_secret, str(ctx.exception))
            self.assertNotIn(new_secret, str(ctx.exception))
            self.assertTrue(getattr(ctx.exception, "sensitive_variable", False))

            # 1b) Post-discovery unknown write timeout (variable_write_unknown=True):
            #     ui._variable_apply must wrap audit and return redacted status="unknown".
            ws_unk = type("WS", (), {"store": store})()
            phase["apply"] = False
            with mock.patch.object(ui, "_group_guarded_connection",
                                   return_value=mock.MagicMock(__enter__=lambda s: conn, __exit__=lambda s, *a: False)), \
                    mock.patch.object(ui, "_variable_policy", return_value=policy_pair):
                plan_unk = ui._variable_plan(
                    {"name": "custom_ext.f4_exc", "mode": "global", "value": new_secret, "connection": conn_dict},
                    ws_unk,
                )
            phase["apply"] = True

            def boom_timeout(*args, **kwargs):
                err = connector.ConnectorError("ERROR 2013 (HY000): Lost connection quoting %s" % new_secret)
                err.variable_write_unknown = True
                raise err

            with mock.patch.object(ui, "_group_guarded_connection",
                                   return_value=mock.MagicMock(__enter__=lambda s: _StubConn(handler),
                                                               __exit__=lambda s, *a: False)), \
                    mock.patch.object(ui, "_variable_policy", return_value=policy_pair), \
                    mock.patch.object(variables, "build_plan", side_effect=boom_timeout):
                res_unk = ui._variable_apply(
                    {"name": "custom_ext.f4_exc", "mode": "global", "value": new_secret,
                     "confirmed": True, "expect": plan_unk["expect"], "connection": conn_dict},
                    ws_unk,
                )
            self.assertEqual(res_unk["status"], "unknown")
            self.assertEqual(res_unk["requested"], "[redacted]")
            self.assertNotIn(old_secret, json.dumps(res_unk))
            self.assertNotIn(new_secret, json.dumps(res_unk))

            # 2) Post-discovery ConnectorError during read_variable (1227 followed by dropped connection):
            #    neither the returned refusal nor the audit trail may leak secrets.
            ws2 = type("WS", (), {"store": store})()
            phase["apply"] = False
            with mock.patch.object(ui, "_group_guarded_connection",
                                   return_value=mock.MagicMock(__enter__=lambda s: conn, __exit__=lambda s, *a: False)), \
                    mock.patch.object(ui, "_variable_policy", return_value=policy_pair):
                plan2 = ui._variable_plan(
                    {"name": "custom_ext.f4_exc", "mode": "global", "value": new_secret, "connection": conn_dict},
                    ws2,
                )

            def drop_with_observer_err(sql, extra_flags=None, timeout=None):
                if "SHOW GLOBAL VARIABLES" in sql:
                    return _vsql_global_header_rows() + "myflames:session\n"
                if "SELECT @@villagesql_server_version" in sql:
                    return "mysql-8.4_0.0.9-dev\n"
                if "performance_schema.variables_info" in sql:
                    raise connector.ConnectorError(denied)
                raise AssertionError("Unexpected SQL: " + sql)

            with mock.patch.object(ui, "_group_guarded_connection",
                                   return_value=mock.MagicMock(__enter__=lambda s: _StubConn(drop_with_observer_err),
                                                               __exit__=lambda s, *a: False)), \
                    mock.patch.object(ui, "_variable_policy", return_value=policy_pair):
                res2 = ui._variable_apply(
                    {"name": "custom_ext.f4_exc", "mode": "global", "value": new_secret,
                     "confirmed": True, "expect": plan2["expect"], "connection": conn_dict},
                    ws2,
                )
            self.assertEqual(res2["status"], "refused")
            self.assertNotIn(old_secret, json.dumps(res2))
            self.assertNotIn(new_secret, json.dumps(res2))
            for blob in (json.dumps(store.audit_records()), dbops.audit_export(store, fmt="json")["content"],
                         dbops.audit_export(store, fmt="csv")["content"]):
                self.assertNotIn(old_secret, blob)
                self.assertNotIn(new_secret, blob)
                self.assertIn("[redacted]", blob)

    def test_f5_decline_before_plan_and_server_side_memory(self):
        secret_ui = "f5-ui-decline-secret-401"
        secret_mem_var = "f5-mem-var-secret-402"
        secret_mem_cfg = "f5-mem-cfg-secret-403"
        secret_mem_tok = "f5-mem-tok-secret-404"
        conn_dict = {"host": "127.0.0.1", "port": 3306, "user": "root"}
        denied = ("ERROR 1227 (42000): Access denied; you need (at least one of) the "
                  "SENSITIVE_VARIABLES_OBSERVER privilege(s) for this operation")

        def handler(sql, extra_flags=None, timeout=None):
            if "SHOW GLOBAL VARIABLES" in sql:
                return _vsql_global_header_rows([
                    ("vsql_sys_var_sensitive_test.api_token", "old-t"),
                ]) + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                return "myflames:info\nDYNAMIC\t\t\t\t\t\t\nmyflames:persisted\n"
            if "SELECT @@`custom_ext`.`mem_var`" in sql:
                raise connector.ConnectorError(denied)
            if "SHOW GRANTS" in sql:
                return "GRANT SYSTEM_VARIABLES_ADMIN, SENSITIVE_VARIABLES_OBSERVER ON *.* TO `root`@`localhost`\n"
            raise AssertionError("Unexpected SQL: " + sql)

        conn = _StubConn(handler)
        policy_pair = ({"type": "development", "read_only": False},
                       {"action": "allow", "tone": "ok", "title": "", "text": "",
                        "connection_type": "development", "read_only": False})
        with tempfile.TemporaryDirectory() as tmp:
            store = workspace_store.WorkspaceStore(Path(tmp) / "ws.db")
            ws = type("WS", (), {"store": store})()
            with mock.patch.object(ui, "_group_guarded_connection",
                                   return_value=mock.MagicMock(__enter__=lambda s: conn, __exit__=lambda s, *a: False)), \
                    mock.patch.object(ui, "_variable_policy", return_value=policy_pair):
                # 1) Decline with explicit sensitive: True (as Config.tsx sends) before any plan arrives.
                res_ui = ui._variable_apply(
                    {"name": "custom_ext.ui_flag", "mode": "global", "value": secret_ui,
                     "declined": True, "expect": None, "reviewed_statement": None,
                     "sensitive": True, "connection": conn_dict},
                    ws,
                )
                self.assertEqual(res_ui["status"], "declined")
                self.assertEqual(res_ui["requested"], "[redacted]")

                # 2) Server remembers sensitivity from /api/live/variable (1227 probe), then client cancels with NO sensitive flag and expect=None.
                v_read = ui._variable_response(
                    "/api/live/variable", {"name": "custom_ext.mem_var", "connection": conn_dict}, ws)
                self.assertTrue(v_read["sensitive"])
                res_var = ui._variable_apply(
                    {"name": "custom_ext.mem_var", "mode": "global", "value": secret_mem_var,
                     "declined": True, "expect": None, "reviewed_statement": None,
                     "connection": dict(conn_dict, read_only=True)},
                    ws,
                )
                self.assertEqual(res_var["status"], "declined")
                self.assertEqual(res_var["requested"], "[redacted]")

                # 3) Server remembers sensitivity from /api/live/config, then client cancels with NO sensitive flag and expect=None.
                fake_cfg = {"parameters": {"items": [{"name": "custom_ext.mem_cfg", "sensitive": True}]}}
                with mock.patch("myflames.config_review.config_report", return_value=fake_cfg):
                    ui._discover_response("/api/live/config", {"connection": conn_dict}, ws)
                res_cfg = ui._variable_apply(
                    {"name": "custom_ext.mem_cfg", "mode": "global", "value": secret_mem_cfg,
                     "declined": True, "expect": None, "reviewed_statement": None,
                     "connection": conn_dict},
                    ws,
                )
                self.assertEqual(res_cfg["status"], "declined")
                self.assertEqual(res_cfg["requested"], "[redacted]")

                # 4) Server remembers sensitive review_token even if revoked/stale or connection metadata differs.
                plan = ui._variable_plan(
                    {"name": "vsql_sys_var_sensitive_test.api_token", "mode": "global",
                     "value": secret_mem_tok, "connection": conn_dict},
                    ws,
                )
                token = plan["expect"]["review_token"]
                # Revoke once so decline hits declined_stale with expect=None and no sensitive flag.
                ui._review_tokens(ws).revoke(token)
                res_tok = ui._variable_apply(
                    {"name": "vsql_sys_var_sensitive_test.api_token", "mode": "global",
                     "value": secret_mem_tok, "declined": True, "expect": None, "reviewed_statement": None,
                     "review_token": token,
                     "connection": {"host": "10.0.0.99", "port": 3307, "user": "other"}},
                    ws,
                )
                self.assertEqual(res_tok["status"], "declined")
                self.assertEqual(res_tok["outcome"], "declined_stale")
                self.assertEqual(res_tok["requested"], "[redacted]")

            all_blobs = [json.dumps(x) for x in (res_ui, res_var, res_cfg, res_tok, store.audit_records())]
            all_blobs.append(dbops.audit_export(store, fmt="json")["content"])
            all_blobs.append(dbops.audit_export(store, fmt="csv")["content"])
            for secret in (secret_ui, secret_mem_var, secret_mem_cfg, secret_mem_tok):
                for blob in all_blobs:
                    self.assertNotIn(secret, blob)

    def test_resolve_nulls_skips_inventory_sensitive_on_mysql_and_mariadb(self):
        mdb_def = "f2-mdb-default-secret-556"

        # 1) MariaDB inventory secret with NULL value is NOT re-queried by _resolve_nulls.
        def mdb_handler(sql, extra_flags=None, timeout=None):
            if "WHERE VARIABLE_SCOPE <> 'SESSION ONLY'" in sql:
                return ("WSREP_SST_AUTH\tNULL\tCONFIG\t%s\tGLOBAL\tVARCHAR\tNULL\tNULL\tNULL\tNULL\tNO\tNULL\tdoc\tBOTH\n"
                        % mdb_def)
            if "GLOBAL_VALUE IS NULL" in sql:
                raise AssertionError("MariaDB inventory sensitive NULL row should not be re-queried: " + sql)
            raise AssertionError("Unexpected SQL: " + sql)

        mdb_server = perf_common.Server({"version": "11.4.13-MariaDB", "version_comment": "MariaDB Server"}, {"Uptime": "10"})
        rep1 = parameters.read_parameters(perf_common.Reader(_StubConn(mdb_handler), variables.TAG), mdb_server, [], [])
        item1 = {i["name"]: i for i in rep1["items"]}["wsrep_sst_auth"]
        self.assertTrue(item1["sensitive"])
        self.assertIsNone(item1["value"])
        self.assertEqual(item1["default"], "[redacted]")
        self.assertNotIn(mdb_def, json.dumps(rep1))

        # 2) MySQL inventory secret with NULL value is NOT re-queried by _resolve_nulls.
        def mysql_handler(sql, extra_flags=None, timeout=None):
            if sql.endswith("SHOW GLOBAL VARIABLES"):
                return "vsql_rest.jwt_secret\tNULL\n"
            if "performance_schema.variables_info" in sql:
                return ""
            if "performance_schema.persisted_variables" in sql:
                return ""
            if "performance_schema.global_variables" in sql:
                raise AssertionError("MySQL inventory sensitive NULL row should not be re-queried: " + sql)
            raise AssertionError("Unexpected SQL: " + sql)

        mysql_server = perf_common.Server(
            {"version": "8.4.11-villagesql-0.0.9-dev", "villagesql_server_version": "mysql-8.4_0.0.9-dev"},
            {"Uptime": "10"},
        )
        rep2 = parameters.read_parameters(perf_common.Reader(_StubConn(mysql_handler), variables.TAG), mysql_server, [], [])
        item2 = {i["name"]: i for i in rep2["items"]}["vsql_rest.jwt_secret"]
        self.assertTrue(item2["sensitive"])
        self.assertIsNone(item2["value"])

    def test_f3_compare_and_compare_many_union_sensitive_across_sides(self):
        docs = Path(__file__).resolve().parent.parent / "docs" / "schemas"
        cmp_schema = json.loads((docs / "parameter-compare-1.0.json").read_text())
        unflagged_val = "f3-unflagged-secret-666"
        unflagged_def = "f3-unflagged-default-667"
        unflagged_opt = "f3-unflagged-option-668"

        flagged = compare_snapshot([
            dict(compare_item("custom_ext.shared_secret", "flagged-secret", "string", "flagged-def"), sensitive=True),
        ])
        unflagged = compare_snapshot([
            compare_item("custom_ext.shared_secret", unflagged_val, "string", unflagged_def, values=[unflagged_opt]),
        ])
        unflagged_at_def = compare_snapshot([
            compare_item("custom_ext.shared_secret", unflagged_val, "string", unflagged_val, values=[unflagged_opt]),
        ])

        for left, right in ((flagged, unflagged), (unflagged, flagged), (flagged, unflagged_at_def)):
            cmp_rep = param_compare.compare(left, right)
            validate_schema(cmp_rep, cmp_schema)
            row = cmp_rep["items"][0]
            self.assertEqual(row["status"], "not_compared")
            self.assertIsNone(row["source_at_default"])
            self.assertIsNone(row["target_at_default"])
            for side in (row["source"], row["target"]):
                self.assertTrue(side["sensitive"])
                self.assertTrue(side["redacted"])
                self.assertEqual(side["value"], "[redacted]")
                self.assertEqual(side["default"], "[redacted]")
                self.assertIsNone(side["values"])
            encoded = json.dumps(cmp_rep)
            for secret in (unflagged_val, unflagged_def, unflagged_opt, "flagged-secret", "flagged-def"):
                self.assertNotIn(secret, encoded)

        many = param_compare.compare_many({"vsql_main": flagged, "vsql_008": unflagged})
        row = many[0]
        self.assertEqual(row["status"], "missing")
        self.assertEqual(row["values"], {"vsql_main": "[redacted]", "vsql_008": "[redacted]"})
        encoded_many = json.dumps(many)
        for secret in (unflagged_val, unflagged_def, unflagged_opt, "flagged-secret", "flagged-def"):
            self.assertNotIn(secret, encoded_many)

    def test_f6_report_config_redacts_hash_and_hyphenated_names(self):
        unquoted_tail = "f6_unquoted_hash_tail_701"
        quoted_tail = "f6_quoted_hash_tail_702"
        single_tail = "f6_single_hash_tail_703"
        hyphen_secret = "f6_hyphen_secret_704"
        loose_secret = "f6_loose_hyphen_705"
        cli_secret = "f6_cli_secret_706"
        crlf_secret = "f6_crlf_secret_707"
        dyn_secret = "f6_dyn_secret_708"

        config_blob = (
            "[mysqld]\n"
            "vsql_rest.jwt_secret = head#%s\n"
            "vsql_rest.jwt_secret = \"qhead#%s\"\n"
            "vsql_rest.jwt_secret = 'shead#%s' # comment\n"
            "vsql-rest.jwt-secret = %s\n"
            "loose-vsql-rest.jwt-secret = %s\n"
            "--vsql-sys-var-sensitive-test.api-token = %s\n"
            "vsql_rest.jwt_secret = crlf#%s\r\n"
            "custom-ext.dyn-secret = dyn#%s\n"
            "max_connections = 200\n"
        ) % (unquoted_tail, quoted_tail, single_tail, hyphen_secret, loose_secret, cli_secret, crlf_secret, dyn_secret)

        redacted = report._redact_config(config_blob, extra_names=["custom_ext.dyn_secret"])
        for secret in (unquoted_tail, quoted_tail, single_tail, hyphen_secret, loose_secret, cli_secret, crlf_secret, dyn_secret):
            self.assertNotIn(secret, redacted)
        self.assertIn("max_connections = 200", redacted)

        rep = {
            "schema_version": report.SCHEMA_VERSION,
            "myflames_version": report.__version__,
            "engine": "mysql",
            "flavor": "villagesql",
            "server_base": "mysql",
            "server_product": "VillageSQL",
            "server_version": "8.4.11-villagesql-0.0.9-dev",
            "taken_at": "2026-12-08T00:00:00+00:00",
            "server": {"engine": "mysql", "flavor": "villagesql", "server_base": "mysql",
                       "server_product": "VillageSQL", "server_version": "8.4.11-villagesql-0.0.9-dev",
                       "uptime_s": 100},
            "header": {
                "server": {"engine": "mysql", "flavor": "villagesql", "server_base": "mysql",
                           "server_product": "VillageSQL", "server_version": "8.4.11-villagesql-0.0.9-dev",
                           "version": "8.4.11-villagesql-0.0.9-dev", "uptime_s": 100},
                "started_at": "2026-12-08T00:00:00+00:00", "elapsed_s": 0.1, "interval": 5,
                "scope": {"schemas": None, "all_user_schemas": True, "text": "All user schemas"},
                "uptime_s": 100, "taken_at": "2026-12-08T00:00:00+00:00", "partial": False,
                "views": [], "failures": [],
            },
            "summary": {"status": "watch", "text": "1 watch", "problem": 0, "watch": 1, "ok": 0, "info": 0, "unknown": 0,
                        "counts": {"problem": 0, "watch": 1, "ok": 0, "info": 0, "unknown": 0}, "views_failed": 0},
            "look_first": None,
            "findings": [{
                "id": "config.f6_check", "family": "security", "status": "watch",
                "title": "Config secret", "headline": "Set",
                "verdict": "Check config", "why": "", "rule": None, "caveat": None,
                "action": {"text": "Rotate", "sql": None, "config": config_blob},
                "numbers": [],
                "settings": [{"name": "custom_ext.dyn_secret", "sensitive": True, "value": dyn_secret, "display": dyn_secret}],
                "links": [], "source": None, "learn": None, "impact": None, "attribution": None,
            }],
            "sections": [{"key": "security", "title": "Security basics", "status": "watch", "summary": "1 watch", "findings": []}],
            "attribution": {"available": False, "window_text": "since start", "full_joins": {"statements": []}, "full_scans": []},
            "checklist": {"covered": [], "not_checked": []},
            "health_metrics": [],
            "notes": [],
        }
        for fmt in ("json", "text", "digest", "markdown", "html"):
            exported = report.export(rep, fmt)
            for secret in (unquoted_tail, quoted_tail, single_tail, hyphen_secret, loose_secret, cli_secret, crlf_secret, dyn_secret):
                self.assertNotIn(secret, exported, (fmt, secret))
            if fmt != "digest":
                self.assertIn("[redacted]", exported, fmt)

    def test_f7_probe_quotes_reserved_keyword_components(self):
        seen = []

        def handler(sql, extra_flags=None, timeout=None):
            seen.append(sql)
            if "SHOW GLOBAL VARIABLES" in sql:
                return _vsql_global_header_rows() + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                return "myflames:info\nmyflames:persisted\n"
            if "SELECT @@`select`.`key`" in sql:
                raise connector.ConnectorError(
                    "ERROR 1227 (42000): Access denied; you need (at least one of) "
                    "the SENSITIVE_VARIABLES_OBSERVER privilege(s) for this operation")
            if "SELECT @@`key`" in sql:
                raise connector.ConnectorError(
                    "ERROR 1227 (42000): Access denied; you need (at least one of) "
                    "the SENSITIVE_VARIABLES_OBSERVER privilege(s) for this operation")
            raise AssertionError("Unexpected SQL: " + sql)

        desc_dotted = variables.read_variable(_StubConn(handler), "select.key")
        self.assertTrue(desc_dotted["exists"])
        self.assertTrue(desc_dotted["sensitive"])
        self.assertTrue(any("SELECT @@`select`.`key`" in s for s in seen))
        self.assertFalse(any("SELECT @@select.key" in s for s in seen))

        seen.clear()
        desc_single = variables.read_variable(_StubConn(handler), "key")
        self.assertTrue(desc_single["exists"])
        self.assertTrue(desc_single["sensitive"])
        self.assertTrue(any("SELECT @@`key`" in s for s in seen))

    def test_read_variable_never_probes_mysql57_mysql8028_or_mariadb(self):
        cases = [
            ("5.7.44", "MySQL Community Server (GPL)", False),
            ("8.0.28", "MySQL Community Server - GPL", False),
            ("11.4.13-MariaDB", "MariaDB Server", False),
            ("8.0.29", "MySQL Community Server - GPL", True),
        ]
        for version, comment, expect_probe in cases:
            probed = []
            identity = {
                "server_uuid": "11111111-2222-3333-4444-555555555555",
                "version": version,
                "version_comment": comment,
                "hostname": "node1",
                "port": "3306",
                "server_id": "1",
            }

            def make_handler(ver, com, probe_log):
                def handler(sql, extra_flags=None, timeout=None):
                    if "SHOW GLOBAL VARIABLES" in sql:
                        rows = [
                            ("hostname", "node1"),
                            ("persisted_globals_load", "ON"),
                            ("port", "3306"),
                            ("server_id", "1"),
                            ("server_uuid", "11111111-2222-3333-4444-555555555555"),
                            ("version", ver),
                            ("version_comment", com),
                            ("version_compile_os", "Linux"),
                        ]
                        return "\n".join("\t".join(r) for r in rows) + "\nmyflames:session\n"
                    if "performance_schema.variables_info" in sql:
                        return "myflames:info\nmyflames:persisted\n"
                    if "information_schema.SYSTEM_VARIABLES" in sql:
                        return ""
                    if "SELECT @@" in sql:
                        probe_log.append(sql)
                        raise connector.ConnectorError(
                            "ERROR 1227 (42000): Access denied; you need (at least one of) "
                            "the SENSITIVE_VARIABLES_OBSERVER privilege(s) for this operation")
                    raise AssertionError("Unexpected SQL: " + sql)
                return handler

            desc = variables.read_variable(_StubConn(make_handler(version, comment, probed), identity=identity),
                                           "custom_ext.tok")
            if expect_probe:
                self.assertEqual(len(probed), 1, version)
                self.assertIn("SELECT @@`custom_ext`.`tok`", probed[0])
                self.assertTrue(desc["sensitive"], version)
                self.assertTrue(desc["exists"], version)
            else:
                self.assertEqual(probed, [], version)
                self.assertFalse(desc["sensitive"], version)
                self.assertFalse(desc["exists"], version)

    def test_f8_source_citations_use_full_villagesql_paths_and_closing_line(self):
        root = Path(__file__).resolve().parent.parent
        server_info_text = (root / "myflames" / "server_info.py").read_text()
        dev_ref_text = (root / "docs" / "DEVELOPER_REFERENCE.md").read_text()
        self.assertIn("villagesql/dev_server/bundled_extensions.txt:36", server_info_text)
        self.assertIn("preview/sys_var.h:178-182", server_info_text)
        self.assertNotIn("(`dev_server/bundled_extensions.txt:36`)", server_info_text)
        self.assertNotIn("preview/sys_var.h:178-181", server_info_text)
        self.assertIn("villagesql/dev_server/bundled_extensions.txt:36", dev_ref_text)
        self.assertIn("preview/sys_var.h:178-182", dev_ref_text)
        self.assertNotIn("`dev_server/bundled_extensions.txt:36`", dev_ref_text)
        self.assertNotIn("`bundled_extensions.txt:36`", dev_ref_text)
        self.assertNotIn("preview/sys_var.h:178-181", dev_ref_text)


class GateFixRegressionTests(unittest.TestCase):
    def test_f1_observer_two_column_and_no_trailing_column_parsing(self):
        secret = "f1-observer-plain-101"

        def two_col_handler(sql, extra_flags=None, timeout=None):
            if "SHOW GLOBAL VARIABLES" in sql:
                return _vsql_global_header_rows([("custom_ext.api_token", secret)]) + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                return "myflames:info\nDYNAMIC\t\t\t\t\t\t\nmyflames:persisted\n"
            raise AssertionError("Unexpected SQL: " + sql)

        # Documented limit: a server-marked variable outside the inventory is
        # returned in two columns with no flag to an account holding
        # SENSITIVE_VARIABLES_OBSERVER, so sensitive is False.
        desc = variables.read_variable(_StubConn(two_col_handler), "custom_ext.api_token")
        self.assertFalse(desc["sensitive"])
        self.assertEqual(desc["global_value"], secret)

        # Trailing columns on SHOW / catalog / info / metadata rows are no longer parsed.
        def ragged_handler(sql, extra_flags=None, timeout=None):
            if "SHOW GLOBAL VARIABLES" in sql:
                return _vsql_global_header_rows([("custom_ext.ragged", secret, "1")]) + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                return "myflames:info\nDYNAMIC\t\t\t\t\t\t\t1\nmyflames:persisted\n"
            raise AssertionError("Unexpected SQL: " + sql)

        desc_ragged = variables.read_variable(_StubConn(ragged_handler), "custom_ext.ragged")
        self.assertFalse(desc_ragged["sensitive"])

        p_res = parameters.compute_parameters(
            "mysql",
            (8, 4, 11),
            rows=[("custom_ext.two_col", secret), ("custom_ext.ragged", secret, True)],
            info_rows=[("custom_ext.from_info", "DYNAMIC", "", "", "", "", "", "", "1")],
            metadata_rows=[("custom_ext.from_meta", "GLOBAL", "VARCHAR", "", "", "doc", True)],
            persisted_rows=[],
            flavor="villagesql",
            base="mysql",
        )
        by_name = {i["name"]: i for i in p_res["items"]}
        self.assertFalse(by_name["custom_ext.two_col"]["sensitive"])
        self.assertFalse(by_name["custom_ext.ragged"]["sensitive"])

        m_res = parameters.compute_parameters(
            "mariadb",
            (11, 4, 0),
            catalog_rows=[(
                "custom_mdb.token", secret, "COMPILE-TIME", "def", "GLOBAL",
                "VARCHAR", None, None, None, None, "NO", None, "comment", "BOTH", True,
            )],
        )
        self.assertFalse(m_res["items"][0]["sensitive"])

        def ext_handler(sql, extra_flags=None, timeout=None):
            if "WHERE Variable_name IN (" in sql and "performance_schema" in sql:
                return ("performance_schema\tON\nversion\t8.4.11-villagesql-0.0.9-dev\n"
                        "version_comment\tSource distribution\nvillagesql_server_version\tmysql-8.4_0.0.9-dev\n")
            if "SHOW GLOBAL STATUS WHERE Variable_name = 'Uptime'" in sql:
                return "Uptime\t100\n"
            if "INFORMATION_SCHEMA.EXTENSIONS" in sql:
                return "custom_ext\t0.1.0\tNULL\tNULL\tNULL\tNULL\n"
            if "INFORMATION_SCHEMA.EXTENSION_REGISTRATION" in sql:
                return ""
            if "OR Variable_name LIKE '%.%'" in sql and "VARIABLES" in sql:
                return "custom_ext.col_secret\t%s\t1\n" % secret
            return ""

        ext_rep = extensions.extensions_report(_StubConn(ext_handler))
        ext_vars = {v["name"]: v["value"] for v in ext_rep["extensions"][0]["variables"]}
        self.assertEqual(ext_vars["custom_ext.col_secret"], secret)

    def test_f1_uniform_third_column_fails_closed(self):
        from _reviewed_replay import evidence_body, evidence_options as ev_opts

        secret = "f1-uniform-3col-secret-999"

        class UniformThirdColumnConn(object):
            options = {"host": "127.0.0.1", "port": 3306, "user": "root"}
            engine = "mysql"
            password = None

            def _show(self, extra=()):
                rows = [
                    ("hostname", "vsql-node", "0"),
                    ("port", "3306", "0"),
                    ("server_id", "1", "0"),
                    ("server_uuid", "11111111-2222-3333-4444-555555555555", "0"),
                    ("version", "8.4.11-villagesql-0.0.9-dev", "0"),
                    ("version_comment", "Source distribution", "0"),
                ] + list(extra)
                return "".join("\t".join(r) + "\n" for r in rows)

            @ev_opts
            def run(self, sql, extra_flags=None, timeout=None):
                body, marker = evidence_body(sql)
                if marker is None:
                    raise AssertionError("Unexpected plain read: " + sql)
                out = self._show() + marker + "\n"
                if "SHOW GLOBAL VARIABLES" in body:
                    out += self._show([("custom_ext.api_token", secret, "1")]) + "myflames:session\n"
                elif "performance_schema.variables_info" in body:
                    out += "myflames:info\nDYNAMIC\t\t\t\t\t\t\nmyflames:persisted\n"
                return out

        with self.assertRaises(connector.ConnectorError) as ctx:
            variables.read_variable(UniformThirdColumnConn(), "custom_ext.api_token")
        self.assertNotIn(secret, str(ctx.exception))

    def test_h1_after_read_sensitivity_discovery_scrubs_pending_audit_row(self):
        old_secret = "h1-old-secret-111"
        new_secret = "h1-new-secret-222"
        state = {"val": old_secret, "observer": True}
        denied = ("ERROR 1227 (42000): Access denied; you need (at least one of) the "
                  "SENSITIVE_VARIABLES_OBSERVER privilege(s) for this operation")

        def handler(sql, extra_flags=None, timeout=None):
            if "SET GLOBAL custom_ext.api_token" in sql:
                state["val"] = new_secret
                state["observer"] = False
                return ""
            if "SHOW GLOBAL VARIABLES" in sql:
                rows = [("custom_ext.api_token", state["val"])] if state["observer"] else []
                return _vsql_global_header_rows(rows) + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                return "myflames:info\n%smyflames:persisted\n" % ("DYNAMIC\t\t\t\t\t\t\n" if state["observer"] else "")
            if "SELECT @@`" in sql:
                if not state["observer"]:
                    raise connector.ConnectorError(denied)
                return state["val"] + "\n"
            if "SHOW GRANTS" in sql:
                return "GRANT SYSTEM_VARIABLES_ADMIN ON *.* TO `root`@`localhost`\n"
            raise AssertionError("Unexpected SQL: " + sql)

        conn = _StubConn(handler)
        conn_dict = {"host": "127.0.0.1", "port": 3306, "user": "root"}
        with tempfile.TemporaryDirectory() as tmp:
            store = workspace_store.WorkspaceStore(Path(tmp) / "ws.db")
            plan = variables.plan_change(conn, "custom_ext.api_token", new_secret, "global", grants=True)
            self.assertEqual(plan["status"], "ready")
            self.assertNotIn("value_bindings", plan["expect"])
            audit = dbops.AuditTrail(store, "set_global", "ui", connection=conn_dict)
            result = variables.apply_change(
                conn,
                {"name": "custom_ext.api_token", "mode": "global", "requested": new_secret},
                plan["expect"],
                decision={"action": "allow", "mode": "allow"},
                confirmed=True,
                audit=audit,
            )
            self.assertEqual(result["status"], "applied_unverified")
            records = store.audit_records()
            self.assertEqual(len(records), 1)
            self.assertTrue(all(s == dbops.REDACTED for s in records[0]["statements"]))
            self.assertEqual(records[0]["target"]["statement"], dbops.REDACTED)
            self.assertEqual(records[0]["target"]["global_value"], dbops.REDACTED)
            for blob in (
                json.dumps(result),
                json.dumps(records),
                dbops.audit_export(store, fmt="json")["content"],
                dbops.audit_export(store, fmt="csv")["content"],
            ):
                self.assertNotIn(old_secret, blob)
                self.assertNotIn(new_secret, blob)

    def test_h4_quote_ident_refuses_backtick_and_invalid_names(self):
        self.assertEqual(variables._quote_ident("select.key"), "`select`.`key`")
        self.assertEqual(variables._quote_ident("key"), "`key`")
        for bad in ("a`b", "ext.a`b", "a`.`b`; DROP TABLE t", "a b", "", "a.b.c", "A.B", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                variables._quote_ident(bad)

    def test_h5_persist_review_for_secret_warns_about_plaintext_without_keyring(self):
        def handler(sql, extra_flags=None, timeout=None):
            if "SHOW GLOBAL VARIABLES" in sql:
                return _vsql_global_header_rows([
                    ("vsql_sys_var_sensitive_test.api_token", "old-secret"),
                    ("vsql_rest.jwt_secret", "old-jwt"),
                    ("max_connections", "151"),
                ]) + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                return "myflames:info\nDYNAMIC\t\t\t\t\t\t\nmyflames:persisted\n"
            if "SHOW GRANTS" in sql:
                return "GRANT SYSTEM_VARIABLES_ADMIN, PERSIST_RO_VARIABLES_ADMIN ON *.* TO `root`@`localhost`\n"
            raise AssertionError("Unexpected SQL: " + sql)

        conn = _StubConn(handler)
        for name in ("vsql_sys_var_sensitive_test.api_token", "vsql_rest.jwt_secret"):
            persist_plan = variables.plan_change(conn, name, "new-secret", "persist", grants=True)
            self.assertEqual(persist_plan["status"], "ready")
            self.assertTrue(
                any("keyring component" in c and "plain text" in c and "mysqld-auto.cnf" in c
                    for c in persist_plan["caveats"]),
                persist_plan["caveats"],
            )
            global_plan = variables.plan_change(conn, name, "new-secret", "global", grants=True)
            self.assertEqual(global_plan["status"], "ready")
            self.assertFalse(any("keyring component" in c for c in global_plan["caveats"]))

        # Also check persist_only when validation is available (e.g. boolean sensitive variable)
        v_bool = variables.read_variable(conn, "vsql_sys_var_sensitive_test.api_token")
        modes = dict(v_bool["modes"], persist_only={"available": True, "reason": None})
        v_bool_persist_only = dict(v_bool, type="boolean", values=["OFF", "ON"], modes=modes)
        po_plan = variables.build_plan(v_bool_persist_only, "ON", "persist_only")
        self.assertEqual(po_plan["status"], "ready")
        self.assertTrue(
            any("keyring component" in c and "plain text" in c and "mysqld-auto.cnf" in c
                for c in po_plan["caveats"]),
            po_plan["caveats"],
        )

        # Plain variable does not get the secret keyring caveat.
        plain_plan = variables.plan_change(conn, "max_connections", "200", "persist", grants=True)
        self.assertEqual(plain_plan["status"], "ready")
        self.assertFalse(any("keyring component" in c for c in plain_plan["caveats"]))


if __name__ == "__main__":
    unittest.main()
