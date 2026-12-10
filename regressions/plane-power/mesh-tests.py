"""Independent DC sheet/barrel benchmarks, run with the plane requirements installed."""

import math
from pathlib import Path
import runpy
import unittest

from shapely.geometry import Point, box
from shapely.ops import unary_union


mesh = runpy.run_path(
    str(Path(__file__).resolve().parents[2] / "scripts/plane-mesh.py")
)
solve = mesh["solve"]
LAYERS = {
    1: dict(thicknessMm=0.035, zMm=0.0),
    15: dict(thicknessMm=0.018, zMm=0.3),
    2: dict(thicknessMm=0.035, zMm=1.0),
}


def contacts(x, r, layer):
    return {
        side: dict(net=net, layer=layer, x=x, y=y, radiusMm=r)
        for side, net, y in (("positive", "P", 0), ("negative", "N", 4))
    }


def spec(x1, x2, r=0.5, load_layer=1):
    return dict(
        source=dict(voltageV=3.3, **contacts(x1, r, 1)),
        loads=[
            dict(
                id="load", currentA=1.0, minVoltageV=3.2, **contacts(x2, r, load_layer)
            )
        ],
        temperatureC=20,
        viaPlatingMm=0.025,
        meshMm=0.3,
    )


def narrow_strips():
    # Disk x-boundary coordinate across a 0.04-mm-wide strip lies between
    # sqrt(r^2-(w/2)^2)*cos(pi/96) and r (96-sided numerical electrodes).
    return {
        (net, 1): box(-0.1, y - 0.02, 10.1, y + 0.02) for net, y in (("P", 0), ("N", 4))
    }


def barrel_coupon():
    # Entire connected cap plates lie within their electrode, giving a known
    # exact two-vias-in-parallel network. The intermediate sheet has two
    # separate annular pads, retaining the barrel split at its physical z.
    copper = {}
    vias = []
    for net, y in (("P", 0), ("N", 4)):
        copper[net, 1] = box(-0.9, y - 0.35, 0.9, y + 0.35)
        copper[net, 2] = box(-0.9, y - 0.35, 0.9, y + 0.35)
        copper[net, 15] = unary_union(
            [box(x - 0.22, y - 0.22, x + 0.22, y + 0.22) for x in (-0.5, 0.5)]
        )
        for i, x in enumerate((-0.5, 0.5)):
            vias.append(
                dict(id=net + str(i), net=net, x=x, y=y, holeMm=0.3, layers=[1, 15, 2])
            )
    return copper, vias


class TestSheet(unittest.TestCase):
    def test_two_dimensional_spreading_in_bipolar_coordinates(self):
        # Two electrode circles of radius r, centers at +/-d. The insulated
        # board edge orthogonal to both circles is r_board=sqrt(d^2-r^2).
        # In bipolar coordinates the active sheet is a rectangle of width
        # pi and length 2*acosh(d/r), so R=R_sheet*2*acosh(d/r)/pi.
        radius, d = 1.0, 2.0
        copper = {}
        for net, y in (("P", 0.0), ("N", 4.0)):
            sheet = Point(0, y).buffer(
                math.sqrt(d * d - radius * radius), quad_segs=128
            )
            # Add copper under each ideal contact so its center is on metal.
            copper[net, 1] = unary_union(
                [
                    sheet,
                    box(-2.2, y - 0.1, -1.5, y + 0.1),
                    box(1.5, y - 0.1, 2.2, y + 0.1),
                ]
            )
        s = spec(-d, d, radius)
        s["meshMm"] = 0.1
        out = solve(copper, LAYERS, [], s)
        self.assertEqual(out["status"], "passed", out)
        expected = 1000 * 4 * (1.7241e-5 / 0.035) * math.acosh(d / radius) / math.pi
        self.assertAlmostEqual(
            out["loads"][0]["dropMv"], expected, delta=0.002 * expected
        )

    def test_sheet_bounds_and_direction(self):
        case = spec(0, 10)
        case["loads"][0]["minVoltageV"] = 2.5
        out = solve(narrow_strips(), LAYERS, [], case)
        self.assertEqual(out["status"], "passed", out["findings"])
        (l,) = out["loads"]
        min_x = math.sqrt(0.5**2 - 0.02**2) * math.cos(math.pi / 96)
        r_sheet = 1.7241e-5 / 0.035
        lo = 2 * r_sheet * (10 - 2 * 0.5) / 0.04
        hi = 2 * r_sheet * (10 - 2 * min_x) / 0.04
        self.assertLessEqual(lo - 1e-9, l["dropMv"] / 1000)
        self.assertLessEqual(l["dropMv"] / 1000, hi + 1e-9)
        self.assertAlmostEqual(
            3.3 - l["positiveVoltageV"], l["negativeVoltageV"], places=7
        )
        self.assertLess(out["kclResidualA"], 1e-9)
        self.assertGreaterEqual(len(out["refinements"]), 2)
        for peak in out["fieldPeaks"]:
            if peak["region"] == "copper":
                self.assertAlmostEqual(peak["sheetCurrentAperMm"], 25.0, delta=0.025)

    def test_parallel_barrels_and_threshold(self):
        copper, vias = barrel_coupon()
        case = spec(0, 0, 1.1, 2)
        case["loads"].append(dict(case["loads"][0], id="tap", currentA=0.5))
        expected = 1.5 * 1.7241e-5 / (math.pi * 0.025 * (0.3 + 0.025))
        case["loads"][0]["minVoltageV"] = 3.3 - expected
        out = solve(copper, LAYERS, vias, case)
        self.assertEqual(out["status"], "incomplete", out)
        self.assertEqual([l["status"] for l in out["loads"]], ["incomplete", "passed"])
        for l in out["loads"]:
            self.assertAlmostEqual(l["dropMv"], 1000 * expected, places=8)
        for v in out["viaSegments"]:
            self.assertAlmostEqual(
                v["currentA"], 0.75 if v["net"] == "P" else -0.75, places=8
            )
        self.assertEqual(len(out["viaSegments"]), 8)
        case["loads"][0]["minVoltageV"] += 0.0002
        out = solve(copper, LAYERS, vias, case)
        self.assertEqual(out["status"], "issues", out)
        self.assertEqual([l["status"] for l in out["loads"]], ["issues", "passed"])

    def test_temperature_and_current_scaling(self):
        copper, vias = barrel_coupon()
        case = spec(0, 0, 1.1, 2)
        a = solve(copper, LAYERS, vias, case)
        case["temperatureC"] = 80
        case["loads"][0]["currentA"] = 2
        b = solve(copper, LAYERS, vias, case)
        self.assertEqual(b["status"], "passed", b)
        self.assertAlmostEqual(
            b["loads"][0]["dropMv"] / a["loads"][0]["dropMv"],
            2 * (1 + 60 * 0.00393),
            places=8,
        )

    def test_narrow_slit_never_shorts(self):
        c = narrow_strips()
        c["N", 1] = c["N", 1].difference(box(4.99999, 3.95, 5.00001, 4.05))
        out = solve(c, LAYERS, [], spec(0, 10))
        self.assertEqual(out["status"], "incomplete")
        self.assertIn("open circuit", " ".join(out["findings"]))
        # An oversized electrode cannot silently bridge the insulated slot.
        s = spec(0, 5)
        out = solve(c, LAYERS, [], s)
        self.assertIn("isolated copper", " ".join(out["findings"]))

    def test_optional_voltage_limit_and_idle_load(self):
        copper, vias = barrel_coupon()
        case = spec(0, 0, 1.1, 2)
        case["loads"][0].pop("minVoltageV")
        case["loads"][0]["currentA"] = 0
        out = solve(copper, LAYERS, vias, case)
        self.assertEqual(out["loads"][0]["status"], "computed", out)
        self.assertAlmostEqual(out["loads"][0]["terminalVoltageV"], 3.3)
        self.assertAlmostEqual(out["loads"][0]["dropMv"], 0.0)

    def test_budget_limit(self):
        s = spec(0, 10)
        s["meshMm"] = 0.0002
        out = solve(narrow_strips(), LAYERS, [], s)
        self.assertEqual(out["status"], "incomplete")
        self.assertIn("budget", " ".join(out["findings"]))

    def test_no_shortcut_across_partial_slot(self):
        c = narrow_strips()
        # The two fingers are joined at x=0. A load spanning both at x=10
        # would artificially short the arms despite having a single island.
        c["N", 1] = box(-0.1, 3.8, 10.1, 4.2).difference(box(1, 3.99, 11, 4.01))
        out = solve(c, LAYERS, [], spec(0, 10))
        self.assertIn("local copper cut", " ".join(out["findings"]))


if __name__ == "__main__":
    unittest.main()
