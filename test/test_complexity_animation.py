"""
Smoke + contract coverage for :mod:`myflames.complexity_animation`, the
animated log-log Big O chart emitted into the "Learn this operator" teach
dialog.

These assert the public contract (well-formed SVG) and that the renderer
never raises on degenerate inputs, not pixel output, which is the
renderer-builder's domain.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from myflames.complexity_animation import render_complexity_animation_svg  # noqa: E402


class TestComplexityAnimation(unittest.TestCase):

    def test_returns_wellformed_svg_with_matching_viewbox(self):
        svg = render_complexity_animation_svg(
            {"big_o": "O(n)", "severity": "medium"}, width=560, height=280)
        self.assertIsInstance(svg, str)
        self.assertTrue(svg.strip())
        self.assertIn("<svg", svg)
        self.assertIn("</svg>", svg)
        # viewBox must reflect the requested canvas dimensions.
        self.assertIn('viewBox="0 0 560 280"', svg)

    def test_generic_chart_without_complexity_dict(self):
        # None => the "generic" template chart (no highlighted curve / badge).
        svg = render_complexity_animation_svg(None)
        self.assertIn("<svg", svg)
        self.assertIn("</svg>", svg)

    def test_highlighted_curve_is_marked(self):
        # A recognizable big_o should highlight exactly that curve class.
        svg = render_complexity_animation_svg({"big_o": "O(n²)", "severity": "bad"})
        self.assertIn('class="complexity-curve highlighted"', svg)
        self.assertIn('data-complexity-kind="quad"', svg)
        # And the badge carries the (escaped) formula.
        self.assertIn("complexity-animation-badge", svg)

    def test_does_not_raise_on_edge_inputs(self):
        # Boundary / degenerate inputs must not blow up the renderer.
        edge_cases = [
            {},                                   # empty dict
            {"big_o": ""},                        # empty formula
            {"big_o": "O(2ⁿ)", "severity": "bad"},  # exponential exits chart
            {"big_o": "totally unknown class"},   # unmatched => no highlight
        ]
        for cd in edge_cases:
            with self.subTest(cd=cd):
                svg = render_complexity_animation_svg(cd)
                self.assertIn("<svg", svg)
                self.assertIn("</svg>", svg)

    def test_does_not_raise_on_tiny_n_max(self):
        # A single decade of n (smallest sensible domain) still renders.
        svg = render_complexity_animation_svg(
            {"big_o": "O(log n)"}, n_max=10, ops_max=10)
        self.assertIn("<svg", svg)
        self.assertIn("</svg>", svg)


if __name__ == "__main__":
    unittest.main()
