"""Independent analytical DC benchmarks. Run with python3 power-tests.py."""

import importlib.util
import math
from pathlib import Path
import unittest


spec = importlib.util.spec_from_file_location(
    "power", Path(__file__).resolve().parents[2] / "scripts/integrity-power.py"
)
power = importlib.util.module_from_spec(spec)
spec.loader.exec_module(power)


def trace(ident, a, b, layer=1):
    return {"id": ident, "net": "V", "layer": layer, "a": a, "b": b, "widthMm": 0.5}


def terminal(x, y=0, layer=1, **kw):
    return dict(x=x, y=y, layer=layer, **kw)


class TestDC(unittest.TestCase):
    def setUp(self):
        self.data = {
            "stack": {
                "unit": "mm",
                "layers": [
                    {"kind": "copper", "layerId": 1, "thickness": 0.035, "zIndex": 1},
                    {"kind": "dielectric", "layerId": 5, "thickness": 1.0, "zIndex": 2},
                    {"kind": "copper", "layerId": 2, "thickness": 0.035, "zIndex": 3},
                ],
            },
            "lines": [trace("main", (0, 0), (10, 0))],
            "vias": [],
            "unsupported": [],
        }
        self.rule = {
            "net": "V",
            "sources": [terminal(0, voltageV=3.3)],
            "loads": [terminal(10, currentA=0.1)],
            "maxDropMv": 10,
        }
        self.r10 = 1.7241e-5 * 10 / (0.035 * 0.5)

    def report(self, expected):
        (result,) = power.analyze(self.data, [self.rule])
        self.assertEqual(result["status"], expected, result)
        return result

    def test_straight_track_temperature_and_budget(self):
        for temp in (20, 80):
            self.rule.update(temperatureC=temp)
            r = self.report("passed")
            self.assertAlmostEqual(
                r["worstDropMv"], self.r10 * (1 + 0.00393 * (temp - 20)) * 0.1 * 1000
            )
        self.rule["maxDropMv"] = 0.5
        result = self.report("issues")
        self.assertEqual(
            (result["findings"][0]["code"], result["findings"][0]["x"]),
            ("drop-exceeded", 10),
        )
        self.assertEqual(result["findings"][0]["id"], "main")
        span = result["overBudgetSpans"][0]
        self.assertAlmostEqual(span["a"][0], 10 * 0.5 / result["worstDropMv"])
        self.assertEqual(span["b"], [10, 0])
        self.assertAlmostEqual(span["dropMv"][0], 0.5)

    def test_parallel_sources_and_split_loads(self):
        self.data["lines"].extend([trace("vertical", (5, -5), (5, 5))])
        self.rule["sources"].append(terminal(10, voltageV=3.3))
        self.rule["loads"] = [
            terminal(5, 5, currentA=0.2),
            terminal(5, -5, currentA=0.1),
        ]
        result = self.report("passed")
        # Two source arms of length 5 in parallel carry 0.15 A each.
        self.assertAlmostEqual(
            result["loads"][0]["dropMv"], (0.15 + 0.2) * self.r10 / 2 * 1000
        )
        self.assertAlmostEqual(
            result["loads"][1]["dropMv"], (0.15 + 0.1) * self.r10 / 2 * 1000
        )
        measured = [abs(edge["currentA"]) for edge in result["branches"]]
        for got, expected in zip(sorted(measured), [0.1, 0.15, 0.15, 0.2]):
            self.assertAlmostEqual(got, expected)
        for source in result["sources"]:
            self.assertAlmostEqual(source["suppliedA"], 0.15)

    def test_via_and_mil_units(self):
        self.data["vias"] = [
            {"id": "v1", "net": "V", "viaType": 0, "x": 10, "y": 0, "holeMm": 0.3}
        ]
        self.rule["loads"][0]["layer"] = 2
        self.assertEqual(
            self.report("incomplete")["findings"][0]["code"], "via-plating"
        )
        self.rule["viaPlatingMm"] = 0.025
        self.data["stack"]["unit"] = "mil"
        for layer in self.data["stack"]["layers"]:
            layer["thickness"] /= 0.0254
        result = self.report("passed")
        via_r = 1.7241e-5 * 1.035 / (math.pi * 0.025 * 0.325)
        self.assertAlmostEqual(result["worstDropMv"], (via_r + self.r10) * 0.1 * 1000)
        self.assertAlmostEqual(result["branches"][0]["resistanceOhm"], via_r)
        self.data["vias"][0]["viaType"] = 1
        self.assertEqual(self.report("incomplete")["findings"][0]["code"], "via-type")

    def test_uncovered_objects(self):
        for net in ("V", None, ""):
            self.data["unsupported"] = [
                {"net": net, "id": "p", "type": "pour", "layer": 1, "x": 2, "y": 3}
            ]
            result = self.report("incomplete")
            self.assertEqual(result["findings"][0]["id"], "p")
            self.assertIsNone(result["worstDropMv"])
        self.data["unsupported"][0]["net"] = "V2"
        self.report("passed")

    def test_disconnected_and_overlapping(self):
        self.data["lines"].append(trace("island", (9, 0), (11, 0), 2))
        self.rule["loads"][0]["layer"] = 2
        self.assertIn(
            "isolated-load", [f["code"] for f in self.report("incomplete")["findings"]]
        )
        self.data["lines"][1]["layer"] = 1
        self.assertIn(
            "track-overlap", [f["code"] for f in self.report("incomplete")["findings"]]
        )

    def test_voltage_sources_must_agree(self):
        self.rule["sources"].append(terminal(0, voltageV=5))
        self.report("incomplete")

    def test_centerline_t_junction_and_tapped_load(self):
        self.data["lines"].append(trace("tee", (5, 0), (5, 5)))
        self.rule["loads"] = [terminal(5, currentA=0.15), terminal(5, 5, currentA=0.2)]
        result = self.report("passed")
        self.assertAlmostEqual(
            result["loads"][1]["dropMv"], (0.35 + 0.2) * self.r10 / 2 * 1000
        )


if __name__ == "__main__":
    unittest.main()
