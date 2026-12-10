"""Geometry guards on single-action plane repair trials. Run with the plane dependencies."""

import json
import math
import runpy
import unittest
from pathlib import Path

from shapely.geometry import Point, box
from shapely.ops import unary_union

HERE = Path(__file__).resolve().parent
MODULE = runpy.run_path(str(HERE.parents[1] / "scripts/plane-repair-options.py"))
CANDIDATES = MODULE["candidates"]


def pin(net, layer, x, y):
    return dict(net=net, layer=layer, x=x, y=y, radiusMm=0.25)


def fixture(count=4):
    layers = [1, 15, 16, *([17, 18] if count == 6 else []), 2]
    copper = {}
    old = []
    segs = []
    necks = []
    source = dict(
        positive=pin("VCC", 1, 2, 3), negative=pin("GND", 1, 2, 9), voltageV=3.3
    )
    load = dict(
        positive=pin("VCC", 1, 19, 3),
        negative=pin("GND", 1, 19, 9),
        id="U1",
        currentA=1.0,
        minVoltageV=3.0,
    )
    pads = []
    holes = []
    for net, y, plane in [("VCC", 3, 15), ("GND", 9, layers[-2])]:
        hole = Point(3.5, y).buffer(0.2)
        holes.append(hole)
        old.append(dict(id=net + "via", primitiveId=net + "via", net=net, x=3.5, y=y, holeMm=0.4, layers=layers))
        active = True
        for a, b in zip(layers, layers[1:]):
            segs.append(
                dict(
                    id=net + "via",
                    net=net,
                    fromLayer=a,
                    toLayer=b,
                    currentA=1 if active else 0,
                )
            )
            if b == plane:
                active = False
        for l in layers:
            island = Point(3.5, y).buffer(0.6)
            if l == 1:
                island = box(1.3, y - 0.7, 4, y + 0.7)
            if l == plane:
                island = unary_union(
                    [
                        box(1, y - 1.4, 8, y + 1.4),
                        box(7, y - 0.25, 15, y + 0.25),
                        box(14, y - 1.4, 20, y + 1.4),
                    ]
                )
            copper[net, l] = island.difference(hole)
        necks.append(
            dict(
                net=net,
                kind="plane-current-constriction",
                layer=plane,
                atMm=[11, y],
                currentDirection=[1, 0],
                section=dict(widthMm=0.5, estimatedSectionCurrentA=1),
                shoulders=[dict(atMm=[x, y], widthMm=2.8) for x in [6, 16]],
            )
        )
        pads.append(
            dict(
                id=net + "src",
                pin="A",
                net=net,
                layer=1,
                xMm=2,
                yMm=y,
                shape=["RECT", 40, 40, 0],
                writable=True,
                locked=False,
                heat=None,
            )
        )
    occupied = {l: unary_union([copper["VCC", l], copper["GND", l]]) for l in layers}
    info = dict(
        documentUuid="test",
        pads=pads,
        pours=[],
        cam=dict(
            board=box(0, 0, 21, 12),
            copper=copper,
            occupied=occupied,
            drills=unary_union(holes),
        ),
    )
    report = dict(
        status="issues",
        documentUuid="test",
        resolvedSpec=dict(source=source, loads=[load]),
        loads=[load],
        coverage=dict(
            copperLayers=[{"id": l} for l in layers],
            barrels=old,
            camIssuesOnRequestedNets=[],
        ),
        bottlenecks=necks,
        viaSegments=segs,
    )
    return report, info


class RepairGeometry(unittest.TestCase):
    def test_link_evidence_and_independent_edits(self):
        r, i = fixture(6)
        for trial in (t for t in CANDIDATES(r, i) if t["action"] == "via"):
            edits = [trial, *trial["alternativeEdits"]]
            self.assertLessEqual(len(edits), 4)
            self.assertEqual(len({t["id"] for t in edits}), len(edits))
            for t in edits:
                link, e = t["link"], t["geometryEvidence"]
                self.assertEqual(link["net"] if "net" in link else t["net"], trial["net"])
                self.assertEqual(link["originalViaId"], e["originalViaId"])
                self.assertEqual(link["fromMm"], e["originalViaAtMm"])
                self.assertEqual(link["toMm"], [t["xMm"], t["yMm"]])
                self.assertEqual(link["layer"], e["entryLayer"])
                self.assertEqual(link["widthMm"], .20)
                self.assertAlmostEqual(e["linkLengthMm"], math.dist(link["fromMm"], link["toMm"]))
                self.assertGreaterEqual(e["linkAddedCopperMm2"], 0)
                self.assertEqual(len(e["nominalAddedCopperMm2ByLayer"]), 6)
                self.assertGreater(e["removedCopperForHoleMm2ByLayer"]["1"], 0)
            self.assertTrue(all("alternativeEdits" not in t for t in edits[1:]))

    def test_entire_short_trace_is_checked(self):
        r, i = fixture()
        art = MODULE["Artwork"](r, i)
        via = r["coverage"]["barrels"][0]
        old, new = Point(3.5,3), Point(2.75,3)
        bore, disc = new.buffer(.15), new.buffer(.30)
        bank = art.parts["VCC",1][0]
        source, others = MODULE["via_obstacles"](art, via)

        def route(copper=bank, drills=others):
            return MODULE["link_geometry"](art, "VCC", 1, copper, old, new, bore, disc, source, drills)

        self.assertIsNotNone(route())
        # Both via centers stay clear of each test obstacle. The round-capped
        # 0.20-mm connecting trace is what intersects or loses clearance.
        slot = box(3.09, 3.06, 3.13, 3.09)
        cut_bank = bank.difference(slot)
        art.parts["VCC",1] = [cut_bank]
        self.assertIsNone(route(cut_bank))
        art.parts["VCC",1] = [bank]
        self.assertIsNone(route(drills=others.union(slot)))
        art.foreign["VCC",1] = box(3.09, 3.27, 3.13, 3.3)
        self.assertIsNone(route())
        art.foreign.clear()
        native_pad = {"layer": 1, "net":"VCC"}
        art.pads.append((native_pad, slot))
        self.assertIsNone(route())
        art.pads.pop()
        art.inner_board = art.inner_board.difference(slot)
        self.assertIsNone(route())

    def test_four_and_six_layers(self):
        for n in (4, 6):
            report, info = fixture(n)
            options = CANDIDATES(report, info)
            self.assertEqual(
                {(o["net"], o["action"]) for o in options},
                {(n, a) for n in ("GND", "VCC") for a in ("via", "widen")},
            )
            self.assertEqual(len({o["id"] for o in options}), 4)
            self.assertEqual(options, CANDIDATES(report, info))
            json.dumps(options, allow_nan=False)
            for o in options:
                e = o["geometryEvidence"]
                if o["action"] == "via":
                    self.assertGreaterEqual(
                        e["centerSeparationMm"] - (0.4 + 0.30) / 2, 0.25
                    )
                    self.assertGreater(min(e["copperCaptureFraction"]), 0.42)
                    self.assertTrue(e["otherFeasibleSitesMm"])
                    self.assertIn(e["targetLayer"], (15, 18 if n == 6 else 16))
                else:
                    self.assertGreater(e["trialWidthMm"], e["oldWidthMm"])

    def test_layer_with_unknown_or_opposite_net_copper(self):
        r, i = fixture()
        # A foreign pin field on the bottom layer blocks every new through hole above it.
        i["cam"]["occupied"][2] = i["cam"]["occupied"][2].union(box(0.5, 0.5, 6, 11.5))
        self.assertEqual({o["action"] for o in CANDIDATES(r, i)}, {"widen"})
        del i["cam"]["occupied"][2]
        self.assertEqual(CANDIDATES(r, i), [])

    def test_endpoint_connectivity_and_actual_current(self):
        r, i = fixture()
        for s in r["viaSegments"]:
            s["currentA"] = 0
        self.assertFalse(any(o["action"] == "via" for o in CANDIDATES(r, i)))
        r, i = fixture()
        # A cut separates the original source pad from the top annulus.
        slit = box(2.55, 0, 2.65, 12)
        for net in ("VCC", "GND"):
            i["cam"]["copper"][net, 1] = i["cam"]["copper"][net, 1].difference(slit)
        i["cam"]["occupied"][1] = i["cam"]["occupied"][1].difference(slit)
        self.assertFalse(any(o["action"] == "via" for o in CANDIDATES(r, i)))

    def test_no_crossing_cutout_or_drilling_solder_lands(self):
        r, i = fixture()
        # Internal slot overlaps both proposed neck extension polygons.
        i["cam"]["board"] = i["cam"]["board"].difference(box(10, 1, 10.2, 11))
        self.assertFalse(any(o["action"] == "widen" for o in CANDIDATES(r, i)))
        for p in i["pads"]:
            p["shape"] = ["RECT", 230, 160, 0]
        self.assertFalse(any(o["action"] == "via" for o in CANDIDATES(r, i)))

    def test_thermal_requires_observed_spokes_and_modifiable_pad(self):
        r, i = fixture()
        pad = i["pads"][0]
        pad.update(
            heat=dict(
                connectionMethod="Divergent", spacingMm=0.3, widthMm=0.15, angleDeg=45
            )
        )
        size = 0.508
        land = box(2 - size, 3 - size, 2 + size, 3 + size)
        gap = land.buffer(0.3).difference(land)
        physical = box(0.5, 1, 5.5, 5).difference(gap)
        physical = physical.union(box(1, 2.925, 3, 3.075)).union(
            box(1.925, 2, 2.075, 4)
        )
        i["cam"]["copper"]["VCC", 1] = physical
        i["cam"]["occupied"][1] = physical.union(i["cam"]["copper"]["GND", 1])
        i["pours"] = [
            dict(
                id="p",
                net="VCC",
                layer=1,
                sourceMil=[15, 20, "L", 220, 20, 220, 210, 15, 210, 15, 20],
                pourFillMethod="solid",
                locked=False,
            )
        ]

        def thermal():
            return [o for o in CANDIDATES(r, i) if o["action"] == "thermal"]

        (proposal,) = thermal()
        self.assertEqual(proposal["geometryEvidence"]["actualSpokeSections"], 4)
        self.assertEqual(proposal["afterHeat"]["spacingMm"], 0.3)
        self.assertEqual(proposal["afterHeat"]["angleDeg"], 45)
        for key, value in [("locked", True), ("writable", False)]:
            saved = pad[key]
            pad[key] = value
            self.assertFalse(thermal())
            pad[key] = saved
        i["pours"][0]["locked"] = True
        self.assertFalse(thermal())
        i["pours"][0]["locked"] = False
        i["pours"][0]["net"] = "OTHER"
        self.assertFalse(thermal())
        i["pours"][0]["net"] = "VCC"
        i["pours"].append(dict(i["pours"][0], id="overlap"))
        self.assertFalse(thermal())
        i["pours"].pop()
        i["cam"]["copper"]["VCC", 1] = box(0.5, 1, 5.5, 5)
        self.assertFalse(thermal())

    def test_document_identity_and_coverage(self):
        r, i = fixture()
        i["documentUuid"] = "other"
        self.assertEqual(CANDIDATES(r, i), [])
        i["documentUuid"] = "test"
        r["status"] = "incomplete"
        self.assertEqual(CANDIDATES(r, i), [])
        r["status"] = "issues"
        r["coverage"]["camIssuesOnRequestedNets"] = ["short"]
        self.assertEqual(CANDIDATES(r, i), [])


if __name__ == "__main__":
    unittest.main()
