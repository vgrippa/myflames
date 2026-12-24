"""Editor and account reviews expire across sleep and cannot replay a decline.

Use the existing fake clients; classification, review tokens, policy and audit
remain production code. No database server is contacted.
"""
import unittest
from unittest import mock

import test_accounts_api as account_fixtures
import test_editor_session as editor_fixtures
from myflames import accounts_api, editor_session as ed


class EditorTokenExpiryTests(unittest.TestCase):
    def setUp(self):
        self.registry = ed.EditorSessions(reap_every=0)
        self.addCleanup(self.registry.close)
        self.monotonic = 100.0
        self.wall = 10000.0
        for name, clock in (("monotonic", lambda: self.monotonic), ("time", lambda: self.wall)):
            patcher = mock.patch.object(ed.time, name, side_effect=clock)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_one_hour_sleep_expires_token(self):
        token = self.registry.issue_token("review")
        self.monotonic += 1
        self.wall += 3600
        self.assertFalse(self.registry.take_token(token, "review"))

    def test_each_clock_expires_at_the_original_five_minute_boundary(self):
        self.assertEqual(ed.TOKEN_TTL, 300)
        for clock in ("monotonic", "wall"):
            for elapsed, valid in ((299, True), (300, False)):
                with self.subTest(clock=clock, elapsed=elapsed):
                    token = self.registry.issue_token("review")
                    setattr(self, clock, getattr(self, clock) + elapsed)
                    self.assertEqual(self.registry.take_token(token, "review"), valid)
                    self.assertFalse(self.registry.take_token(token, "review"))

    def test_wrong_digest_still_consumes_token(self):
        token = self.registry.issue_token("review")
        self.assertFalse(self.registry.take_token(token, "different review"))
        self.assertFalse(self.registry.take_token(token, "review"))

    def test_issuing_after_sleep_prunes_old_tokens(self):
        old = self.registry.issue_token("old")
        self.monotonic += 1
        self.wall += 3600
        current = self.registry.issue_token("current")
        self.assertNotIn(old, self.registry.tokens)
        self.assertTrue(self.registry.take_token(current, "current"))

    def test_capacity_keeps_the_latest_250_before_adding_next_token(self):
        tokens = [self.registry.issue_token(str(index)) for index in range(501)]
        self.assertEqual(len(self.registry.tokens), 501)
        latest = self.registry.issue_token("latest")
        self.assertEqual(list(self.registry.tokens), tokens[-250:] + [latest])
        self.assertFalse(self.registry.take_token(tokens[0], "0"))
        self.assertTrue(self.registry.take_token(tokens[-1], "500"))

    def test_invalid_decline_precedes_every_policy_action(self):
        for action in ("allow", "confirm", "refuse"):
            for decline in (None, "yes", "false", 0, 1, [], {}):
                with self.subTest(action=action, decline=decline):
                    token = self.registry.issue_token("review")
                    audit = mock.Mock()
                    with self.assertRaisesRegex(ValueError, "decline must be a boolean"):
                        ed._gate(self.registry, {"action": action},
                                 {"decline": decline, "confirmed": True, "confirm_token": token},
                                 "review", audit, ["SET @x = 1"], ["SET @x = 1"], "test", {})
                    audit.outcome.assert_not_called()
                    self.assertTrue(self.registry.take_token(token, "review"))

    def test_decline_revokes_before_audit_even_if_policy_or_digest_changed(self):
        for action in ("allow", "confirm", "refuse"):
            with self.subTest(action=action):
                token = self.registry.issue_token("original review")
                audit = mock.Mock()

                def record_decline(*args, **kwargs):
                    self.assertNotIn(token, self.registry.tokens)
                    return "audit-id"

                audit.outcome.side_effect = record_decline
                response = ed._gate(self.registry, {"action": action},
                                    {"decline": True, "confirmed": True, "confirm_token": token},
                                    "changed review", audit, ["SET @x = 1"], ["SET @x = 1"], "test", {})
                self.assertEqual(response["status"], "declined")
                self.assertEqual(response["audit_id"], "audit-id")
                self.assertFalse(self.registry.take_token(token, "original review"))

    def test_decline_without_a_usable_token_still_sends_nothing(self):
        for token in (None, [], {}, 1, "unknown"):
            with self.subTest(token=token):
                response = ed._gate(self.registry, {"action": "allow"},
                                    {"decline": True, "confirm_token": token},
                                    "review", None, ["SELECT 1"], [], "test", {})
                self.assertEqual(response["status"], "declined")


class EditorDeclineApiTests(unittest.TestCase):
    engine = "mysql"
    setUp = editor_fixtures.ProcessTests.setUp
    call = editor_fixtures.ProcessTests.call

    def test_non_boolean_decline_with_valid_confirmation_never_starts_a_client(self):
        sql = "SET @x = 1"
        asked = self.call("/api/editor/run", sql=sql)
        self.assertEqual(asked["status"], "needs_confirmation")
        token = asked["confirmation"]["token"]
        for decline in (None, "yes", "false", 0, 1, [], {}):
            with self.subTest(decline=decline):
                with self.assertRaisesRegex(ValueError, "decline must be a boolean"):
                    self.call("/api/editor/run", sql=sql, confirmed=True, confirm_token=token, decline=decline)
                self.processes.assert_not_called()
                self.assertIsNone(self.registry.get("tab1"))

    def test_declined_token_cannot_execute_the_original_write(self):
        sql = "SET @x = 1"
        asked = self.call("/api/editor/run", sql=sql)
        token = asked["confirmation"]["token"]
        declined = self.call("/api/editor/run", sql=sql, decline=True, confirm_token=token)
        self.assertEqual(declined["status"], "declined")
        replay = self.call("/api/editor/run", sql=sql, confirmed=True, confirm_token=token)
        self.assertEqual(replay["status"], "needs_confirmation")
        self.assertNotEqual(replay["confirmation"]["token"], token)
        self.processes.assert_not_called()
        self.assertIsNone(self.registry.get("tab1"))

    def test_boolean_false_keeps_confirmed_execution_working(self):
        sql = "SET @x = 1"
        asked = self.call("/api/editor/run", sql=sql)
        result = self.call("/api/editor/run", sql=sql, decline=False, confirmed=True,
                           confirm_token=asked["confirmation"]["token"])
        self.assertEqual(result["status"], "complete")


class AccountsPlanExpiryTests(unittest.TestCase):
    call = account_fixtures.AccountsApiTest.call

    def setUp(self):
        account_fixtures.AccountsApiTest.setUp(self)
        self.monotonic = 100.0
        self.wall = 10000.0
        for name, clock in (("monotonic", lambda: self.monotonic), ("time", lambda: self.wall)):
            patcher = mock.patch.object(accounts_api.time, name, side_effect=clock)
            patcher.start()
            self.addCleanup(patcher.stop)

    def plan(self):
        return self.call('/api/accounts/plan', connection=account_fixtures.CONNECTION,
                         operation='create', user='t_api', host='%', random_password=True)

    def test_one_hour_sleep_expires_plan_before_connecting_or_writing(self):
        plan = self.plan()
        self.opened[:] = []
        self.monotonic += 1
        self.wall += 3600
        with self.assertRaisesRegex(ValueError, 'expired or is unknown'):
            self.call('/api/accounts/apply', connection=account_fixtures.CONNECTION,
                      plan_id=plan['plan_id'], expect=plan['expect'], confirmed=True)
        self.assertEqual(self.opened, [])
        self.assertEqual(self.conn.stdin, [])
        self.assertNotIn(plan['plan_id'], self.workspace._account_plans)

    def test_each_clock_expires_at_the_original_thirty_minute_boundary(self):
        self.assertEqual(accounts_api.PLAN_TTL_SECONDS, 1800)
        for clock in ('monotonic', 'wall'):
            with self.subTest(clock=clock):
                plan = self.plan()
                setattr(self, clock, getattr(self, clock) + 1799)
                entry = accounts_api._recall(plan['plan_id'], plan['connection_identity'], self.workspace)
                self.assertEqual(entry['expect'], plan['expect'])
                setattr(self, clock, getattr(self, clock) + 1)
                with self.assertRaisesRegex(ValueError, 'expired or is unknown'):
                    accounts_api._recall(plan['plan_id'], plan['connection_identity'], self.workspace)

    def test_new_plan_prunes_reviews_that_expired_during_sleep(self):
        old = self.plan()
        self.monotonic += 1
        self.wall += 3600
        current = self.plan()
        self.assertEqual(list(self.workspace._account_plans), [current['plan_id']])
        with self.assertRaisesRegex(ValueError, 'expired or is unknown'):
            accounts_api._recall(old['plan_id'], old['connection_identity'], self.workspace)

    def test_typed_name_retry_cannot_restore_a_plan_after_sleep(self):
        plan = self.plan()
        entry = accounts_api._recall(plan['plan_id'], plan['connection_identity'], self.workspace, consume=True)
        self.monotonic += 1
        self.wall += 3600
        accounts_api._retry(plan['plan_id'], entry, self.workspace)
        with self.assertRaisesRegex(ValueError, 'expired or is unknown'):
            accounts_api._recall(plan['plan_id'], plan['connection_identity'], self.workspace)

    def test_typed_name_retry_preserves_original_expiry(self):
        plan = self.plan()
        entry = accounts_api._recall(plan['plan_id'], plan['connection_identity'], self.workspace, consume=True)
        self.wall += 1799
        accounts_api._retry(plan['plan_id'], entry, self.workspace)
        accounts_api._recall(plan['plan_id'], plan['connection_identity'], self.workspace)
        self.wall += 1
        with self.assertRaisesRegex(ValueError, 'expired or is unknown'):
            accounts_api._recall(plan['plan_id'], plan['connection_identity'], self.workspace)

    def test_expiry_metadata_counts_toward_retained_plan_budget(self):
        plan = self.plan()
        entry = self.workspace._account_plans[plan['plan_id']]
        data = {key: value for key, value in entry.items() if key != '_expiry'}
        self.assertGreater(entry['_retained_bytes'], accounts_api._entry_size(data))
        with mock.patch.object(accounts_api, 'MAX_PLAN_BYTES', accounts_api._entry_size(data)):
            with self.assertRaisesRegex(ValueError, 'too large'):
                accounts_api._entry_size(entry)


if __name__ == '__main__':
    unittest.main()
