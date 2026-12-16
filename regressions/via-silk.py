"""Exercise the actual CAM path with a tented, round via in a synthetic two-layer board."""

import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path


checker = Path(__file__).resolve().parents[1] / "scripts/production-dfm.py"
header = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\n"
end = "M02*\n"
pad = "%ADD10C,1.1176*%\nD10*\nX4064000Y4191000D03*\n"
outline = (
    "%ADD10C,0.1*%\nD10*\nX0Y0D02*\nX10000000Y0D01*\nX10000000Y10000000D01*\n"
    "X0Y10000000D01*\nX0Y0D01*\n"
)
hole = "M48\nMETRIC,LZ\nT01C0.4572\n%\nT01\nX4.064Y4.191\nM30\n"
ipc = (
    "P  CODE  UTF-8\nP  UNITS  CUST 0\nP  VER   IPC-D-356A\n"
    "317VCC              VIA   -     D0180PA00X 001600Y 001650X0440Y         S3\n999\n"
)


def legend(offset):
    y = 4191000 + offset
    return f"%ADD10C,0.100*%\nD10*\nX3000000Y{y}D02*\nX5000000Y{y}D01*\n"


def test(name, expected, *, top=None, bottom=None, upper_pad=pad, gap=0.05):
    art = dict(gtl=upper_pad, gbl=pad, gko=outline, gts="", gbs="")
    if top is not None:
        art["gto"] = top
    if bottom is not None:
        art["gbo"] = bottom
    with zipfile.ZipFile(work / "plot.zip", "w") as archive:
        for ext, body in art.items():
            archive.writestr("board." + ext, header + body + end)
        for suffix in ("", "_Via"):
            archive.writestr(f"Drill_PTH_Through{suffix}.DRL", hole)
    output = work / (name + ".json")
    p = subprocess.run(
        [sys.executable, str(checker), "--gerber", "plot.zip", "--ipc", "board.356",
         "--out", str(output), "--layers", "2",
         *([] if gap is None else ["--via-silk-mm", str(gap)])],
        cwd=work, text=True, capture_output=True,
    )
    result = json.loads(output.read_text())
    assert result["status"] == expected, (name, p.stdout, result)
    assert p.returncode == (expected != "passed")
    return result


with tempfile.TemporaryDirectory() as folder:
    work = Path(folder)
    (work / "board.356").write_text(ipc)
    far = legend(700000)
    close = legend(650000)
    ring = legend(500000)
    centered = legend(0)
    clean = test("clear", "passed", top=far, bottom=far)
    for side in clean["coverage"]["viaSilk"]["sides"].values():
        assert side["checked"] == 1 and side["minLandGapMm"] == 0.0912
    result = test("covered", "issues", top=ring, bottom=centered, gap=0)
    assert [v["code"] for v in result["issues"]] == ["SILK_ON_VIA"] * 2
    sides = result["coverage"]["viaSilk"]["sides"]
    assert sides[".gto"]["landContacts"] == 1 and not sides[".gto"]["drillContacts"]
    assert sides[".gbo"]["drillContacts"] == 1
    result = test("gap", "issues", top=far, bottom=close)
    assert result["issues"][0]["code"] == "SILK_VIA_GAP"
    assert result["issues"][0]["landGapMm"] == 0.0412
    result = test("legacy", "passed", top=ring, bottom=ring, gap=None)
    assert "viaSilk" not in result["coverage"]
    test("absent", "partial", top=far)
    test("empty", "passed", top=far, bottom="")
    test("cleared", "passed", top=ring + "%LPC*%\n" + ring, bottom=far)
    test("negative", "incomplete", top=far, bottom=far, gap=-0.1)
    result = test("wrong-ring", "issues", top=far, bottom=far, upper_pad=pad.replace("1.1176", "1.00"))
    assert result["issues"][0]["code"] == "VIA_SILK_PAD_UNVERIFIED"
    test("boundary", "partial", top=legend(659000), bottom=far)
print("Via legends: both faces, annuli, hole, clearance, polarity, missing artwork and stale pads passed")
