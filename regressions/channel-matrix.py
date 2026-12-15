"""Offline faults for switched channel comparison, independent of model generation."""

import csv
import itertools
import json
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path

checker = Path(__file__).resolve().parents[1] / "scripts/check-channel-matrix.py"
spec = {
    "ends": ["device", "plug"],
    "edgesPs": [50, 200],
    "padFactors": [0, 1],
    "routes": {
        "normal": {"segments": "A B", "targetOhm": 100, "maxDeviationPct": 10},
        "reverse": {"segments": "A C", "targetOhm": 100, "maxDeviationPct": 10},
    },
    "columns": {"end": "激励端"},
}
header = ["path", "segments", "激励端", "padFactor", "edgePs", "minOhm", "maxOhm"]
rows = [
    [p, spec["routes"][p]["segments"], e, f, t, 99, 102]
    for p, e, f, t in itertools.product(
        spec["routes"], spec["ends"], spec["padFactors"], spec["edgesPs"]
    )
]


def write(name, values):
    with (work / name).open("w", encoding="utf-8-sig", newline="") as out:
        csv.writer(out).writerows([header] + values)


def test(values, code, needle, *extra):
    write("new.csv", values)
    p = subprocess.run(
        [sys.executable, str(checker), "spec.json", "new.csv", *extra],
        check=False,
        cwd=work,
        capture_output=True,
        text=True,
    )
    assert p.returncode == code and needle in p.stdout + p.stderr, (p.stdout, p.stderr)
    print(needle, code)
    return json.loads(p.stdout or p.stderr)


with tempfile.TemporaryDirectory() as tmp:
    work = Path(tmp)
    (work / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    normal = test(rows, 0, "limitedCases")
    assert normal["cases"] == normal["limitedCases"] == 16
    assert len(normal["worstByLaunchEnd"]) == 8 and normal["comparedCases"] == 0
    test(rows[:-1], 2, "missing")
    test(rows + rows[:1], 2, "duplicate")
    for index, value, message in [
        (1, "A B", "wrong segments"),
        (2, "unknown", "unexpected"),
        (5, "NaN", "non-finite"),
        (6, 98, "invalid impedance"),
    ]:
        bad = [r[:] for r in rows]
        bad[-1][index] = value
        test(bad, 2, message)
    test(rows[:-1] + [rows[-1][:-1] + [113]], 1, "violations")
    old = [r[:] for r in rows]
    old[0][-1] = 108
    write("old.csv", old)
    changed = [r[:] for r in rows]
    changed[4][-1] = 105
    result = test(
        changed[::-1], 1, "regressions", "--baseline", "old.csv", "--fail-on-regression"
    )
    assert result["comparedCases"] == 16 and len(result["regressions"]) == 1
    worst = result["worstByLaunchEnd"][0]
    assert worst["previousWorstEnd"] == "device" and worst["end"] == "plug"
    assert worst["deltaPp"] == 3 and worst["worstDeltaPp"] == -3
    write("old.csv", old[:-1])
    test(rows, 2, "old.csv missing", "--baseline", "old.csv")
    for route in spec["routes"].values():
        del route["maxDeviationPct"]
    (work / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    assert test(rows, 0, "limitedCases")["limitedCases"] == 0

# Check the section evidence as well as the end-to-end sweeps.
runpy.run_path(str(Path(__file__).with_name("si-evidence.py")))
