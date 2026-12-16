"""Fail closed on malformed sweeps, changing anchors and swapped worst cases."""

import csv
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

checker = Path(__file__).resolve().parents[1] / "scripts/check-sweep-history.py"


def write(name, rows):
    with (root / name).open("w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(rows)


def test(code, settings, *args):
    (root / "config.json").write_text(json.dumps(settings))
    proc = subprocess.run(
        [sys.executable, str(checker), "config.json", "b.csv", "c.csv", *args],
        cwd=root, text=True, capture_output=True,
    )
    assert proc.returncode == code, (proc.returncode, proc.stderr, proc.stdout[:300])
    if code == 2:
        assert not proc.stdout and "error" in json.loads(proc.stderr)
        return
    return json.loads(proc.stdout)


with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    cfg = {
        "mode": "percent",
        "axes": {"polarity": ["A", "B"], "load": [0.5, 1]},
        "percentColumns": {"baseline": "ref", "previous": "last", "candidate": "now"},
        "envelopeBy": ["polarity"], "deltaTolerancePp": 0.002,
    }
    previous = [["polarity", "load", "ref", "last"],
                ["A", 1, 8, 9], ["A", 0.5, 7, 6], ["B", 1, 3, 4], ["B", 0.5, 3, 3]]
    candidate = [["polarity", "load", "ref", "now"],
                 ["B", 1, 3, 3.1], ["A", 0.5, 7, 7.002],
                 ["A", "1.0", 8, 6.9], ["B", 0.5, 3, 3.02]]
    write("b.csv", previous)
    write("c.csv", candidate)
    doc = test(0, cfg, "--details")
    c = doc["cases"]
    assert (c["count"], c["original"], c["remaining"], c["new"], c["recovered"]) == (4, 2, 1, 1, 1)
    assert (c["vsBaseline"]["rawIncreases"], c["vsBaseline"]["regressions"]) == (3, 2)
    assert c["vsPrevious"]["regressions"] == 2
    assert doc["envelopes"]["vsPrevious"]["regressions"] == 0
    peaks = doc["envelopes"]["rows"][0]["peakCases"]
    assert peaks["previous"]["load"] == 1 and peaks["candidate"]["load"] == 0.5
    test(1, cfg, "--fail-on-regression", "either")
    digest = hashlib.sha256((root / "c.csv").read_bytes()).hexdigest()
    test(2, dict(cfg, expectedSha256={"previous": digest}))
    write("a.csv", [previous[0][:3]] + [line[:3] for line in reversed(previous[1:])])
    separate = test(0, dict(cfg, expectedSha256={"candidate": digest}), "--baseline", "a.csv", "--details")
    assert separate["cases"] == c and separate["envelopes"] == doc["envelopes"]
    test(2, dict(cfg, envelopeBy=["absent"]))
    test(2, dict(cfg, axes={"load": [0.5, 0.50, 1]}))
    for bad in (
        candidate[:-1], candidate + candidate[1:2],
        [candidate[0] + ["ref"]] + candidate[1:],
        [candidate[0], ["B", 1, 42, 3.1]] + candidate[2:],
        [candidate[0], ["C", 1, 3, 3.1]] + candidate[2:],
        [candidate[0], ["B", 1, 3, "nan"]] + candidate[2:],
        [candidate[0], ["B", 1, 3, -1]] + candidate[2:],
    ):
        write("c.csv", bad)
        test(2, cfg)

    settings = {
        "mode": "tdr", "routes": {"data": {"segments": "host mux", "targetOhm": 100}},
        "ends": ["near", "far"], "edgesPs": [70], "padFactors": [1],
        "deltaTolerancePp": 0.002, "envelopeBy": ["path", "edgePs"],
    }
    header = ["path", "segments", "end", "padFactor", "edgePs", "minOhm", "maxOhm"]
    for name, low, high in [("a", 90, 110), ("b", 90, 108), ("c", 89.998, 109)]:
        write(name + ".csv", [header, ["data", "host mux", "near", 1, 70, low, 101],
                             ["data", "host mux", "far", 1, 70, 99, high]])
    test(2, settings)
    doc = test(0, settings, "--baseline", "a.csv", "--fail-on-regression", "baseline")
    assert doc["cases"]["vsBaseline"]["rawIncreases"] == 1
    assert doc["cases"]["vsPrevious"]["regressions"] == 1
    test(1, settings, "--baseline", "a.csv", "--fail-on-regression", "previous")
    settings["routes"]["data"]["segments"] = "host wrong"
    test(2, settings, "--baseline", "a.csv")
print("Sweep history: keyed grids, changed anchors, threshold equality and envelopes passed")
