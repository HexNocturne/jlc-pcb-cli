"""Offline checks for moving section boundaries, missing copper and mesh changes."""

import csv
import json
import subprocess
import sys
import tempfile
from pathlib import Path

checker = Path(__file__).resolve().parents[1] / "scripts/check-probe-history.py"
header = "id kind net layer xMm yMm normalDeg model targetOhm status ohm".split()
spec = {
    "limitsPct": {"mid": [10, 20]}, "meshTriggerPct": 16,
    "angleToleranceDeg": 0.01, "positionToleranceMm": 0.00001,
    "expectedCounts": {"previous": {"mid": 3}, "current": {"mid": 2}},
}


def row(key, x, ohm, **overrides):
    fields = dict(id=key, kind="mid", net="SIG_N", layer="L3", xMm=x, yMm=4,
                  normalDeg=45, model="differential", targetOhm=100, status="solved", ohm=ohm)
    fields.update(overrides)
    return fields


old = [row("a", 1, 121), row("b", 2, 77), row("c", 3, 104)]
new = [row("d", 2.5, 100), row("e", 3.3, 119)]
fixed = [row("b", 2, 40, model="oneArm"), row("a", 1.000005, 124, normalDeg=225)]
dense = [row("e", 3.3, 121)]


def run(code, revisited=fixed, mesh=dense, current=new, previous=old, settings=spec, bad=False):
    (root / "spec.json").write_text(json.dumps(settings))
    for name, rows in zip(("a", "b", "c", "d"), (previous, revisited, current, mesh)):
        with (root / name).open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=header)
            w.writeheader()
            w.writerows(rows)
    proc = subprocess.run(
        [sys.executable, str(checker), "spec.json", "a", "b", "c", "--dense", "d"],
        cwd=root, capture_output=True, text=True,
    )
    assert proc.returncode == code, (proc.stderr, proc.stdout[:200])
    if bad:
        assert not proc.stdout and json.loads(proc.stderr)["error"]
    else:
        return json.loads(proc.stdout)


with tempfile.TemporaryDirectory() as path:
    root = Path(path)
    doc = run(1)
    a, b = doc["groups"]
    assert a["current"]["outside"] == 1 and b["current"]["outside"] == 0
    assert b["replayOfOutliers"] == {"within": 1, "stillOutside": 1, "modelChanged": 1}
    assert b["refinedSubset"]["flips"] == {"newOutside": 1}
    assert not doc["hasUnresolved"] and doc["hasViolations"]
    for status in ("drill", "noCopper", "unsolved"):
        doc = run(2, revisited=[fixed[0], row("a", 1, "", status=status, model="")])
        assert doc["hasUnresolved"] and doc["groups"][1]["replayOfOutliers"][status] == 1
    for changes in (
        {"net": "SIG_P"}, {"layer": "L4"}, {"xMm": 1.00002}, {"normalDeg": 44.9},
        {"targetOhm": 90}, {"status": "drill"}, {"ohm": "inf"}, {"model": "single"},
    ):
        run(2, revisited=[fixed[0], dict(fixed[1], **changes)], bad=True)
    run(2, revisited=fixed[:1], bad=True)
    run(2, revisited=fixed + fixed[:1], bad=True)
    run(2, mesh=[], bad=True)
    run(2, mesh=[dict(dense[0], model="oneArm")], bad=True)
    run(2, current=new[1:], bad=True)
    run(2, settings=dict(spec, expectedSha256={"previous": "f" * 64}), bad=True)
    clean = [row("a", 1, 100), row("b", 2, 110), old[2]]
    run(0, previous=clean, revisited=[], current=[new[0], row("e", 3.3, 90)], mesh=[])
print("Probe history: old coordinates, mesh flips, missing samples, drill and model checks passed")
