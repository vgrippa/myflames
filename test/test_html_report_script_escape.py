"""Embedded JSON in the exported HTML report never carries characters that
break a script block, and the payloads still round-trip to the exact plan
text (SA2-1: a table name or alias holding ``</script><img ...>`` must stay
inert data).
"""
import json
import re
import unittest

from myflames.output_html_report import _sanitize_for_jsonld, render_html_report

HOSTILE = "users</script><img src=x onerror=alert(1)>"
ALIAS = "</script><img src=x onerror=alert(2)>"


def _hostile_plan():
    return json.dumps({
        "operation": "Nested loop inner join",
        "inputs": [
            {
                "operation": "Table scan on " + HOSTILE,
                "access_type": "table",
                "table_name": HOSTILE,
                "rows": 100,
            },
            {
                "operation": "Index lookup on orders using idx (id = t.id)",
                "access_type": "index",
                "table_name": "orders",
                "index_name": "idx",
                "rows": 5,
            },
        ],
    })


_QUERY = "SELECT u.name AS `%s` FROM %s u JOIN orders o ON u.id = o.user_id" % (ALIAS, HOSTILE)


def _script_payloads(document):
    """Return the text of the non-static script embeddings: the JSON-LD
    sidecar and the three ``window.__MYFLAMES_*`` assignments."""
    jsonld = re.search(
        r'<script type="application/ld\+json">\n(.*?)\n  </script>',
        document, re.DOTALL)
    payloads = {"jsonld": jsonld.group(1)} if jsonld else {}
    for name in ("TEACH_HOOKS", "COMPLEXITY", "COMPLEXITY_CHARTS"):
        match = re.search(
            r"window\.__MYFLAMES_%s = (.*?);</script>" % name,
            document, re.DOTALL)
        if match:
            payloads[name] = match.group(1)
    return payloads


class TestScriptEmbeddingEscape(unittest.TestCase):
    def test_sanitize_escapes_script_breakers_and_round_trips(self):
        payload = {
            "plain": "a < b & c > d",
            "hostile": HOSTILE,
            "alias": ALIAS,
            "separators": "line\u2028para\u2029end",
            "comment": "<!-- comment -->",
        }
        text = _sanitize_for_jsonld(payload)
        for raw in ("<", ">", "&", "\u2028", "\u2029", "</script", "<!--"):
            self.assertNotIn(raw, text)
        self.assertEqual(json.loads(text), payload)

    def test_report_payloads_hold_hostile_names_inertly(self):
        for hidden in (False, True):
            with self.subTest(hide_literals=hidden):
                document = render_html_report(
                    _hostile_plan(), view_type="flamegraph",
                    query_text=_QUERY, hide_literals=hidden)
                # Hostile markup never appears as raw HTML anywhere.
                self.assertNotIn("<img src=x", document)
                payloads = _script_payloads(document)
                self.assertEqual(
                    sorted(payloads),
                    ["COMPLEXITY", "COMPLEXITY_CHARTS", "TEACH_HOOKS", "jsonld"])
                for name, text in payloads.items():
                    with self.subTest(payload=name):
                        # No raw markup or script terminator inside the JSON.
                        for raw in ("<", ">", "&", "</script"):
                            self.assertNotIn(raw, text)
                        json.loads(text)
                hooks = json.loads(payloads["TEACH_HOOKS"])
                notes = [h.get("note", "") for h in hooks]
                # Identifiers are not anonymized by hide_literals, so the
                # hostile table name must round-trip verbatim in both modes
                # and stay inert data (the browser suite covers execution).
                self.assertTrue(
                    any(HOSTILE in note for note in notes),
                    "the hostile table name round-trips verbatim")


class TestReportHardening(unittest.TestCase):
    """The exported report is a self-contained file opened from anywhere
    (file://, a shared drive, a ticket attachment): it must work offline and
    carry no ambient authority into the lesson frame."""

    def _document(self):
        return render_html_report(
            _hostile_plan(), view_type="flamegraph", query_text=_QUERY)

    def test_csp_meta_denies_every_network_request(self):
        document = self._document()
        match = re.search(
            r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">',
            document)
        self.assertIsNotNone(match, "the report carries a CSP meta")
        policy = match.group(1)
        for directive in (
                "default-src 'none'", "connect-src 'none'",
                "form-action 'none'", "base-uri 'none'",
                "script-src 'unsafe-inline'", "style-src 'unsafe-inline'"):
            self.assertIn(directive, policy)
        self.assertNotIn("unsafe-eval", policy)

    def test_lesson_frame_is_sandboxed_without_same_origin(self):
        document = self._document()
        match = re.search(r'<iframe id="teach-dialog-frame"[^>]*>', document)
        self.assertIsNotNone(match, "the lesson frame is emitted")
        tag = match.group(0)
        self.assertIn('sandbox="allow-scripts"', tag)
        self.assertNotIn("allow-same-origin", tag)


if __name__ == "__main__":
    unittest.main()
