"""Check round through vias using fresh LCEDA exports and controlled manufacturing-file defects."""

import argparse
import base64
import json
import math
from pathlib import Path
import runpy
import subprocess
import sys
import zipfile

HERE = Path(__file__).resolve().parent
PLANE = runpy.run_path(str(HERE.parent / "plane-power/run.py"))
DFM = HERE.parents[1] / "scripts/production-dfm.py"

# Existing source via is at (160, 165) mil, with an 18 mil drill.
# Nominal edge gap for a new 0.30 mm hole is 0.150 mm.
CLOSE_VIA = """
const baselineVias=(await eda.pcb_PrimitiveVia.getAll()).map(v=>({id:v.primitiveId,net:v.net,
  x:v.x*0.0254,y:v.y*0.0254,holeMm:v.holeDiameter*0.0254,viaType:v.viaType}));
const oldX=160, y=165, x=oldX+(0.4572/2+0.30/2+0.15)/0.0254;
const hole=await eda.pcb_PrimitiveVia.create("VCC",x,y,0.30/0.0254,0.60/0.0254,0);
const link=await eda.pcb_PrimitiveLine.create("VCC",1,oldX,y,x,y,0.20/0.0254);
if (!hole?.primitiveId || !link?.primitiveId) throw Error("fixture edit failed");
const m=eda.pcb_ManufactureData;
const file=await m.getGerberFile("close-vias"), ipc=await m.getIpcD356AFile("close-vias");
const bytes=new Uint8Array(await file.arrayBuffer());
let raw="";
for(let i=0;i<bytes.length;i+=4096) raw+=String.fromCharCode(...bytes.subarray(i,i+4096));
return {gerber:btoa(raw), ipc:await ipc.text(), baselineVias};
"""


def fault(source, target, defect):
    modified = []
    with zipfile.ZipFile(source) as src, zipfile.ZipFile(target, "x") as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename in (
                "Drill_PTH_Through.DRL",
                "Drill_PTH_Through_Via.DRL",
            ) and (defect != "subset" or "_Via." in info.filename):
                data = data.replace(b"\r\n", b"\n")
                old = b"X4.064Y4.191\n"
                assert data.count(old) == 1, info.filename
                if defect in ("offset", "offset-limit"):
                    new = (
                        b"X4.067Y4.191\n"
                        if defect == "offset-limit"
                        else b"X4.104Y4.191\n"
                    )
                    data = data.replace(old, new)
                else:
                    tool = b"T01C0.45720\n"
                    assert data.count(tool) == 1, info.filename
                    data = data.replace(tool, tool + b"T02C0.50720\n")
                    data = data.replace(old, b"T02\n" + old + b"T01\n")
                modified.append(info.filename)
            dst.writestr(info, data)
    assert len(modified) == (1 if defect == "subset" else 2), modified


def check(folder, name, archive, ipc, layers, expected, options=()):
    out = folder / (name + ".json")
    proc = subprocess.run(
        [
            sys.executable,
            str(DFM),
            "--gerber",
            str(archive),
            "--ipc",
            str(ipc),
            "--layers",
            str(layers),
            "--out",
            str(out),
            *options,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    report = json.loads(out.read_text())
    assert proc.returncode == int(bool(expected)), (proc.stderr, report)
    assert report["status"] == ("issues" if expected else "passed"), report
    assert {v["code"] for v in report["issues"]} == set(expected), report["issues"]
    return report


def check_rail_guard(vias, archive, ipc, expected):
    # Keep source vias and Gerber intact: the only fault is the IPC record.
    module = runpy.run_path(str(DFM.with_name("check-plane-power.py")))
    snap = {
        "vias": vias,
        "cam": {
            "gerber": base64.b64encode(archive.read_bytes()).decode(),
            "ipc": ipc.read_text(),
        },
    }
    report = {}
    try:
        module["cam_model"](
            snap, ["VCC", "GND"], {k: {} for k in (1, 15, 16, 2)}, report
        )
    except ValueError:
        hits = report["coverage"]["camIssuesOnRequestedNets"]
        assert any(h["code"] == expected and h.get("net") == "VCC" for h in hits), hits
        return
    raise AssertionError("Power model accepted inconsistent source/IPC drill data")


def run(cli, out, layers):
    folder = out / f"{layers}-layer"
    session, _ = PLANE["build"](cli, folder, layers)
    try:
        exported = PLANE["SEED"]["cli"](
            cli, "invoke", "--session", session, "--code", CLOSE_VIA
        )
        altered = folder / "close.zip"
        altered.write_bytes(base64.b64decode(exported["gerber"], validate=True))
        changed_ipc = folder / "close.356"
        changed_ipc.write_text(exported["ipc"])
    finally:
        PLANE["SEED"]["cli"](cli, "session", "close", "--session", session)
    base, ipc = folder / "fabrication.zip", folder / "nets.356"
    clean = check(folder, "clean", base, ipc, layers, [])
    coverage = clean["coverage"]["viaDrills"]
    assert (
        coverage["ipcVias"] == coverage["verifiedVias"] == coverage["spacingHoles"] == 6
    )
    assert clean["coverage"]["drillShapes"] == 12 and coverage["uniqueRoundDrills"] == 6
    close = check(folder, "close", altered, changed_ipc, layers, ["VIA_HOLE_GAP"])
    (issue,) = close["issues"]
    assert close["coverage"]["viaDrills"]["verifiedVias"] == 7
    assert issue["nets"] == ["VCC", "VCC"] and math.isclose(
        issue["actualMm"], 0.15, abs_tol=0.0001
    ), issue
    assert math.dist(issue["positionMm"], [4.3676, 4.191]) < 0.0001, issue
    assert abs(math.dist(*issue["edgePointsMm"]) - issue["actualMm"]) < 0.00001, issue
    check(
        folder, "boundary", altered, changed_ipc, layers, [], ["--via-gap-mm", "0.15"]
    )
    summary = {"clean": coverage, "close": issue}
    if layers == 4:
        limit = folder / "offset-limit.zip"
        fault(base, limit, "offset-limit")
        assert (
            check(folder, "offset-limit", limit, ipc, layers, [])["coverage"][
                "viaDrills"
            ]["verifiedVias"]
            == 6
        )

        lines = ipc.read_text().splitlines(keepends=True)
        via_row = next(n for n, line in enumerate(lines) if line.startswith("317VCC"))
        assert lines[via_row][37] == "P"
        for name, replacement, code in (
            (
                "unplated-ipc",
                lines[via_row][:37] + "U" + lines[via_row][38:],
                "VIA_DRILL_PLATING",
            ),
            ("omitted-ipc", "", "VIA_IPC_MISSING"),
        ):
            variant = folder / (name + ".356")
            variant.write_text(
                "".join(lines[:via_row] + [replacement] + lines[via_row + 1 :])
            )
            report = check(folder, name, base, variant, layers, [code])
            assert report["coverage"]["viaDrills"]["verifiedVias"] == 5
            summary[name] = report["issues"]
            check_rail_guard(exported["baselineVias"], base, variant, code)
        for defect, codes in [
            ("diameter", ["VIA_DRILL_DIAMETER"]),
            ("offset", ["VIA_DRILL_UNMATCHED", "VIA_IPC_MISSING"]),
            ("subset", ["VIA_DRILL_FILE_CONFLICT", "VIA_DRILL_AMBIGUOUS"]),
        ]:
            archive = folder / (defect + ".zip")
            fault(base, archive, defect)
            result = check(folder, defect, archive, ipc, layers, codes)
            summary[defect] = result["issues"]
            assert result["coverage"]["viaDrills"]["verifiedVias"] == 5
            hit = next(i for i in result["issues"] if i.get("net") == "VCC")
            assert math.dist(hit["positionMm"], [4.064, 4.191]) < 0.00001, hit
            if defect == "diameter":
                assert math.isclose(
                    hit["drill"]["diameterMm"], 0.5072
                ) and math.isclose(hit["ipcDiameterMm"], 0.4572)
            if defect == "offset":
                assert math.isclose(hit["centerOffsetMm"], 0.04, abs_tol=0.00001)
    return summary


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cli", required=True)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()
    root = args.out.resolve()
    root.mkdir(parents=True, exist_ok=False)
    result = {str(layers): run(args.cli, root, layers) for layers in (4, 6)}
    (root / "verified.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    )
    print(
        "Native 4/6-layer via, tool mismatch, offset, subset conflict and spacing checks passed."
    )


if __name__ == "__main__":
    main()
