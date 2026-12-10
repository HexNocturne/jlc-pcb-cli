"""Inject geometric manufacturing faults into a two-cell copper fixture."""

import copy
import json
import runpy
from pathlib import Path

from shapely.affinity import rotate
from shapely.geometry import Point, box
from shapely.ops import unary_union

HERE = Path(__file__).resolve().parent
checks = runpy.run_path(str(HERE.parents[1] / "scripts/check-buck-layout.py"))
assess = checks["assess"]
spec = json.loads((HERE / "pdu.json").read_text())
pads, vias, barrels = [], [], []
copper = {("GND", 2): box(-5, -5, 45, 5)}


def pin(ref, k, net, x, y):
    pads.append(
        dict(
            ref=ref,
            pin=str(k),
            net=net,
            x=x,
            y=y,
            layer=1,
            shapeMil=["RECT", 1.68 / 0.0254, 1.68 / 0.0254, 0],
            angleDeg=0,
        )
    )


for idx, thermal in enumerate(spec["thermalPads"]):
    ref, num = thermal["ref"], thermal["pin"]
    x = idx * 15
    pin(ref, num, "GND", x, 0)
    for i in range(4):
        for j in range(4):
            a, b = x + (i - 1.5) * 0.4, (j - 1.5) * 0.4
            vias.append(
                dict(
                    id=f"{ref}-{i}-{j}",
                    x=a,
                    y=b,
                    holeMm=0.2,
                    diameterMm=0.36,
                    viaType=0,
                    net="GND",
                )
            )
            barrels.append((a, b, 0.2, "GND", True))
for idx, c in enumerate(spec["cells"], 1):
    x = 15 * idx
    for k, xx, yy, net in [
        (11, 0, 1, "VPD"),
        (12, 0.5, 1, "VPD"),
        (15, 0, -1, "GND"),
        (16, 0.5, -1, "GND"),
    ]:
        pin(c["regulator"], k, net, x + xx, yy)
    for k in (1, 2, 3):
        pin(c["regulator"], k, c["switchNet"], x - 1, (k - 2) * 0.45)
    pin(c["inputCap"], 1, "VPD", x + 1.8, 1)
    pin(c["inputCap"], 2, "GND", x + 1.8, -1)
    pin(c["bulkCap"], 1, "VPD", x + 2.1, 1)
    pin(c["bulkCap"], 2, "GND", x + 2.1, -1)
    pin(c["inductor"], 1, c["switchNet"], x - 3, 0)
    pin(c["inductor"], 2, c["outputNet"], x - 3 - (idx == 1) * 2, 2 * (idx == 2))
    for net, rect in [
        ("VPD", box(x - 0.3, 0.7, x + 2.3, 1.3)),
        ("GND", box(x - 0.3, -1.3, x + 2.3, -0.7)),
        (c["switchNet"], box(x - 3.3, -0.7, x - 0.7, 0.7)),
    ]:
        key = (net, 1)
        copper[key] = unary_union([copper[key], rect]) if key in copper else rect


def codes(v=None, p=None, c=None, b=None):
    result = assess(
        spec,
        dict(vias=v if v is not None else vias, pads=p or pads),
        c or copper,
        b if b is not None else barrels,
        500,
    )
    return {row["code"] for row in result["findings"]}


assert not codes()
assert "GRID_POSITION" in codes(v=vias[:-1])
assert "NO_GROUND_BARREL_TO_PLANE" in codes(b=barrels[1:])
shift = copy.deepcopy(vias)
shift[0]["x"] += 0.04
assert "GRID_POSITION" in codes(v=shift)
size = copy.deepcopy(vias)
size[0]["diameterMm"] = 0.33
assert "VIA_LAND_OR_SIZE" in codes(v=size)
split = dict(copper)
split["GND", 2] = copper["GND", 2].difference(box(-2, -2, 2, 2))
assert "NO_GROUND_BARREL_TO_PLANE" in codes(c=split)
cut = dict(copper)
cut["VPD", 1] = copper["VPD", 1].difference(box(15.8, 0.6, 16.0, 1.4))
assert "NO_LOCAL_COPPER_PATH" in codes(c=cut)
parallel = copy.deepcopy(pads)
for p in parallel:
    if p["ref"] == "L2" and p["pin"] == "2":
        p["x"], p["y"] = 25, 0
assert "INDUCTOR_AXES" in codes(p=parallel)
long_land = dict(x=0, y=0, shapeMil=["RECT", 0.25 / 0.0254, 2 / 0.0254], angleDeg=90)
near_land = dict(long_land, x=1.3, shapeMil=["RECT", 0.25 / 0.0254, 0.25 / 0.0254])
toe_copper = box(0.65, -0.12, 1.45, 0.12)
assert checks["contact_path"](toe_copper, long_land, near_land, 0.7, 0.1)
assert not checks["contact_path"](
    toe_copper, dict(long_land, angleDeg=0), near_land, 0.7, 0.1
)
# Independent geometry with one converter, different pin identifiers and a
# rotated rectangular array on a net other than the common ground.
single = copy.deepcopy(spec["cells"][0])
single.update(
    inputPins=["VIN-A"], returnPins=["RTN"], switchPins=["PHASE"], returnNet="RETURN"
)
for key in ("bulkCap", "bulkCapPositivePin", "bulkCapGroundPin"):
    single.pop(key)
alternate = {
    "ground": "GND",
    "loop": spec["loop"],
    "cells": [single],
    "thermalPads": [
        dict(
            ref="U2",
            pin="EP",
            net="THERMAL",
            rows=2,
            columns=3,
            pitchXmm=0.46,
            pitchYmm=0.62,
            holeMm=0.2,
            viaPadMm=0.36,
        )
    ],
}
mappings = {"11": "VIN-A", "15": "RTN", "1": "PHASE", "17": "EP"}
keep = {
    "U2": set(mappings),
    "C11": {"1", "2"},
    "L1": {"1", "2"},
}
alternate_pads = []
for p in pads:
    if p["pin"] not in keep.get(p["ref"], set()):
        continue
    row = copy.deepcopy(p)
    if p["ref"] == "U2":
        row["pin"] = mappings[p["pin"]]
    if row["pin"] == "EP":
        row.update(net="THERMAL", angleDeg=90)
    elif row["net"] == "GND":
        row["net"] = "RETURN"
    alternate_pads.append(row)
alternate_vias, alternate_barrels = [], []
for column in range(3):
    for row in range(2):
        q = rotate(
            Point(15 + (column - 1) * 0.46, (row - 0.5) * 0.62), 90, origin=(15, 0)
        )
        alternate_vias.append(
            dict(
                id=f"alt-{column}-{row}",
                x=q.x,
                y=q.y,
                holeMm=0.2,
                diameterMm=0.36,
                viaType=0,
                net="THERMAL",
            )
        )
        alternate_barrels.append((q.x, q.y, 0.2, "THERMAL", True))
alternate_copper = {
    **copper,
    ("RETURN", 1): copper["GND", 1],
    ("THERMAL", 2): box(13, -2, 17, 2),
}
requested_nets = checks["requested_nets"]
assert set(requested_nets(alternate)) == {
    "GND",
    "RETURN",
    "THERMAL",
    "VPD",
    "SW5",
    "VOUT5",
}
result = assess(
    alternate,
    dict(pads=alternate_pads, vias=alternate_vias),
    alternate_copper,
    alternate_barrels,
    500,
)
assert not result["findings"]
assert result["thermalArrays"][0]["verifiedBarrels"] == 6
assert {p["pin"] for p in result["cells"][0]["topCopperPaths"]} == {
    "VIN-A",
    "RTN",
    "PHASE",
}
assert result["cells"][0]["hullMm2"] is not None
assert result["inductorAxisChecks"] == []
missing = copy.deepcopy(alternate)
del missing["cells"][0]["inputPins"]
try:
    requested_nets(missing)
except KeyError as exc:
    assert exc.args == ("inputPins",)
else:
    raise AssertionError("missing function-to-pin binding went undetected")
print(
    "two-cell baseline and geometric faults verified; "
    "single-cell alternate pins, return net and rotated 2×3 thermal grid verified"
)
