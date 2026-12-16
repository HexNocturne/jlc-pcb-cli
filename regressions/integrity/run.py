"""Run engineering integrity checks against separate four- and six-copper-layer LCEDA projects."""

import argparse
import json
import math
import os
import runpy
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TEMPLATE = ROOT.parent / "production" / "coupon.epcb2"
CHECK = ROOT.parents[1] / "scripts" / "check-integrity.py"
MIL = 0.0254
WIDTHS = {
    "SIG_OK": 0.36,
    "SIG_BAD": 0.10,
    "PWR_OK": 0.508,
    "PWR_BAD": 0.127,
    "SIG_GAP": 0.36,
}
ROWS = {"SIG_OK": 100, "SIG_BAD": 170, "PWR_OK": 250, "PWR_BAD": 300, "SIG_GAP": 365}
HEIGHTS = {4: [0.2, 1.095, 0.2], 6: [0.2, 0.20, 0.20, 0.66, 0.2]}


def cli(binary, *args):
    run = subprocess.run(
        [binary, *map(str, args)], check=False, capture_output=True, text=True
    )
    if run.returncode:
        raise RuntimeError(run.stderr.strip() or run.stdout[:1500])
    result = json.loads(run.stdout)
    if not result["ok"]:
        raise RuntimeError(result.get("error"))
    return result["value"]


def write_project(folder, count):
    project_uuid = uuid.uuid4().hex
    pcb_uuid = uuid.uuid4().hex[:16]
    folder.mkdir()
    (folder / "pcb").mkdir()
    project = folder / "Integrity.eprj3"
    project.write_text(
        json.dumps(
            {
                "name": "Integrity",
                "uuid": project_uuid,
                "format": "folder",
                "boards": [],
                "config": {},
            }
        )
    )
    # Reuse the editor-generated non-geometric records only. All copper, all layer
    # spacings and the reference net are specific to this fixture.
    records = []
    doc = None
    layer_template = None
    for line in TEMPLATE.read_text().splitlines():
        key, v = (json.loads(x) for x in line.rstrip("|").split("||", 1))
        kind = key["type"]
        if kind == "DOCHEAD":
            doc = v["docType"]
        if doc != "PCB":
            continue
        if kind in {"NET", "PAD", "LINE", "COMPONENT", "PAD_NET", "ATTR"}:
            continue
        if kind == "DOCHEAD":
            v["uuid"] = pcb_uuid
        elif kind == "META":
            v["title"] = "Integrity"
        elif kind == "LAYER":
            if v["layerType"] == "SUBSTRATE":
                layer_template = v
                continue
            if v["layerType"] == "SIGNAL":
                v["use"] = v["show"] = v["layerId"] in range(15, 15 + count - 2)
        elif kind == "LAYER_PHYS" and json.loads(key["id"])[1] not in [
            3,
            4,
            5,
            6,
            7,
            8,
        ]:
            continue
        records.append((key, v))

    def add(kind, layer, data):
        records.append(
            (
                {
                    "type": kind,
                    "id": json.dumps([kind, layer], separators=(",", ":")),
                    "ticket": len(records) + 200,
                },
                data,
            )
        )

    copper = [1, *range(15, 15 + count - 2), 2]
    for i, layer in enumerate(copper):
        outer = i in (0, count - 1)
        add(
            "LAYER_PHYS",
            layer,
            {
                "material": "1 oz" if outer else "0.5 oz",
                "thickness": (0.035 if outer else 0.0175) / MIL,
                "permittivity": 0,
                "lossTangent": 0,
                "isKeepIsland": True,
                "zIndex": 1000 + 2 * i,
            },
        )
        if i < len(copper) - 1:
            dielectric = 361 + i
            add(
                "LAYER",
                dielectric,
                {
                    **layer_template,
                    "layerId": dielectric,
                    "layerName": f"Dielectric{i + 1}",
                },
            )
            add(
                "LAYER_PHYS",
                dielectric,
                {
                    "material": f"FR4 test ply {i + 1}",
                    "thickness": HEIGHTS[count][i] / MIL,
                    "permittivity": 4.2,
                    "lossTangent": 0.016,
                    "isKeepIsland": True,
                    "zIndex": 1001 + 2 * i,
                },
            )
    source = folder / "pcb" / "Integrity.epcb2"
    source.write_text(
        "".join(
            "||".join(json.dumps(x, separators=(",", ":")) for x in r) + "|\n"
            for r in records
        )
    )
    return project, source, pcb_uuid


def populate(binary, session, folder, pcb_uuid, count):
    deadline = time.monotonic() + 40
    while True:
        pcbs = cli(
            binary,
            "invoke",
            "--session",
            session,
            "--code",
            "return (await eda.dmt_Pcb.getAllPcbsInfo()) || []",
        )
        if any(p["uuid"] == pcb_uuid for p in pcbs):
            break
        if time.monotonic() > deadline:
            raise RuntimeError("new local PCB did not load")
        time.sleep(0.4)
    fn = folder / "build.js"
    js = """const tab=await eda.dmt_EditorControl.openDocument(PCB_UUID);
if(!await eda.dmt_EditorControl.waitForDocumentReady(tab,20000)) throw Error("PCB not ready");
const mm=0.0254, rows=ROWS, widths=WIDTHS;
for(const net of Object.keys(rows)){
 const y=rows[net], width=widths[net]/mm;
 await eda.pcb_PrimitiveLine.create(net,1,200,y,800,y,width);
 for(const [pin,x] of [["S",200],["L",800]]) await eda.pcb_PrimitivePad.create(1,pin,x,y,0,["RECT",25,25,0],net,null,0,0,0,false,1);
}
const fill=eda.pcb_MathPolygon.createPolygon([40,40,"L",960,40,960,350,480,350,480,380,960,380,960,560,40,560,40,40]);
await eda.pcb_PrimitiveFill.create(15,fill,"GND",0);
await eda.pcb_PrimitiveVia.create("GND",80,80,14,28);
await eda.pcb_PrimitiveLine.create("GND",1,80,80,130,80,12);
await eda.pcb_PrimitivePad.create(1,"G",130,80,0,["RECT",25,25,0],"GND",null,0,0,0,false,1);
if(COUNT===6) {
 const lowerPlane=eda.pcb_MathPolygon.createPolygon([40,40,"L",960,40,960,560,40,560,40,40]);
 await eda.pcb_PrimitiveFill.create(17,lowerPlane,"GND",0);
 await eda.pcb_PrimitiveLine.create("PWR_INNER",16,200,250,800,250,0.508/mm);
 await eda.pcb_PrimitiveLine.create("SIG_INNER",16,200,190,800,190,0.18/mm);
 for(const [net,y] of [["DP",420],["DN",420+0.45/mm]]){
    await eda.pcb_PrimitiveLine.create(net,1,200,y,800,y,0.27/mm);
 }
 await eda.pcb_Drc.createDifferentialPair("PAIR","DP","DN");
}
if(!await eda.pcb_Document.save()) throw Error("save failed");
const stack=await eda.pcb_Layer.getStackup();
const lines=(await eda.pcb_PrimitiveLine.getAll()).map(p=>({id:p.primitiveId,net:p.net,widthMm:p.lineWidth*mm,layer:p.layer,
  start:[p.startX*mm,p.startY*mm],end:[p.endX*mm,p.endY*mm]}));
const fills=(await eda.pcb_PrimitiveFill.getAll()).map(f=>[f.net,f.layer]);
const ipc=await eda.pcb_ManufactureData.getIpcD356AFile("reference");
return {stack,lines,fills,ipc:await ipc.text()};
"""
    for token, value in [
        ("PCB_UUID", pcb_uuid),
        ("ROWS", ROWS),
        ("WIDTHS", WIDTHS),
        ("COUNT", count),
    ]:
        js = js.replace(token, json.dumps(value))
    fn.write_text(js)
    return cli(binary, "invoke", "--session", session, "--code-file", fn)


def verify_readback(snapshot, count):
    stack = snapshot["stack"]
    assert stack["unit"] == "mil", stack
    copper = [l for l in stack["layers"] if l["kind"] == "copper"]
    assert [l["layerId"] for l in copper] == [1, *range(15, 15 + count - 2), 2], copper
    for i, l in enumerate(copper):
        target = 0.035 if i in (0, count - 1) else 0.0175
        assert math.isclose(l["thickness"] * MIL, target, abs_tol=1e-5), l
    ply = [l for l in stack["layers"] if l["kind"] == "dielectric"]
    assert len(ply) == count - 1, ply
    for layer, height in zip(ply, HEIGHTS[count]):
        assert math.isclose(layer["thickness"] * MIL, height, abs_tol=1e-5), layer
        assert abs(layer["permittivity"] - 4.2) < 1e-6, layer
    lines = {l["net"]: l for l in snapshot["lines"]}
    for net, width in WIDTHS.items():
        assert lines[net]["layer"] == 1 and math.isclose(
            lines[net]["widthMm"], width, abs_tol=1e-4
        ), lines[net]
    assert ["GND", 15] in snapshot["fills"] and "GND " in snapshot["ipc"], snapshot

    if count == 6:
        assert ["GND", 17] in snapshot["fills"]
        assert (
            lines["PWR_INNER"]["layer"] == 16
            and abs(lines["PWR_INNER"]["widthMm"] - 0.508) < 1e-4
        )
        assert lines["SIG_INNER"]["layer"] == 16
        assert abs(lines["SIG_INNER"]["widthMm"] - 0.18) < 1e-4
        assert {lines[n]["layer"] for n in ("DP", "DN")} == {1}
        gap = (
            abs(lines["DP"]["start"][1] - lines["DN"]["start"][1])
            - (lines["DP"]["widthMm"] + lines["DN"]["widthMm"]) / 2
        )
        assert abs(gap - 0.18) < 1e-4


def persist(path, obj):
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def specifications(count):
    def rail(net, layer=1):
        y = ROWS.get(net, 250) * MIL
        return {
            "net": net,
            "temperatureC": 20,
            "maxDropMv": 30,
            "sources": [{"layer": layer, "x": 200 * MIL, "y": y, "voltageV": 3.3}],
            "loads": [{"layer": layer, "x": 800 * MIL, "y": y, "currentA": 1}],
        }

    def trace(net, layer=1, refs=(15,), reference="GND"):
        return {
            "net": net,
            "targetOhm": 50,
            "tolerancePercent": 15,
            "referenceNet": reference,
            "references": {str(layer): list(refs)},
        }

    clean = [trace("SIG_OK")]
    rails = [rail("PWR_OK")]
    failures = [trace("SIG_BAD")]
    if count == 6:
        clean.append(trace("SIG_INNER", 16, (15, 17)))
        diff = trace("DP")
        del diff["net"]
        diff.update(pair=["DP", "DN"], targetOhm=90)
        clean.append(
            {**{k: v for k, v in diff.items() if k != "pair"}, "nativePair": "PAIR"}
        )
        failures.append(dict(diff, targetOhm=110, tolerancePercent=10))
        rails.append(rail("PWR_INNER", 16))
    return {
        "clean": ({"power": rails, "impedance": clean}, 0),
        "over-limit": (
            {"power": [rail("PWR_BAD")], "impedance": failures},
            1,
        ),
        "plane-gap": ({"impedance": [trace("SIG_GAP")]}, 1),
        "unproven-net": ({"impedance": [trace("SIG_OK", reference="ABSENT_GND")]}, 2),
    }


def same_point(actual, expected):
    assert len(actual) == len(expected) == 2 and math.dist(actual, expected) < 1e-4, (
        actual,
        expected,
    )


def verify_report(report, count, case, snapshot):
    by_net = {line["net"]: line for line in snapshot["lines"]}
    assert report["layerCount"] == count, report
    expected_ids = [1, *range(15, 15 + count - 2), 2]
    assert [r["id"] for r in report["copperLayers"]] == expected_ids, report[
        "copperLayers"
    ]
    for r in report["copperLayers"]:
        assert math.isclose(
            r["thicknessMm"], 0.035 if r["id"] in (1, 2) else 0.0175, abs_tol=1e-5
        ), r
    cam = report["cam"]
    assert cam["layerOrder"] == [
        ".gtl",
        *[f".g{i}" for i in range(1, count - 1)],
        ".gbl",
    ], cam
    assert cam["ipcElectricalPoints"] >= 2, cam
    assert all(len(cam["sha256"][name]) == 64 for name in ("board.zip", "board.356")), (
        cam
    )
    summary = {}
    for rail in report.get("power", []):
        net = rail["net"]
        line = by_net[net]
        assert rail["status"] == ("issues" if net == "PWR_BAD" else "passed"), rail
        # Hand calculation at 20 C: 1 A * rho * length / (width * copper thickness).
        thickness = 0.0175 if net == "PWR_INNER" else 0.035
        drop_mv = 1000 * 1.7241e-5 * (600 * MIL) / (WIDTHS.get(net, 0.508) * thickness)
        assert math.isclose(rail["worstDropMv"], drop_mv, rel_tol=0.001), rail
        (branch,) = rail["branches"]
        assert branch["id"] == line["id"] and branch["layer"] == line["layer"], branch
        same_point(branch["a"], line["start"])
        same_point(branch["b"], line["end"])
        (load,) = rail["loads"]
        same_point([load["x"], load["y"]], line["end"])
        assert math.isclose(abs(branch["currentA"]), 1, rel_tol=1e-6)
        if net == "PWR_BAD":
            assert any(
                f["code"] == "drop-exceeded" and line["id"] in f["connectedIds"]
                for f in rail["findings"]
            ), rail
        if net == "PWR_BAD":
            (span,) = rail["overBudgetSpans"]
            x = line["start"][0] + (line["end"][0] - line["start"][0]) * 30 / drop_mv
            same_point(span["a"], [x, line["start"][1]])
            same_point(span["b"], line["end"])
        summary[net] = {
            "status": rail["status"],
            "dropMv": rail["worstDropMv"],
            "expectedMv": drop_mv,
            "layer": line["layer"],
            "copperMm": thickness,
            "id": line["id"],
            "loadMm": line["end"],
            "overBudgetSpans": rail["overBudgetSpans"],
        }
    if count == 6 and case == "clean":
        assert math.isclose(
            summary["PWR_INNER"]["dropMv"] / summary["PWR_OK"]["dropMv"],
            2,
            rel_tol=0.001,
        )
    for signal in report["impedance"]:
        net = signal["nets"][0]
        line = by_net[net]
        (section,) = signal["sections"]
        status = {
            "clean": "passed",
            "over-limit": "issues",
            "plane-gap": "issues",
            "unproven-net": "incomplete",
        }[case]
        assert signal["status"] == section["status"] == status, (net, section)
        assert line["id"] in section["ids"] and section["layer"] == line["layer"], (
            section
        )
        same_point(section["a"], line["start"])
        same_point(section["b"], line["end"])
        assert math.isclose(section["widthMm"], line["widthMm"], abs_tol=1e-4)
        assert math.isclose(
            section["copperThicknessMm"],
            0.0175 if net == "SIG_INNER" else 0.035,
            abs_tol=1e-5,
        )
        if net == "SIG_INNER":
            assert set(map(int, section["referenceLayers"])) == {15, 17}
        if net == "DP":
            assert set(section["ids"]) == {line["id"], by_net["DN"]["id"]}
            assert abs(section["edgeGapMm"] - 0.18) < 1e-4
        estimate = section["estimatedOhm"]
        # Broad physical ranges are independent checks in addition to each rule's actual tolerance.
        ranges = {
            "SIG_OK": (40, 58),
            "SIG_BAD": (68, 110),
            "SIG_INNER": (42, 58),
            "DP": (74, 105),
            "SIG_GAP": (40, 58),
        }
        low, high = ranges[net]
        assert low < estimate < high, (net, estimate)
        sample = {
            "id": line["id"],
            "status": status,
            "layer": section["layer"],
            "estimatedOhm": estimate,
            "startMm": section["a"],
            "endMm": section["b"],
            "copperMm": section["copperThicknessMm"],
        }
        if case in ("plane-gap", "unproven-net"):
            (problem,) = section["referenceGaps"]
            seen = problem["observed"]
            assert (
                seen["continuous"] is (False if case == "plane-gap" else None)
                and int(problem["layer"]) == 15
            ), problem
            assert seen["missingReferenceAreaMm2"] > 0
            assert seen["missingReferenceLengthMm"] > 0
            assert (seen["missingCopperLengthMm"] > 0) == (case == "plane-gap")
            assert (seen["missingCopperAreaMm2"] > 0) == (case == "plane-gap")
            cuts = [row for row in cam["connectedGaps"] if row["signalNet"] == net]
            assert {row["kind"] for row in cuts} == (
                {"missingCopper", "missingReference"} if case == "plane-gap"
                else {"missingReference"}
            )
            assert all(row["referenceLayer"] == 15 and row["lengthMm"] > 0 for row in cuts)
            x, y = seen["positionMm"]
            assert 199 * MIL <= x <= 801 * MIL and abs(y - line["start"][1]) < 0.4, (
                line,
                seen,
            )
            if net == "SIG_GAP":
                # Intentionally removed copper begins only after x=480 mil.
                assert x >= 480 * MIL - 0.002, seen
            sample.update(missingPlaneMm=[x, y], referenceNet=seen["net"])
        summary["/".join(signal["nets"])] = sample
    expected_nets = {
        "clean": {"PWR_OK", "SIG_OK"}
        | ({"SIG_INNER", "PWR_INNER", "DP/DN"} if count == 6 else set()),
        "over-limit": {"PWR_BAD", "SIG_BAD"} | ({"DP/DN"} if count == 6 else set()),
        "plane-gap": {"SIG_GAP"},
        "unproven-net": {"SIG_OK"},
    }
    assert set(summary) == expected_nets[case], (case, summary)
    return summary


def run_cases(binary, sid, folder, count, snapshot):
    results = {}
    for case, (spec, expected_rc) in specifications(count).items():
        spec_file = folder / f"{case}-spec.json"
        result_file = folder / f"{case}-report.json"
        persist(spec_file, spec)
        ran = subprocess.run(
            [
                sys.executable,
                str(CHECK),
                "--cli",
                binary,
                "--session",
                sid,
                "--spec",
                str(spec_file),
                "--out",
                str(result_file),
            ],
            capture_output=True,
            text=True,
            timeout=200,
            check=False,
        )
        if not result_file.is_file():
            raise RuntimeError(
                f"{case}: CLI did not return report: {ran.stdout} {ran.stderr}"
            )
        report = json.loads(result_file.read_text())
        if ran.returncode != expected_rc:
            raise AssertionError(
                f"{case}: expected exit {expected_rc}, got {ran.returncode}. Inspect {result_file}: {ran.stderr}"
            )
        results[case] = verify_report(report, count, case, snapshot)
    return results


def verify_connected_gaps():
    from shapely.geometry import LineString

    merge = runpy.run_path(str(CHECK.with_name("integrity-reference.py")))["connected_gaps"]
    a = ("a", LineString([(0, 0), (1, 0)]))
    pieces = [
        a,
        ("overlap", LineString([(0.5, 0), (1, 0)])),
        ("bend", LineString([(1, 0), (1, 1)])),
        ("branch", LineString([(1, 0.5), (1.5, 0.5)])),
        ("separate", LineString([(1, 1.001), (1, 2)])),
    ]
    key = (0, "P", "L1", "L2", "missingCopper")
    groups = {key: pieces}
    for index, other in enumerate((1, "N", "L3", "L4", "missingReference")):
        groups[key[:index] + (other,) + key[index + 1:]] = [a]
    gaps = merge(groups)
    assert len(gaps) == 7
    assert gaps[0]["ids"] == ["a", "bend", "branch", "overlap"]
    assert gaps[0]["lengthMm"] == 2.5 and gaps[0]["boundsMm"] == [0, 0, 1.5, 1]
    assert gaps[-1]["ids"] == ["separate"] and math.isclose(gaps[-1]["lengthMm"], 0.999)


def main():
    verify_connected_gaps()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cli", default=os.environ.get("LCEDA_CLI"))
    ap.add_argument(
        "--out",
        type=Path,
        required=True,
        help="new local directory for sample boards, input specifications and actual reports",
    )
    args = ap.parse_args()
    if not args.cli:
        ap.error("supply --cli or LCEDA_CLI")
    if not shutil.which(args.cli):
        ap.error("LCEDA CLI executable not found")
    if not CHECK.is_file():
        ap.error(f"missing {CHECK}")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    all_results = {}
    for count in (4, 6):
        folder = out / f"{count}-layer"
        project, source, pcb_uuid = write_project(folder, count)
        valid = cli(args.cli, "format", "validate", "--file", source)
        if not valid["ok"]:
            raise RuntimeError(valid)
        sid = cli(args.cli, "open", "--headless", "--path", project)["sessionId"]
        try:
            snapshot = populate(args.cli, sid, folder, pcb_uuid, count)
            persist(folder / "readback.json", snapshot)
            verify_readback(snapshot, count)
            all_results[str(count)] = run_cases(args.cli, sid, folder, count, snapshot)
        finally:
            cli(args.cli, "session", "close", "--session", sid)
        print(f"{count}-layer board passed four CLI checks", flush=True)
    persist(out / "verified.json", all_results)


if __name__ == "__main__":
    main()
