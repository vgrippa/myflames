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
            if "SELECT @@custom_ext.api_token" in sql:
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
            if "SELECT @@no_such.var" in sql:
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

    def test_server_reported_sensitive_column_flows_through_read_plan_apply_audit_and_ui(self):
        old_secret = "custom-before-secret-111"
        new_secret = "custom-after-secret-222"
        state = {"val": old_secret}

        def handler(sql, extra_flags=None, timeout=None):
            if "SET GLOBAL custom_ext.api_token" in sql and "myflames:after" in sql:
                state["val"] = new_secret
                return ("myflames:after\n0\t%s\nmyflames:persisted\nmyflames:source\n"
                        % new_secret.encode("utf-8").hex())
            if "SET GLOBAL custom_ext.api_token" in sql:
                state["val"] = new_secret
                return ""
            if "SHOW GLOBAL VARIABLES" in sql:
                return _vsql_global_header_rows(
                    [("custom_ext.api_token", state["val"], "1")]
                ) + "myflames:session\n"
            if "SELECT @@villagesql_server_version" in sql:
                return "mysql-8.4_0.0.9-dev\n"
            if "performance_schema.variables_info" in sql:
                return "myflames:info\nDYNAMIC\t\t\t\t\t\t\t1\nmyflames:persisted\n"
            if "SHOW GRANTS" in sql:
                return "GRANT SYSTEM_VARIABLES_ADMIN, SENSITIVE_VARIABLES_OBSERVER ON *.* TO `root`@`localhost`\n"
            raise AssertionError("Unexpected SQL: " + sql)

        conn = _StubConn(handler)
        desc = variables.read_variable(conn, "custom_ext.api_token")
        self.assertTrue(desc["sensitive"])
        self.assertEqual(desc["global_value"], "[redacted]")
        self.assertIn("value_bindings", desc)
        self.assertNotIn(old_secret, json.dumps(desc))

        refused_marker = variables.build_plan(desc, "[redacted]", "global")
        self.assertEqual(refused_marker["status"], "refused")
        self.assertEqual(refused_marker["problems"][0]["code"], "redacted_value")

        plan = variables.plan_change(conn, "custom_ext.api_token", new_secret, "global", grants=True)
        self.assertEqual(plan["status"], "ready")
        self.assertIn("value_bindings", plan["expect"])

        with tempfile.TemporaryDirectory() as tmp:
            store = workspace_store.WorkspaceStore(Path(tmp) / "ws.db")
            ws = type("WS", (), {"store": store})()
            with mock.patch.object(ui, "_group_guarded_connection", return_value=mock.MagicMock(__enter__=lambda s: conn, __exit__=lambda s, *a: False)), \
                    mock.patch.object(ui, "_variable_policy", return_value=({"type": "development", "read_only": False}, {"action": "allow", "tone": "ok", "title": "", "text": "", "connection_type": "development", "read_only": False})):
                sess_custom = ui._variable_plan(
                    {"name": "custom_ext.api_token", "mode": "session", "value": new_secret,
                     "connection": {"host": "127.0.0.1", "port": 3306, "user": "root"}},
                    ws,
                )
                sess_cat = ui._variable_plan(
                    {"name": "vsql_sys_var_sensitive_test.api_token", "mode": "session", "value": new_secret,
                     "connection": {"host": "127.0.0.1", "port": 3306, "user": "root"}},
                    ws,
                )
                global_custom = ui._variable_plan(
                    {"name": "custom_ext.api_token", "mode": "global", "value": new_secret,
                     "connection": {"host": "127.0.0.1", "port": 3306, "user": "root"}},
                    ws,
                )
            for p in (sess_custom, sess_cat):
                self.assertEqual(p["status"], "refused")
                self.assertTrue(p["sensitive"])
                self.assertIsNone(p["statement"])
                self.assertIsNone(p["expect"])

            self.assertEqual(global_custom["status"], "ready")
            self.assertIn("review_token", global_custom["expect"])
            with mock.patch.object(ui, "_group_guarded_connection", return_value=mock.MagicMock(__enter__=lambda s: conn, __exit__=lambda s, *a: False)), \
                    mock.patch.object(ui, "_variable_policy", return_value=({"type": "development", "read_only": False}, {"action": "allow", "tone": "ok", "title": "", "text": "", "connection_type": "development", "read_only": False})):
                ui_refused = ui._variable_apply(
                    {"name": "custom_ext.api_token", "mode": "global", "value": new_secret,
                     "confirmed": True,
                     "expect": dict(global_custom["expect"], review_token="wrong-token"),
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
    def test_parameters_catalog_and_server_reported_sensitivity(self):
        res = parameters.compute_parameters(
            "mysql",
            (8, 4, 11),
            rows=[
                ("vsql_rest.jwt_secret", "jwt-raw-008"),
                ("vsql_sys_var_sensitive_test.api_token", "tok-raw-009"),
                ("custom_ext.api_token", "custom-col-row", True),
                ("custom_ext.from_info", "custom-col-info"),
                ("custom_ext.from_meta", "custom-col-meta"),
                ("custom_ext.from_arg", "custom-arg-val"),
            ],
            info_rows=[
                ("custom_ext.from_info", "DYNAMIC", "", "", "", "", "", "", "1"),
            ],
            metadata_rows=[
                ("custom_ext.from_meta", "GLOBAL", "VARCHAR", "", "", "doc", True),
            ],
            persisted_rows=[],
            flavor="villagesql",
            base="mysql",
            sensitive_names=("custom_ext.from_arg",),
        )
        by_name = {i["name"]: i for i in res["items"]}
        for n in ("vsql_rest.jwt_secret", "vsql_sys_var_sensitive_test.api_token",
                  "custom_ext.api_token", "custom_ext.from_info",
                  "custom_ext.from_meta", "custom_ext.from_arg"):
            self.assertTrue(by_name[n]["sensitive"], n)
            self.assertEqual(by_name[n]["value"], "[redacted]", n)
            self.assertFalse(by_name[n]["truncated"], n)

        m_res = parameters.compute_parameters(
            "mariadb",
            (11, 4, 0),
            catalog_rows=[(
                "custom_mdb.token", "mdb-secret", "COMPILE-TIME", "mdb-default", "GLOBAL",
                "VARCHAR", None, None, None, None, "NO", None, "comment", "BOTH", True,
            )],
        )
        m_item = m_res["items"][0]
        self.assertTrue(m_item["sensitive"])
        self.assertEqual(m_item["value"], "[redacted]")
        self.assertEqual(m_item["default"], "[redacted]")

        def handler(sql, extra_flags=None, timeout=None):
            if sql.endswith("SHOW GLOBAL VARIABLES"):
                return "vsql_sys_var_sensitive_test.api_token\tNULL\ncustom_ext.tok\tNULL\t1\n"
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
        self.assertTrue(rep_items["custom_ext.tok"]["sensitive"])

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
                rows=[("custom_ext.api_token", "cap-secret-333", True)],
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
    def test_extensions_report_redacts_catalog_and_server_reported_sensitive(self):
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
                        "custom_ext.col_secret\tcol-sec-secret\t1\n"
                        "custom_ext.arg_secret\targ-sec-secret\n")
            return ""

        rep = extensions.extensions_report(_StubConn(handler), sensitive_names=("custom_ext.arg_secret",))
        encoded = json.dumps(rep)
        for sec in ("ext-tok-secret", "col-sec-secret", "arg-sec-secret"):
            self.assertNotIn(sec, encoded)
        self.assertIn("Sensitive extension variable values are redacted.", rep["notes"])
        other = {v["name"]: v["value"] for v in rep["other_variables"]}
        self.assertEqual(other["custom_ext.col_secret"], "[redacted]")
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


if __name__ == "__main__":
    unittest.main()
