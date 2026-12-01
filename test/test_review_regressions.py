"""Regression coverage for malformed reports and unit conversion."""
import copy
import json
import os
import re
import unittest
import xml.etree.ElementTree as ET

from myflames.output_bargraph import render_bargraph
from myflames.output_html_report import _sanitize_for_jsonld, render_html_report
from myflames.parser import parse_explain
from myflames.render import render_explain

PLAN = json.dumps({
    "operation": "Filter: (t.id > 0)",
    "actual_last_row_ms": 0.5, "actual_rows": 1, "actual_loops": 1,
    "inputs": [{"operation": "Table scan on t", "actual_last_row_ms": 0.2,
                "actual_rows": 1, "actual_loops": 1}],
})


class TestReportRegressions(unittest.TestCase):
    def test_jsonld_roundtrips_html_delimiters(self):
        payload = {"query": "SELECT '<!-- --> </script><script>alert(1)</script>'"}
        encoded = _sanitize_for_jsonld(payload)
        self.assertEqual(json.loads(encoded), payload)
        self.assertNotIn("<", encoded)
        self.assertNotIn(">", encoded)

    def test_bargraph_truncates_before_escaping(self):
        root = parse_explain(PLAN)
        for char in ['&', '<', '"', "'", '\n']:
            with self.subTest(char=char):
                message = 'x' * 399 + char + 'tail'
                svg = render_bargraph(root, analysis={"node_highlights": [
                    {"short_label": root["short_label"], "message": message}]})
                doc = ET.fromstring(svg)
                annotations = [n.get('data-analysis-msg') for n in doc.iter()
                               if n.get('data-analysis-msg')]
                self.assertEqual(annotations, [message[:400]])

    def test_bargraph_microseconds_preserve_tree_and_scale_totals(self):
        root = parse_explain(PLAN)
        before = copy.deepcopy(root)
        svg = render_bargraph(root, unit_display='µs', total_time=root['total_time'])
        self.assertEqual(root, before)
        doc = ET.fromstring(svg)
        tooltip = next(n.get('data-info') for n in doc.iter()
                       if (n.get('data-info') or '').startswith('Filter:'))
        self.assertIn('Self: 300.0 µs', tooltip)
        self.assertIn('Total: 500.0 µs', tooltip)

    def test_microsecond_bargraph_matches_html_and_programmatic_paths(self):
        output = render_explain(PLAN, 'bargraph')
        self.assertIn('Self: 300.0 µs', output)
        self.assertIn('Total: 500.0 µs', output)
        # The HTML report's bar chart is drawn by the chart bundle from
        # millisecond chart data plus a µs display hint; charts.mjs asserts
        # it prints the same "Self: 300.0 µs" / "Total: 500.0 µs" details
        # (the execution tree's format).
        html = render_html_report(PLAN, view_type='bargraph')
        data = json.loads(re.search(r'<script type="application/json" class="mfc-data">(.*?)</script>',
                                    html, re.S).group(1))
        self.assertEqual(data['display_unit'], 'µs')
        self.assertEqual([(n['self_ms'], n['total_ms']) for n in data['nodes']], [(0.3, 0.5), (0.2, 0.2)])


class TestCompareRegressions(unittest.TestCase):
    def test_repeated_operators_remain_in_html_and_sidecar(self):
        from myflames.output_compare import render_compare
        from myflames.output_compare_sidecar import build_compare_sidecar
        scan = {"operation": "Table scan on t", "table_name": "t", "actual_last_row_ms": 1,
                "actual_rows": 1, "actual_loops": 1}
        plan = {"operation": "Nested loop inner join", "actual_last_row_ms": 5,
                "actual_rows": 1, "actual_loops": 1,
                "inputs": [dict(scan), dict(scan)]}
        after = copy.deepcopy(plan)
        after['inputs'][1]['actual_last_row_ms'] = 2
        after['actual_last_row_ms'] = 6
        before_json, after_json = json.dumps(plan), json.dumps(after)
        sidecar = build_compare_sidecar(before_json, after_json)
        self.assertEqual(len(sidecar['deltas']), 3)
        # Repeated indistinguishable scans cannot establish node identity.
        self.assertEqual(sidecar['summary']['regressions'], 0)
        self.assertEqual(sidecar['summary']['uncertain'], 2)
        repeated = [d for d in sidecar['deltas'] if d['short_label'] == 'Table scan [t]']
        self.assertEqual(len(repeated), 2)
        self.assertEqual([d['self_time_ms']['after'] for d in repeated], [1, 2])
        html = render_compare(before_json, after_json)
        self.assertEqual(html.count('<td>Table scan [t] '), 2)

    def test_removed_duplicate_is_kept(self):
        from myflames.output_compare import _match_nodes
        before = [{'short_label': 'Scan', 'id': i} for i in range(2)]
        after = [dict(before[0])]
        rows = _match_nodes(before, after)
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[1][2])
        self.assertEqual(rows[1][1]['id'], 1)


if __name__ == '__main__':
    unittest.main()
