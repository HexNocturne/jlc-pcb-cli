"""Check native section identity and make sure extra evidence never clears incomplete."""

import csv
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

checker = Path(__file__).resolve().parents[1] / "scripts/check-si-evidence.py"
group = {
    "nets": ["P", "N"],
    "targetOhm": 100,
    "tolerancePercent": 10,
    "status": "incomplete",
    "sections": [
        {"status": "passed"},
        {
            "status": "incomplete",
            "net": "P",
            "a": [1, 0],
            "b": [2, 1],
            "layer": 2,
            "reason": "transition",
        },
        {
            "status": "incomplete",
            "net": "N",
            "x": 2,
            "y": 0,
            "holeMm": 0.3,
            "reason": "via",
        },
    ],
}
doc = {
    "documentUuid": "demo",
    "status": "incomplete",
    "coordinateUnit": "mm",
    "copperLayers": [{"id": 1}, {"id": 15}, {"id": 16}, {"id": 2}],
    "nativePairs": [{"name": "bus", "positiveNet": "P", "negativeNet": "N"}],
    "inputSpec": {"impedance": [{"nativePair": "bus"}]},
    "impedance": [group],
}
header = [
    "pair",
    "index",
    "net",
    "reason",
    "xMm",
    "yMm",
    "kind",
    "targetOhm",
    "estimatedOhm",
    "viaPf",
    "level",
]
wire = ["bus", 2, "P", "transition", 1.5, 0.5, "trace", 100, 111, "", "L4"]
via = ["bus", 3, "N", "via", 2, 0, "via", "", "", 0.13, ""]


def check(rows, message):
    with (work / "data.csv").open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([header, *rows])
    p = subprocess.run(
        [sys.executable, str(checker), "config.json", "report.json", "data.csv"],
        check=False,
        cwd=work,
        text=True,
        capture_output=True,
    )
    assert p.returncode == 2, p
    if message:
        assert message in p.stderr, p
    else:
        report = json.loads(p.stdout)
        assert report["nativeStatus"] == "incomplete"
        assert report["matchedSections"] == report["matchedVias"] == 1
        assert len(report["supplementalOutliers"]) == 1
    print(message or "both samples matched, one outlier, native incomplete retained")


with tempfile.TemporaryDirectory() as tmp:
    work = Path(tmp)
    data = json.dumps(doc).encode()
    (work / "report.json").write_bytes(data)
    config = {
        "reportSha256": hashlib.sha256(data).hexdigest(),
        "positionToleranceMm": 1e-5,
        "columns": {"layer": "level"},
        "sectionKinds": ["trace"],
        "viaKind": "via",
    }
    (work / "config.json").write_text(json.dumps(config), encoding="utf-8")
    check([wire, via], None)
    check([wire], "missing 1 evidence")
    check([wire, wire], "duplicate")
    for k, v, message in [
        (2, "N", "net or reason"),
        (4, 3, "position mismatch"),
        (7, 90, "impedance or tolerance"),
        (10, "L2", "layer mismatch"),
    ]:
        sample = wire[:]
        sample[k] = v
        check([sample, via], message)
    check([wire, via[:9] + [0, ""]], "via evidence missing")
    (work / "report.json").write_bytes(data + b" ")
    check([wire, via], "wrong SI revision")
