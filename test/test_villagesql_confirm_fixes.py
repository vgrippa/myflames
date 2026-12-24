"""Tests for VillageSQL confirming-pass fixes (C6 dbops, C7 caveat, C8 H3, C9 scrub_pending, parse_sensitive_flag)."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from myflames import connector, dbops, ui, variables, workspace_store  # noqa: E402
from test_villagesql_sensitive import _StubConn, _vsql_global_header_rows  # noqa: E402

C7_CAVEAT = (
    "SET PERSIST writes the value to mysqld-auto.cnf. The server encrypts it there only when it "
    "marks the variable SENSITIVE and a keyring component is loaded; otherwise it is stored in "
    "plain text (for a SENSITIVE variable the server then warns, or refuses when "
    "persist_sensitive_variables_in_plaintext is OFF)."
)


class ParseSensitiveFlagRemovalTests(unittest.TestCase):
    def test_parse_sensitive_flag_removed(self):
        self.assertFalse(hasattr(dbops, "parse_sensitive_flag"))


class NonAsciiKeywordGuardC6Tests(unittest.TestCase):
    @staticmethod
    def _min_cpu(fn, repeat=5):
        best = None
        for _ in range(repeat):
            start = time.process_time()
            fn()
            elapsed = time.process_time() - start
            if best is None or elapsed < best:
                best = elapsed
        return best

    def test_ordinary_nonascii_redact_cost_matches_ascii(self):
        ordinary_ascii = (
            "SELECT o.id, o.total FROM orders o WHERE o.status = 'open' "
            "AND o.created_at >= '2026-12-01' " * 200
        )[:16384]
        ordinary_utf8 = (
            "SELECT id, nome FROM clientes WHERE cidade = 'São Paulo' "
            "AND situação = 'ativo' " * 200
        )[:16384]
        ascii_cpu = self._min_cpu(lambda: dbops.redact(ordinary_ascii))
        utf8_cpu = self._min_cpu(lambda: dbops.redact(ordinary_utf8))
        # Before C6, ordinary non-ASCII text disabled all keyword guards (~8 ms vs ~0.3 ms ASCII).
        self.assertLess(utf8_cpu, max(ascii_cpu * 4.0, 0.002),
                        f"utf8_cpu={utf8_cpu:.6f}s ascii_cpu={ascii_cpu:.6f}s")

    def test_four_re_i_letters_folded_with_one_to_one_offsets(self):
        secret = "tok_nonascii_secret_42"
        cases = (
            ("Var\u0130able 'vsql_rest.jwt_secret' can't be set to the value of '%s'" % secret, secret),
            ("Var\u0131able 'vsql_rest.jwt_secret' can't be set to the value of '%s'" % secret, secret),
            ("ERROR 1231 (42000): São Paulo 'vsql_rest.jwt_secret' value '%s'" % secret, secret),
            ("alter user u IDENT\u0130FIED by '%s'" % secret, secret),
            ("alter user u IDENT\u0131FIED by '%s'" % secret, secret),
            ("VIA auth_plugin U\u017fING '%s'" % secret, secret),
            ("PA\u017fSWORD('%s')" % secret, secret),
            ("SET PA\u017fSWORD = '%s'" % secret, secret),
            ("diagnostic: w\u017frep_sst_auth = '%s'" % secret, secret),
            ("diagnostic: f\u0130le_key_management_filekey = '%s'" % secret, secret),
            ("diagnostic: f\u0131le_key_management_filekey = '%s'" % secret, secret),
            ("diagnostic: \u212aeyring_hashicorp_secret_id = '%s'" % secret, secret),
            ("SET GLOBAL vsql_re\u017ft.jwt_secret = '%s'" % secret, secret),
            # U+0130 before an inventory anchor must preserve 1:1 character offsets for _make_inventory_literal_search.
            ("SELECT '\u0130' AS pad; diagnostic: wsrep_sst_auth = '%s'" % secret, secret),
            ("SELECT '\u0130\u0130\u0130'; SET GLOBAL vsql_rest.jwt_secret = '%s'" % secret, secret),
            ("SELECT '\u0130'; CALL mysql.rd\u017f_set_external_master('u', '%s')" % secret, secret),
            ("SELECT '\u0130'; OPTION_LIST='pa\u017f\u017fword=%s,host=db'" % secret, secret),
        )
        for raw, needle in cases:
            with self.subTest(raw=raw):
                out = dbops.redact(raw)
                self.assertNotIn(needle, out)
                self.assertIn(dbops.REDACTED, out)


class PersistCaveatC7Tests(unittest.TestCase):
    def test_variables_and_config_use_exact_c7_caveat(self):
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
        for name in ("vsql_rest.jwt_secret", "vsql_sys_var_sensitive_test.api_token"):
            plan = variables.plan_change(conn, name, "new-secret", "persist", grants=True)
            self.assertEqual(plan["status"], "ready")
            self.assertIn(C7_CAVEAT, plan["caveats"])
            global_plan = variables.plan_change(conn, name, "new-secret", "global", grants=True)
            self.assertNotIn(C7_CAVEAT, global_plan["caveats"])

        v = variables.read_variable(conn, "vsql_rest.jwt_secret")
        v_po = dict(v, type="boolean", values=["OFF", "ON"],
                    modes=dict(v["modes"], persist_only={"available": True, "reason": None}))
        po_plan = variables.build_plan(v_po, "ON", "persist_only")
        self.assertEqual(po_plan["status"], "ready")
        self.assertIn(C7_CAVEAT, po_plan["caveats"])

        plain_plan = variables.plan_change(conn, "max_connections", "200", "persist", grants=True)
        self.assertNotIn(C7_CAVEAT, plain_plan["caveats"])

        config_tsx = Path(__file__).resolve().parent.parent / "apps" / "workspace" / "src" / "Config.tsx"
        self.assertIn(C7_CAVEAT, config_tsx.read_text(encoding="utf-8"))


class UnexpectedErrorH3NamesC8Tests(unittest.TestCase):
    @staticmethod
    def _logged(payload, message):
        buf = io.StringIO()
        try:
            raise RuntimeError(message)
        except RuntimeError:
            info = sys.exc_info()
        with contextlib.redirect_stderr(buf):
            ui._log_unexpected_error("/api/live/variable/plan", info, payload)
        return buf.getvalue()

    def test_dashed_and_scoped_inventory_names_scrub_value(self):
        secret = "h3ConfirmSecret9f8e7d"
        for name in (
            "vsql-rest.jwt-secret",
            "@@global.vsql_rest.jwt_secret",
            "@@GLOBAL.vsql-rest.jwt-secret",
            "@@persist.vsql_rest.jwt_secret",
            "@@persist_only.vsql-rest.jwt-secret",
            "@@session.vsql-rest.jwt-secret",
            "wsrep-sst-auth",
        ):
            with self.subTest(name=name):
                text = self._logged(
                    {"name": name, "mode": "global", "value": secret},
                    "unexpected failure for %s" % secret,
                )
                self.assertNotIn(secret, text)
                self.assertIn(dbops.REDACTED, text)

                nested = self._logged(
                    {"variable": {"name": name, "requested": secret}},
                    "nested unexpected failure for %s" % secret,
                )
                self.assertNotIn(secret, nested)
                self.assertIn(dbops.REDACTED, nested)

    def test_non_secret_dashed_and_invalid_names_preserve_or_do_not_crash(self):
        text = self._logged(
            {"name": "@@global.max-connections", "mode": "global", "value": "512"},
            "unexpected failure for 512",
        )
        self.assertIn("512", text)
        bad = self._logged(
            {"name": "not a valid\nname!", "mode": "global", "value": "plain_val_123"},
            "unexpected failure for plain_val_123",
        )
        self.assertIn("plain_val_123", bad)


class ScrubPendingFailureC9Tests(unittest.TestCase):
    @staticmethod
    def _run_c9_scenario(fail_mode):
        old_val = "sk-live-OLDOLDOLD-111"
        new_val = "sk-live-NEWNEWNEW-222"
        name = "custom_ext.api_token"
        denied = (
            "ERROR 1227 (42000): Access denied; you need (at least one of) the "
            "SENSITIVE_VARIABLES_OBSERVER privilege(s) for this operation"
        )
        state = {"val": old_val, "observer": True}

        def handler(sql, extra_flags=None, timeout=None):
            if ("SET GLOBAL %s" % name) in sql:
                state.update(val=new_val, observer=False)
                return ""
            if "SHOW GLOBAL VARIABLES" in sql:
                return _vsql_global_header_rows([(name, state["val"])] if state["observer"] else []) + "myflames:session\n"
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
        with tempfile.TemporaryDirectory() as tmp:
            store = workspace_store.WorkspaceStore(Path(tmp) / "ws.db")
            real = store.audit_complete
            calls = []

            def audit_complete(audit_id, fields):
                calls.append(sorted(fields))
                if len(calls) == 1:
                    if fail_mode == "raise":
                        raise sqlite3.OperationalError("database is locked")
                    if fail_mode == "false":
                        return False
                return real(audit_id, fields)

            store.audit_complete = audit_complete
            plan = variables.plan_change(conn, name, new_val, "global", grants=True)
            audit = dbops.AuditTrail(store, "set_global", "ui",
                                     connection={"host": "127.0.0.1", "port": 3306, "user": "root"})
            result = variables.apply_change(
                conn,
                {"name": name, "mode": "global", "requested": new_val},
                plan["expect"],
                decision={"action": "allow", "mode": "allow"},
                confirmed=True,
                audit=audit,
            )
            row = store.audit_records()[0]
            csv_export = dbops.audit_export(store, fmt="csv")["content"]
            json_export = dbops.audit_export(store, fmt="json")["content"]
            return result, calls, row, csv_export, json_export, old_val, new_val

    def test_scrub_failure_carries_redacted_fields_into_completion(self):
        for fail_mode in ("raise", "false"):
            with self.subTest(fail_mode=fail_mode):
                result, calls, row, csv_export, json_export, old_val, new_val = self._run_c9_scenario(fail_mode)
                self.assertEqual(result["status"], "applied_unverified")
                self.assertEqual(len(calls), 2)
                self.assertIn("statements", calls[1])
                self.assertIn("target", calls[1])
                self.assertIn("verified", calls[1])
                self.assertEqual(row["status"], "unknown")
                self.assertEqual(row["statements"], [dbops.REDACTED, dbops.REDACTED])
                self.assertEqual(row["target"]["statement"], dbops.REDACTED)
                self.assertEqual(row["target"]["global_value"], dbops.REDACTED)
                for blob in (json.dumps(result), json.dumps(row), csv_export, json_export):
                    self.assertNotIn(old_val, blob)
                    self.assertNotIn(new_val, blob)

    def test_scrub_failure_then_fail_still_carries_redacted_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = workspace_store.WorkspaceStore(Path(tmp) / "ws.db")
            real = store.audit_complete
            calls = []

            def audit_complete(audit_id, fields):
                calls.append(sorted(fields))
                if len(calls) == 1:
                    raise sqlite3.OperationalError("database is locked")
                return real(audit_id, fields)

            store.audit_complete = audit_complete
            audit = dbops.AuditTrail(store, "set_global", "ui",
                                     connection={"host": "127.0.0.1", "port": 3306, "user": "root"})
            audit.attempt(["SET GLOBAL custom_ext.api_token = 'secret_new'"],
                          target={"statement": "SET GLOBAL custom_ext.api_token = 'secret_new'",
                                  "global_value": "secret_old"},
                          verified=["statement"])
            wrapped = variables._SensitiveAudit(audit)
            self.assertFalse(wrapped.scrub_pending(
                ["SET GLOBAL custom_ext.api_token = 'secret_new'"],
                target={"statement": "SET GLOBAL custom_ext.api_token = 'secret_new'",
                        "global_value": "secret_old"},
                verified=["statement"],
            ))
            wrapped.fail(RuntimeError("unexpected failure with secret_new"))
            row = store.audit_records()[0]
            self.assertEqual(len(calls), 2)
            self.assertEqual(row["statements"], [dbops.REDACTED])
            self.assertEqual(row["target"]["global_value"], dbops.REDACTED)
            self.assertNotIn("secret_old", json.dumps(row))
            self.assertNotIn("secret_new", json.dumps(row))


if __name__ == "__main__":
    unittest.main()
