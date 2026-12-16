"""Catch residual full-pad openings, shifted windows, and unrelated CAM drift."""

import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path


checker = Path(__file__).resolve().parents[1] / "scripts/check-paste-windows.py"
header = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\n%ADD10R,1X2*%\n%ADD11R,0.8X1.6*%\n"
full = "D10*\nX2000000Y3000000D03*\n"
window = "D11*\nX2000000Y3200000D03*\n"
reference = "D10*\nX5000000Y6000000D03*\n"
columns = "id,xMm,yMm,padWidthMm,padHeightMm,dxMm,dyMm,widthMm,heightMm\n"
pad = "X.1,2,3,1,2,0,0.2,0.8,1.6\n"


def test(code, pattern, *, side="top", extra=reference, copper="same", rows=pad, count=1):
    layer = "test.GTP" if side == "top" else "test.GBP"
    for archive, data, trace in (
        ("a.zip", full + window + reference, "same"),
        ("b.zip", pattern + extra, copper),
    ):
        with zipfile.ZipFile(folder / archive, "w") as z:
            z.writestr(layer, header + data + "M02*\n")
            z.writestr("test.GTL", trace)
    (folder / "pads.csv").write_text(columns + rows)
    p = subprocess.run(
        [sys.executable, str(checker), "a.zip", "b.zip", "pads.csv",
         "--side", side, "--expect", str(count)],
        cwd=folder, text=True, capture_output=True,
    )
    assert p.returncode == code, (p.stderr, p.stdout)
    if code == 2:
        assert not p.stdout and json.loads(p.stderr)["error"]
        return
    report = json.loads(p.stdout)
    assert report["nativeFullPads"] == report["checked"] == 1
    if not code:
        assert report["unchangedMembers"] == 1 and report["changedMembers"] == [layer]
    return [issue["code"] for issue in report["issues"]]


with tempfile.TemporaryDirectory() as path:
    folder = Path(path)
    assert not test(0, window)
    assert not test(0, window, side="bottom")
    assert not test(0, full + "%LPC*%\n" + full + "%LPD*%\n" + window)
    assert test(1, full + window) == ["WINDOW_MISMATCH"]
    assert test(1, window.replace("3200000", "2800000")) == ["WINDOW_MISMATCH"]
    assert test(1, "") == ["WINDOW_MISMATCH"]
    assert test(1, window, extra="") == ["OUTSIDE_PAD_CHANGE"]
    assert test(1, window, copper="drift") == ["OTHER_MEMBER_CHANGED"]
    test(2, window, count=2)
    test(2, window, rows=pad + pad, count=2)
    test(2, window, rows=pad + pad.replace("X.1", "X.2"), count=2)
    test(2, window, rows=pad.replace("0.2", "0.3"))
print("Paste windows: both faces, full pads, offsets, polarity and collateral changes passed")
