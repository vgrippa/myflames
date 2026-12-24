"""Declines revoke editor authority early and retain value-free late warnings.

Use real registries, policy decisions and audit persistence. Editor sessions
are constructed without starting a client; no database server is contacted.
"""
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from myflames import dbops, editor_session as ed, ui, variables
from myflames.connection_groups import ProfileReadError
from myflames.review_tokens import ReviewTokens
from myflames.workspace_store import WorkspaceStore


STALE_DECLINE = ("Cancelled. This review had already been used or had expired, "
                 "so check the change's result before retrying.")
MARKER = "private-decline-value-A73"
EDITOR_REQUESTS = (
    ("/api/editor/run", {"sql": "SET @x = 1"}),
    ("/api/editor/commit", {}),
    ("/api/editor/rollback", {}),
    ("/api/editor/open", {"safe_updates": False}),
    ("/api/editor/open", {"safe_updates": True}),
    ("/api/editor/open", {}),
)


class DeclineWorkspaceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = mock.patch.dict(os.environ, {
            "HOME": temp.name, "USERPROFILE": temp.name,
            "MYFLAMES_SECRET_BACKEND": "vault",
        })
        env.start()
        self.addCleanup(env.stop)
        self.workspace = types.SimpleNamespace(
            store=WorkspaceStore(Path(temp.name) / "workspace.sqlite3"))
        self.connection = {"host": "127.0.0.1", "port": 3306, "user": "app"}


class EditorDeclineEntryTests(DeclineWorkspaceTest):
    def setUp(self):
        super().setUp()
        self.registry = ed.EditorSessions(reap_every=0)
        self.workspace.editor = self.registry
        self.addCleanup(self.registry.close)
        self.fill_password = mock.Mock(side_effect=AssertionError("unexpected credential lookup"))
        self.addCleanup(self.fill_password.assert_not_called)

    def call(self, path, **payload):
        payload.setdefault("tab_id", "tab1")
        payload.setdefault("connection", self.connection)
        return ed.api_response(path, payload, self.workspace, self.fill_password)

    def session(self):
        options, identity, safety, name = ed._connection_facts(
            {"connection": self.connection}, self.workspace.store)
        session = ed.EditorSession("tab1", identity, options, name=name,
                                   connection_type=safety["type"], read_only=safety["read_only"])
        self.registry.sessions["tab1"] = session
        return session

    def test_busy_tab_cannot_keep_a_declined_token(self):
        session = self.session()
        session.run = ed.Run([], ed.DEFAULT_LIMIT, {}, "", ed.Offsets(""), "all")
        self.addCleanup(setattr, session, "run", None)
        for path, extra in EDITOR_REQUESTS[:3]:
            with self.subTest(path=path):
                token = self.registry.issue_token("busy review")
                with self.assertRaises(ed.EditorError) as caught:
                    self.call(path, decline=True, confirm_token=token, **extra)
                self.assertEqual(caught.exception.code, "busy")
                self.assertFalse(self.registry.take_token(token, "busy review"))

    def test_ended_session_cannot_keep_a_declined_token(self):
        session = self.session()
        session.ended = True
        for path, extra in EDITOR_REQUESTS[:3]:
            with self.subTest(path=path):
                token = self.registry.issue_token("ended review")
                result = self.call(path, decline=True, confirm_token=token, **extra)
                self.assertEqual(result["status"], "session_ended")
                self.assertFalse(self.registry.take_token(token, "ended review"))

    def test_profile_read_failure_cannot_keep_a_declined_token(self):
        connection = dict(self.connection, profile_id="unreadable-profile")
        for path, extra in EDITOR_REQUESTS:
            with self.subTest(path=path, extra=extra):
                token = self.registry.issue_token("profile review")

                def fail_profile(*args):
                    # Revocation must already have happened when the read starts.
                    self.assertNotIn(token, self.registry.tokens)
                    raise ProfileReadError("profile unavailable")

                with mock.patch.object(self.workspace.store, "get", side_effect=fail_profile) as read:
                    with self.assertRaisesRegex(ProfileReadError, "profile unavailable"):
                        self.call(path, connection=connection, decline=True, confirm_token=token, **extra)
                read.assert_called_once_with("profile", "unreadable-profile")
                self.assertFalse(self.registry.take_token(token, "profile review"))

    def test_non_boolean_decline_revokes_before_rejecting_without_a_session(self):
        for path, extra in EDITOR_REQUESTS:
            for decline in ("yes", "false", None, 0, 1, [], {}):
                with self.subTest(path=path, extra=extra, decline=decline):
                    token = self.registry.issue_token("malformed review")
                    with self.assertRaisesRegex(ValueError, "decline must be a boolean"):
                        self.call(path, decline=decline, confirmed=True, confirm_token=token, **extra)
                    self.assertFalse(self.registry.take_token(token, "malformed review"))
        self.assertEqual(self.workspace.store.audit_records(), [])

    def test_invalid_tab_revokes_before_validation(self):
        for path, extra in EDITOR_REQUESTS:
            with self.subTest(path=path, extra=extra):
                token = self.registry.issue_token("invalid tab review")
                with self.assertRaisesRegex(ValueError, "Pass tab_id"):
                    self.call(path, tab_id=[], decline=True, confirm_token=token, **extra)
                self.assertFalse(self.registry.take_token(token, "invalid tab review"))

    def test_invalid_run_plan_revokes_before_returning(self):
        token = self.registry.issue_token("invalid plan review")
        result = self.call("/api/editor/run", sql="", decline=True, confirm_token=token)
        self.assertEqual(result["status"], "invalid")
        self.assertFalse(self.registry.take_token(token, "invalid plan review"))

    def test_false_or_absent_decline_keeps_token_until_the_normal_gate(self):
        for path, extra in EDITOR_REQUESTS:
            for declined in ({}, {"decline": False}):
                with self.subTest(path=path, extra=extra, declined=declined):
                    token = self.registry.issue_token("kept review")
                    with self.assertRaisesRegex(ValueError, "Pass tab_id"):
                        self.call(path, tab_id=[], confirm_token=token, **dict(extra, **declined))
                    self.assertTrue(self.registry.take_token(token, "kept review"))

    def test_declines_that_bypass_write_gate_still_revoke(self):
        self.session()
        for path, extra in EDITOR_REQUESTS[2:]:
            with self.subTest(path=path, extra=extra):
                token = self.registry.issue_token("review under old policy")
                result = self.call(path, decline=True, confirm_token=token, **extra)
                self.assertEqual(result["status"], "declined")
                self.assertFalse(self.registry.take_token(token, "review under old policy"))


class VariableLateDeclineTests(DeclineWorkspaceTest):
    def review(self, name):
        value = MARKER if dbops.sensitive(name) else "300"
        statement = variables.typed_statement(name, "global", value)
        expect = {"statement": statement, "global_value": value,
                  "persisted_value": value, "before": {"global": value}}
        safety, _ = ui._variable_policy(name, "global", self.connection, self.workspace.store)
        identity = dbops.connection_identity(self.connection, safety)
        expect["connection_identity"] = identity
        details = {"name": name, "mode": "global", "requested": value, "expect": expect}
        registry = ReviewTokens()
        self.workspace.review_tokens = registry
        token = registry.issue("variable", identity, details)
        payload = {"connection": self.connection, "name": name, "mode": "global", "value": value,
                   "expect": dict(expect, review_token=token), "declined": True,
                   "reviewed_statement": statement}
        return registry, token, identity, details, payload

    def test_sensitive_and_ordinary_late_cancel_keep_warning_in_result_and_audit(self):
        for name in ("max_connections", "wsrep_sst_auth", "vsql_rest.jwt_secret"):
            for state in ("consumed", "expired"):
                with self.subTest(name=name, token_state=state):
                    registry, token, identity, details, payload = self.review(name)
                    if state == "consumed":
                        registry.check(token, "variable", identity, details, consume=True)
                    else:
                        registry.wall_clock = lambda: 1e20
                    with mock.patch("myflames.connector.MySQLConnection") as connect:
                        result = ui.api_response("/api/live/variable/apply", payload, self.workspace)
                    connect.assert_not_called()
                    self.assertEqual(result["status"], "declined")
                    self.assertEqual(result["message"], STALE_DECLINE)
                    record = self.workspace.store.audit_records(record_id=result["audit_id"])[0]
                    self.assertEqual(record["status"], "declined")
                    self.assertEqual(record["message"], STALE_DECLINE)
                    self.assertNotIn(token, json.dumps(record))
                    if dbops.sensitive(name):
                        for public in (result, record):
                            text = json.dumps(public)
                            for secret in (MARKER, MARKER.encode().hex(), MARKER.encode().hex().upper()):
                                self.assertNotIn(secret, text)
                            self.assertIn(dbops.REDACTED, text)
                        self.assertEqual(record["statements"], [dbops.REDACTED])

    def test_live_sensitive_decline_keeps_existing_no_send_message(self):
        registry, token, identity, details, payload = self.review("wsrep_sst_auth")
        with mock.patch("myflames.connector.MySQLConnection") as connect:
            result = ui.api_response("/api/live/variable/apply", payload, self.workspace)
        connect.assert_not_called()
        self.assertEqual(result["message"], "Nothing was sent. Values: [redacted].")
        with self.assertRaises(ValueError):
            registry.check(token, "variable", identity, details)
        record = self.workspace.store.audit_records(record_id=result["audit_id"])[0]
        self.assertNotIn(MARKER, json.dumps([result, record]))

    def test_stale_sensitive_summary_ignores_untrusted_free_form_message(self):
        result = variables.unsent_result("wsrep_sst_auth", "global", MARKER, "declined", MARKER,
                                         outcome="declined_stale")
        self.assertEqual(result["message"], STALE_DECLINE)
        self.assertNotIn(MARKER, json.dumps(result))


if __name__ == "__main__":
    unittest.main()
