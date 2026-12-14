"""Inject wrong endpoints, layer, extra via, missing copper and unmeasured bends."""

import runpy
from pathlib import Path

check = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/check-route-groups.py")
)["check"]
spec = {
    "pcbUuid": "fixture",
    "layers": 6,
    "nets": {
        n: {"pins": ["A." + n, "B." + n], "maxVias": 0, "layers": [1], "maxMm": 11}
        for n in "PN"
    },
    "groups": [{"name": "data", "nets": ["P", "N"], "maxSpreadMm": 0.3}],
}
board = {
    "documentUuid": "fixture",
    "stack": {"layers": [{"kind": "copper", "layerId": i} for i in range(6)]},
    "lines": [{"layer": 1, "net": n, "a": [0, 0], "b": [10, 0]} for n in "PN"],
    "vias": [],
    "unsupported": [],
    "pads": [{"net": n, "ref": r, "pin": n} for n in "PN" for r in "AB"],
}
assert check(spec, board)["status"] == "passed"
for fault, error in [
    ({"lines": board["lines"][:1]}, "missing route"),
    (
        {"lines": [board["lines"][0], dict(board["lines"][1], b=[10.4, 0])]},
        "length spread",
    ),
    (
        {"lines": [board["lines"][0], dict(board["lines"][1], b=[12, 0])]},
        "length budget",
    ),
    (
        {"lines": [board["lines"][0], dict(board["lines"][1], layer=2)]},
        "unexpected layer",
    ),
    ({"vias": [{"net": "P", "x": 2, "y": 1}]}, "via budget"),
    ({"pads": board["pads"][1:]}, "endpoints"),
    ({"unsupported": [{"net": "N", "reason": "arc"}]}, "unmeasured geometry"),
]:
    assert any(
        error in row["errors"] for row in check(spec, {**board, **fault})["issues"]
    )
for fault in [{"documentUuid": "other"}, {"stack": {"layers": []}}]:
    try:
        check(spec, {**board, **fault})
    except ValueError:
        continue
    raise AssertionError(fault)
print("PASS baseline and 9 faults")
