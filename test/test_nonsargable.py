"""
Tests for the non-sargable join-predicate rule.

Covers:
  * ``parser._detect_nonsargable_joins`` matches against the function set
    with column references AND rejects constant-only calls.
  * ``analyze_plan`` exposes the ``nonsargable_joins`` list and emits a
    first-priority warning + suggestion pair when hits exist.
  * ``glossary._pick_primary_issue`` promotes non-sargable joins above
    every other finding.
  * ``glossary.lookup("non-sargable")`` returns the new glossary entry.
  * End-to-end fixture check on ``mariadb-explain-block-nl-join.json``
    (the live-captured fixture whose join uses ``CONVERT(CONCAT(...))``).
"""
import os
import sys
import unittest

TEST_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(TEST_DIR)
sys.path.insert(0, REPO_DIR)

from myflames.parser import (
    parse_explain,
    analyze_plan,
    _detect_nonsargable_joins,
    _NONSARGABLE_RE,
)
from myflames.glossary import _pick_primary_issue, lookup, generate_executive_summary


BNL_FIXTURE = os.path.join(TEST_DIR, "mariadb-explain-block-nl-join.json")
HASH_JOIN_FIXTURE = os.path.join(TEST_DIR, "mysql-explain-hash-join.json")


def _load(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------------------
# Regex-level tests: _NONSARGABLE_RE recognises column-wrapping function calls
# ---------------------------------------------------------------------------

class TestNonsargableRegex(unittest.TestCase):
    """The regex must match function(column) but NOT function(literal)."""

    def _hit(self, text):
        m = _NONSARGABLE_RE.search(text)
        return m.group(1).upper() if m else None

    def test_concat_on_column(self):
        self.assertEqual(self._hit("CONCAT(o.user_id, 'x')"), "CONCAT")

    def test_concat_on_qualified_column(self):
        self.assertEqual(self._hit("concat(a.id) = concat(b.user_id)"), "CONCAT")

    def test_lower_on_column(self):
        self.assertEqual(self._hit("LOWER(u.email) = 'a@b'"), "LOWER")

    def test_date_on_column(self):
        self.assertEqual(self._hit("DATE(o.created_at)"), "DATE")

    def test_cast_on_column(self):
        self.assertEqual(self._hit("CAST(o.user_id AS CHAR)"), "CAST")

    def test_convert_on_column(self):
        self.assertEqual(self._hit("convert(t1.d using utf8mb4)"), "CONVERT")

    def test_concat_on_literal_does_not_match(self):
        """Constant-only function calls are compile-time foldable and do NOT
        break sargability, so the regex should skip them."""
        self.assertIsNone(self._hit("CONCAT('u', 'v')"))

    def test_date_on_literal_does_not_match(self):
        self.assertIsNone(self._hit("DATE('2024-01-01')"))

    def test_plain_equality_does_not_match(self):
        self.assertIsNone(self._hit("u.id = o.user_id"))

    def test_function_without_column_does_not_match(self):
        self.assertIsNone(self._hit("now() = now()"))


# ---------------------------------------------------------------------------
# _detect_nonsargable_joins tree walk
# ---------------------------------------------------------------------------

def _make_fake_node(operation="Inner hash join", access="join",
                    condition="", hash_condition=None, children=None):
    """Build a minimal node dict shaped like parser.parse_node output."""
    return {
        "short_label": operation[:40],
        "folded_label": operation,
        "full_label": operation,
        "details": {
            "operation": operation,
            "access_type": access,
            "condition": condition,
            "hash_condition": hash_condition or [],
        },
        "self_time": 0,
        "total_time": 0,
        "rows": 0,
        "loops": 1,
        "children": children or [],
    }


class TestDetectNonsargableJoins(unittest.TestCase):

    def test_keyed_hash_join_is_not_reported(self):
        """MySQL hash joins put the equijoin key in hash_condition[] and hash
        each row's key once, so a function in it is O(outer + inner), not a
        comparison of every row pair: not a non-sargable finding."""
        root = _make_fake_node(
            operation="Inner hash join (concat('u', o.user_id) = concat('u', u.id))",
            hash_condition=["(concat('u', o.user_id) = concat('u', u.id))"],
        )
        self.assertEqual(_detect_nonsargable_joins(root), [])

    def test_detects_concat_in_hash_join_without_equijoin(self):
        """A hash join with no equijoin condition compares every row pair
        against its extra conditions, so a function there is reported."""
        root = _make_fake_node(
            operation="Inner hash join (no condition), extra conditions: "
                      "(concat('u', o.user_id) = concat('u', u.id))",
        )
        hits = _detect_nonsargable_joins(root)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["function"], "CONCAT")

    def test_detects_cast_in_condition(self):
        root = _make_fake_node(
            operation="Nested loop inner join",
            condition="CAST(o.user_id AS CHAR) = u.id",
        )
        hits = _detect_nonsargable_joins(root)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["function"], "CAST")

    def test_no_hit_on_plain_join(self):
        root = _make_fake_node(
            operation="Nested loop inner join",
            condition="u.id = o.user_id",
        )
        self.assertEqual(_detect_nonsargable_joins(root), [])

    def test_no_hit_on_constant_only_concat(self):
        root = _make_fake_node(
            operation="Inner hash join (a = concat('x', 'y'))",
        )
        self.assertEqual(_detect_nonsargable_joins(root), [])

    def test_deduplicates_same_predicate(self):
        """If two nodes carry the same non-sargable predicate, only emit
        one hit — otherwise the warning becomes noisy."""
        inner = _make_fake_node(
            operation="Table scan [users]", access="table",
            condition="LOWER(u.email) = 'x'",
        )
        outer = _make_fake_node(
            operation="Nested loop inner join",
            condition="LOWER(u.email) = 'x'",
            children=[inner],
        )
        hits = _detect_nonsargable_joins(outer)
        # Only the join-node context counts; the outer hit is enough.
        self.assertEqual(len(hits), 1)

    def test_returns_short_label(self):
        root = _make_fake_node(
            operation="Nested loop inner join",
            condition="DATE(o.created_at) = u.last_login",
        )
        hits = _detect_nonsargable_joins(root)
        self.assertTrue(hits[0]["short_label"])


# ---------------------------------------------------------------------------
# analyze_plan integration
# ---------------------------------------------------------------------------

class TestAnalyzePlanNonsargable(unittest.TestCase):

    def test_nonsargable_key_present(self):
        root = parse_explain(_load(HASH_JOIN_FIXTURE))
        a = analyze_plan(root)
        self.assertIn("nonsargable_joins", a)
        self.assertIsInstance(a["nonsargable_joins"], list)

    @unittest.skipUnless(os.path.exists(BNL_FIXTURE), "BNL fixture missing")
    def test_mariadb_bnl_fixture_fires_rule(self):
        """The live-captured MariaDB BNL fixture uses
        ``t1.d = convert(concat('r', t2.y) using utf8mb4)`` which is
        doubly non-sargable (CONCAT + CONVERT on the join column)."""
        root = parse_explain(_load(BNL_FIXTURE))
        a = analyze_plan(root)
        self.assertTrue(
            a["nonsargable_joins"],
            "expected non-sargable join detected on BNL fixture",
        )
        # The warning must lead the list (priority order matters).
        self.assertTrue(
            a["warnings"][0].startswith("Non-sargable join predicate"),
            "non-sargable warning should be the first warning: " + a["warnings"][0],
        )

    @unittest.skipUnless(os.path.exists(BNL_FIXTURE), "BNL fixture missing")
    def test_executive_summary_leads_with_rewrite(self):
        root = parse_explain(_load(BNL_FIXTURE))
        a = analyze_plan(root)
        summary = generate_executive_summary(root, a)
        # Wording sharpened: a functional index on the exact expression CAN be
        # used, so the claim is now scoped to "no regular index".
        self.assertIn("no regular index can be used", summary.lower())

    @unittest.skipUnless(os.path.exists(BNL_FIXTURE), "BNL fixture missing")
    def test_primary_issue_is_nonsargable(self):
        root = parse_explain(_load(BNL_FIXTURE))
        a = analyze_plan(root)
        kind, _ = _pick_primary_issue(a)
        self.assertEqual(kind, "nonsargable_join")


# ---------------------------------------------------------------------------
# Glossary entry
# ---------------------------------------------------------------------------

class TestSargableGlossaryEntry(unittest.TestCase):

    def test_lookup_sargable(self):
        entry = lookup("sargable")
        self.assertIsNotNone(entry)
        self.assertIn("function", entry["technical"].lower())

    def test_lookup_non_sargable_alias(self):
        self.assertIsNotNone(lookup("non-sargable"))
        self.assertIsNotNone(lookup("nonsargable"))

    def test_entry_has_all_tiers(self):
        entry = lookup("sargable")
        for tier in ("short", "technical", "newcomer"):
            self.assertTrue(entry.get(tier, "").strip(),
                            "sargable entry missing {}".format(tier))


if __name__ == "__main__":
    unittest.main()
