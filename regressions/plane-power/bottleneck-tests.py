"""Independent positions and units for copper-plane DC constriction screening."""

from math import hypot
from pathlib import Path
import runpy
import unittest

import numpy as np
from shapely.affinity import rotate
from shapely.geometry import Point, box

MODULE = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/plane-bottlenecks.py"))
analyze = MODULE["analyze"]


def inspect(geom, fn, contacts=(), vias=(), pitch=0.5, angle=0, net="VCC"):
    cells = []
    x0, y0, x1, y1 = geom.bounds
    mat = np.array([[np.cos(angle), -np.sin(angle)], [np.sin(angle), np.cos(angle)]])
    for x in np.arange(x0 + pitch / 2, x1, pitch):
        for y in np.arange(y0 + pitch / 2, y1, pitch):
            if not geom.contains(Point(x, y)):
                continue
            jx, jy = mat @ np.array(fn(x, y))
            px, py = mat @ np.array([x, y])
            cells.append(
                dict(
                    x=px,
                    y=py,
                    net=net,
                    layer=2,
                    jxAperMm=jx,
                    jyAperMm=jy,
                    thicknessMm=0.035,
                    rhoOhmMm=1.724e-5,
                )
            )
    poly = rotate(geom, angle, origin=(0, 0), use_radians=True)
    return analyze({(net, 2): poly}, {"pitchMm": pitch, "cells": cells, "vias": vias}, contacts)


def neck():
    return box(0, 0, 8, 8).union(box(8, 3, 12, 5)).union(box(12, 0, 20, 8))


def width_field(x, y):
    return (1 / (2 if 8 <= x <= 12 else 8), 0)


class Bottlenecks(unittest.TestCase):
    def test_throat_position_current_and_field(self):
        doc = inspect(neck(), width_field)
        self.assertEqual(doc["status"], "complete")
        self.assertEqual(len(doc["bottlenecks"]), 1, doc["bottlenecks"])
        row = doc["bottlenecks"][0]
        self.assertTrue(8 <= row["atMm"][0] <= 12)
        self.assertAlmostEqual(row["atMm"][1], 4)
        self.assertAlmostEqual(row["section"]["widthMm"], 2)
        self.assertAlmostEqual(row["section"]["estimatedSectionCurrentA"], 1)
        self.assertAlmostEqual(row["section"]["meanCurrentDensityAperMm2"], 0.5 / 0.035)
        self.assertAlmostEqual(row["section"]["meanElectricFieldVperM"], 0.5 / 0.035 * 1.724e-2)
        self.assertTrue(
            all(
                np.isclose(s["widthRatio"], 4) and np.isclose(s["sheetCurrentRatio"], 4)
                for s in row["shoulders"]
            )
        )

    def test_rotated_return_direction(self):
        angle = np.pi / 4
        doc = inspect(neck(), lambda x, y: (-width_field(x, y)[0], 0), angle=angle, net="GND")
        row = doc["bottlenecks"][0]
        self.assertEqual(row["net"], "GND")
        self.assertAlmostEqual(row["section"]["widthMm"], 2)
        self.assertTrue(np.allclose(row["currentDirection"], [-np.cos(angle), -np.sin(angle)]))
        at = np.array(row["atMm"])
        tangent = [np.cos(angle), np.sin(angle)]
        self.assertTrue(8 <= at @ tangent <= 12)
        self.assertTrue(np.isclose(at @ [-tangent[1], tangent[0]], 4))

    def test_uniform_and_contact_crowding(self):
        geom = box(0, 0, 20, 8)
        self.assertFalse(inspect(geom, lambda x, y: (0.2, 0))["bottlenecks"])
        port = dict(net="VCC", layer=2, x=2, y=4, radiusMm=0.65)

        def radial(x, y):
            r = hypot(x - 2, y - 4)
            return ((x - 2) / r**2, (y - 4) / r**2)

        self.assertFalse(inspect(geom, radial, [port])["bottlenecks"])

    def test_unrelated_opposite_flow_shoulders(self):
        def flipped(x, y):
            return (width_field(x, y)[0] * (1 if 8 <= x <= 12 else -1), 0)
        self.assertFalse(inspect(neck(), flipped)["bottlenecks"])

    def test_ports_mask_local_neck(self):
        contact = dict(net="VCC", layer=2, x=10, y=4, radiusMm=2.5)
        self.assertFalse(inspect(neck(), width_field, [contact])["bottlenecks"])

    def test_hole_and_remaining_parallel_copper(self):
        geom = box(0, 0, 20, 12).difference(box(9.75, 5.75, 10.25, 6.25))
        field = lambda x, y: (0.8 if abs(x - 10) < 1.5 else 0.4, 0)
        self.assertFalse(inspect(geom, field)["bottlenecks"])

    def test_slot_and_parallel_branches(self):
        geom = box(0, 0, 20, 8).difference(box(8, 1, 12, 7))
        doc = inspect(geom, width_field)
        rows = doc["bottlenecks"]
        self.assertEqual(len(rows), 2, rows)
        self.assertTrue(np.allclose(sorted(r["atMm"][1] for r in rows), [0.5, 7.5]))
        self.assertTrue(all(r["section"]["widthMm"] == 1 for r in rows))
        self.assertTrue(all(r["section"]["totalCopperWidthMm"] == 2 for r in rows))
        self.assertTrue(all(r["meshResolution"] == "review" for r in rows))

    def test_triangle_cut_and_coincident_edges(self):
        # A cut along x=1 shares two triangles at a mesh boundary.
        # On either side of the boundary Jx=1/3; expected two-sided value 2 A/mm.
        cells = []
        for x in [0, 1]:
            for vertices in [[[x, 0], [x + 1, 0], [x + 1, 1]], [[x, 0], [x + 1, 1], [x, 1]]]:
                cx, cy = np.mean(vertices, axis=0)
                cells.append(
                    dict(
                        x=cx,
                        y=cy,
                        jxAperMm=1 + 2 * x,
                        jyAperMm=0,
                        thicknessMm=0.035,
                        verticesMm=vertices,
                    )
                )
        field = MODULE["Field"](cells, 0.5)
        with self.assertRaisesRegex(ValueError, "degenerate"):
            field.triangle_weights(np.array([1.0, 0.0]), np.array([1.0, 0.0]))
        with self.assertRaisesRegex(ValueError, "nonfinite"):
            field.triangle_weights(np.array([np.nan, 0.0]), np.array([1.0, 0.0]))
        for x, expected in [(0.5, 1.0), (1.0, 2.0), (1.25, 3.0)]:
            sec = {"endsMm": [[x, 0], [x, 1]], "widthMm": 1}
            value = field.samples(sec, np.array([1, 0]))
            self.assertAlmostEqual(value, expected)
            self.assertEqual(sec["integration"], "FEM triangle intersections")

    def test_via_dissipation_and_flow_reversal(self):
        via = dict(
            id="V1", net="VCC", x=1, y=1, fromLayer=2, toLayer=3, currentA=-0.8, resistanceOhm=0.012
        )
        report = inspect(box(0, 0, 10, 5), lambda x, y: (0, 0), vias=[via])
        row = report["viaDissipation"][0]
        self.assertAlmostEqual(row["dissipationMw"], 7.68)
        self.assertAlmostEqual(row["dropMv"], -9.6)
        self.assertFalse(report["bottlenecks"])

    def test_dead_neck_and_missing_fields(self):
        self.assertFalse(inspect(neck(), lambda x, y: (0, 0))["bottlenecks"])
        doc = analyze({("VCC", 2): neck()}, {"pitchMm": 0.5, "cells": [], "vias": []})
        self.assertEqual(doc["status"], "incomplete")


if __name__ == "__main__":
    unittest.main(verbosity=2)
