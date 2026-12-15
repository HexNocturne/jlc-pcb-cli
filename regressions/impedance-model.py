"""Independent numerical references and coverage regression; run with Python + NumPy."""

import runpy
import unittest
from math import pi, sqrt, tanh
from pathlib import Path

MODULE = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/integrity-impedance.py")
)
solve = MODULE["solve"]
analyze = MODULE["analyze"]


def elliptic_k(k):
    """Complete elliptic integral from arithmetic-geometric mean."""
    a, b = 1.0, sqrt(1 - k * k)
    while abs(a - b) > 1.0e-14:
        a, b = (a + b) / 2, sqrt(a * b)
    return pi / (2 * a)


def cohn(w, h, dk, gap=None):
    k = tanh(pi * w / (2 * h))
    if gap is not None:
        k /= tanh(pi * (w + gap) / (2 * h))
    odd = 376.730313668 / (4 * sqrt(dk)) * elliptic_k(sqrt(1 - k * k)) / elliptic_k(k)
    return odd if gap is None else 2 * odd


class Fields(unittest.TestCase):
    def compare(self, value, independent, rel):
        print(
            f"{self._testMethodName}  field={value:.4f} Ω  reference={independent:.4f} Ω"
        )
        self.assertLess(abs(value - independent) / independent, rel)

    def test_thin_microstrip(self):
        # Steer, Microwave and RF Design II, example 5.6.1 (w/h=1, er=10).
        self.compare(solve(0.5, None, 0, (), ((0.5, 10),), 26), 48.6, 0.025)

    def test_coupled_microstrip(self):
        # Same worked example: odd-mode 37 ohms, differential 2 * 37.
        self.compare(solve(0.5, 0.25, 0, (), ((0.5, 10),), 26), 74.0, 0.025)

    def test_symmetric_stripline(self):
        material = ((0.2, 4.0),)
        self.compare(
            solve(0.2, None, 0, material, material, 26), cohn(0.2, 0.4, 4), 0.025
        )

    def test_coupled_stripline(self):
        material = ((0.2, 4.0),)
        self.compare(
            solve(0.2, 0.1, 0, material, material, 26), cohn(0.2, 0.4, 4, 0.1), 0.025
        )

    def test_asymmetric_wide_strip(self):
        # Wide-plate limit: sum independent top and bottom capacitances.
        w, ha, hb, ea, eb = 16.0, 0.1, 0.2, 3.0, 5.0
        reference = 376.730313668 / (w * sqrt((1 / ha + 1 / hb) * (ea / ha + eb / hb)))
        self.compare(
            solve(w, None, 0.035, ((ha, ea),), ((hb, eb),), 26), reference, 0.025
        )

    def test_coating_and_reflection(self):
        a, b = ((0.12, 3.7),), ((0.19, 4.3), (0.07, 4.1))
        z = solve(0.3, 0.2, 0.035, a, b, 26)
        self.assertAlmostEqual(z, solve(0.3, 0.2, 0.035, b, a, 26), places=7)
        uncovered = solve(0.3, None, 0.035, (), a, 26)
        coated = solve(0.3, None, 0.035, (), a, 26, (0.02, 3.5))
        self.assertLess(coated, uncovered)


def line(id_, net, x0, x1, y, w=0.3):
    return {"id": id_, "net": net, "layer": 1, "a": [x0, y], "b": [x1, y], "widthMm": w}


class Geometry(unittest.TestCase):
    def setUp(self):
        stack = {
            "unit": "mm",
            "layers": [
                {"kind": "copper", "thickness": 0.035, "zIndex": 1, "layerId": 1},
                {
                    "kind": "dielectric",
                    "thickness": 0.2,
                    "permittivity": 4.2,
                    "zIndex": 2,
                    "layerId": 361,
                },
                {"kind": "copper", "thickness": 0.035, "zIndex": 3, "layerId": 2},
            ],
        }
        self.board = {
            "stack": stack,
            "lines": [
                line("p", "P", 0, 10, 0),
                line("n0", "N", 5, 0, 0.42),
                line("n1", "N", 10, 5, 0.55),
            ],
        }
        self.rule = {
            "pair": ["P", "N"],
            "targetOhm": 90,
            "tolerancePercent": 45,
            "referenceNet": "GND",
            "references": {"1": [2]},
            "surfaceCoating": "bare",
        }
        self.board["referenceEvidence"] = {
            l["id"]: {"2": {"net": "GND", "continuous": True}}
            for l in self.board["lines"]
        }

    def report(self):
        return analyze(self.board, [self.rule])[0]

    def test_spacing_change_and_position(self):
        r = self.report()
        self.assertEqual(r["status"], "passed")
        self.assertEqual(r["edgeGapsMm"], [0.12, 0.25])
        self.assertEqual(r["geometryChanges"][0]["at"], [5.0, 0.0])
        self.assertEqual(len(r["sections"]), 2)
        self.assertLess(
            r["sections"][0]["estimatedOhm"], r["sections"][1]["estimatedOhm"]
        )

    def test_width_change_and_violation(self):
        self.rule.pop("pair")
        self.rule.update(net="P", targetOhm=50, tolerancePercent=15)
        self.board["lines"] = [
            line("p", "P", 0, 5, 0, 0.35),
            line("n0", "P", 5, 10, 0, 0.08),
        ]
        r = self.report()
        self.assertEqual(r["status"], "issues")
        self.assertEqual(r["geometryChanges"][0]["at"], [5.0, 0.0])
        self.assertEqual(r["sections"][-1]["ids"], ["n0"])

    def test_pair_width_readback_rounding(self):
        partner = self.board["lines"][1]
        partner["widthMm"] = 0.29999946
        result = self.report()
        self.assertEqual(result["status"], "passed")
        section = result["sections"][0]
        self.assertEqual(section["widthMm"], 0.3)
        self.assertEqual(section["pairWidthMm"], partner["widthMm"])
        self.assertAlmostEqual(section["symmetricModelWidthMm"], 0.29999973)
        partner["widthMm"] = 0.299998
        self.assertEqual(self.report()["status"], "incomplete")
        partner["widthMm"] = 0.30000054
        partner["a"][1] = partner["b"][1] = 0.3
        self.assertEqual(self.report()["status"], "issues")

    def test_extra_negative_tail(self):
        self.board["lines"][2]["a"] = [13, 0.55]
        r = self.report()
        self.assertEqual(r["status"], "incomplete")
        self.assertTrue(
            any(
                s.get("net") == "N"
                and s.get("reason") == "no overlapping parallel partner"
                for s in r["sections"]
            )
        )

    def test_unknown_and_broken_returns(self):
        self.board["referenceEvidence"]["p"]["2"]["continuous"] = None
        self.assertEqual(self.report()["status"], "incomplete")
        self.board["referenceEvidence"]["p"]["2"]["continuous"] = False
        self.assertEqual(self.report()["status"], "issues")

    def test_unknown_coating_and_cross_section(self):
        del self.rule["surfaceCoating"]
        self.assertEqual(self.report()["status"], "incomplete")
        self.board["stack"]["layers"].append(
            {
                "kind": "other",
                "layerType": "TOP_SOLDER_MASK",
                "thickness": 0.015,
                "permittivity": 3.4,
            }
        )
        self.assertEqual(self.report()["status"], "passed")
        self.board["lines"][1]["widthMm"] = 0.25
        self.assertEqual(self.report()["status"], "incomplete")
        self.board["lines"][1]["widthMm"] = 0.3
        self.board["vias"] = [
            {"id": "v", "net": "P", "x": 0, "y": 0, "holeMm": 0.3, "viaType": "through"}
        ]
        self.assertEqual(self.report()["status"], "incomplete")


if __name__ == "__main__":
    unittest.main(verbosity=2)
