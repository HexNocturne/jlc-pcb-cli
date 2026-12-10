"""Build independent LCEDA plane coupons and exercise the live power/return check."""

import argparse
import base64
import json
import math
import os
import runpy
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SEED = runpy.run_path(str(HERE.parent / "integrity" / "run.py"))
CHECK = HERE.parents[1] / "scripts" / "check-plane-power.py"
MIL = 0.0254


def build(binary, folder, layers, open_return=False):
    project, source, pcb_uuid = SEED["write_project"](folder, layers)
    cli = SEED["cli"]
    validation = cli(binary, "format", "validate", "--file", source)
    if not validation["ok"]:
        raise RuntimeError(validation)
    sid = cli(binary, "open", "--headless", "--path", project)["sessionId"]
    try:
        deadline = time.monotonic() + 40
        while True:
            pcbs = cli(
                binary,
                "invoke",
                "--session",
                sid,
                "--code",
                "return (await eda.dmt_Pcb.getAllPcbsInfo()) || []",
            )
            if any(p["uuid"] == pcb_uuid for p in pcbs):
                break
            if time.monotonic() > deadline:
                raise RuntimeError("new local PCB did not load")
            time.sleep(0.4)
        args = {"pcbUuid": pcb_uuid, "layers": layers, "openReturn": open_return}
        data = cli(
            binary,
            "invoke",
            "--session",
            sid,
            "--code-file",
            HERE / "build.js",
            "--args",
            json.dumps(args),
        )
        (folder / "fabrication.zip").write_bytes(
            base64.b64decode(data.pop("gerber"), validate=True)
        )
        ipc = data.pop("ipc")
        (folder / "nets.356").write_text(ipc)
        SEED["persist"](folder / "readback.json", data)
        copper = [
            layer for layer in data["stack"]["layers"] if layer["kind"] == "copper"
        ]
        assert [layer["layerId"] for layer in copper] == [
            1,
            *range(15, 15 + layers - 2),
            2,
        ], copper
        assert len(data["vias"]) == 6 and all(
            abs(v["holeMm"] - 18 * MIL) < 1e-5 for v in data["vias"]
        ), data
        for net in ("GND", "VCC"):
            assert (
                sum(line.startswith("317" + net) for line in ipc.splitlines()) == 3
            ), ipc
            assert (
                sum(line.startswith("327" + net) for line in ipc.splitlines()) == 3
            ), ipc
        assert {(f["net"], f["layer"]) for f in data["fills"]} == {
            ("VCC", 15),
            ("GND", 16 if layers == 4 else 17),
        }, data
    except BaseException:
        cli(binary, "session", "close", "--session", sid)
        raise
    return sid, data


def spec(total=1.5, minimum=3.20):
    def port(net, x, y):
        return {
            "net": net,
            "layer": 1,
            "x": round(x * MIL, 6),
            "y": round(y * MIL, 6),
            "radiusMm": 0.32,
        }

    def terminals(x, offset):
        return {
            "positive": port("VCC", x, 165 + offset),
            "negative": port("GND", x, 420 + offset),
        }

    return {
        "source": {"voltageV": 3.3, **terminals(110, 0)},
        "loads": [
            {
                "id": name,
                "currentA": total * f,
                "minVoltageV": minimum,
                **terminals(890, shift),
            }
            for name, shift, f in [("LOAD_A", -32, 2 / 3), ("LOAD_B", 32, 1 / 3)]
        ],
        "temperatureC": 20,
        "viaPlatingMm": 0.025,
        "meshMm": 0.30,
    }


def verify_artwork(folder, layers, open_return):
    """Read the independently exported CAM and measure each actual metal neck."""
    import warnings

    from shapely.geometry import LineString
    from shapely.ops import unary_union

    analyzer = runpy.run_path(str(HERE.parents[1] / "scripts" / "production-dfm.py"))[
        "run"
    ]
    named = {}
    holes = set()

    def collect(ext, regions):
        for net in ("VCC", "GND"):
            named[ext, net] = unary_union(
                [polygon for polygon, labels in regions if labels == (net,)]
            )

    def barrel(_poly, center, _layers, labels):
        assert center is not None and len(labels) == 1, (center, labels)
        holes.add((*center, labels[0]))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        board = analyzer(
            folder / "fabrication.zip",
            folder / "nets.356",
            expected_layers=layers,
            inspect_copper=collect,
            inspect_barrel=barrel,
        )
    notes = {
        str(w.message) for w in caught if not issubclass(w.category, DeprecationWarning)
    }
    assert all("G90 header statement found after end of header" in n for n in notes), (
        notes
    )
    assert len(holes) == 6 and {n for _, _, _, n in holes} == {"VCC", "GND"}, holes
    assert board["coverage"]["testPoints"] == 12, board
    assert {(i["code"], i["net"]) for i in board["issues"]} == (
        {("OPEN", "GND")} if open_return else set()
    ), board
    necks = {}
    for net, ext, x in [
        ("VCC", ".g1", 425),
        ("GND", ".g2" if layers == 4 else ".g3", 685),
    ]:
        shape = named[ext, net].intersection(LineString([(x * MIL, 0), (x * MIL, 16)]))
        expected = 0 if net == "GND" and open_return else 0.6096
        assert math.isclose(shape.length, expected, abs_tol=0.0001), (net, shape.length)
        necks[net] = round(shape.length, 5)
    summary = {
        "sourceGerberLayers": board["coverage"]["orderedCopperLayers"],
        "barrels": len(holes),
        "ipcPoints": board["coverage"]["testPoints"],
        "neckWidthMm": necks,
        "dfm": board["status"],
    }
    SEED["persist"](folder / "verified-artwork.json", summary)
    return summary


def run_check(binary, sid, folder, name, specification):
    case_file = folder / (name + "-spec.json")
    report_file = folder / (name + "-report.json")
    SEED["persist"](case_file, specification)
    proc = subprocess.run(
        [
            sys.executable,
            str(CHECK),
            "--cli",
            binary,
            "--session",
            sid,
            "--spec",
            str(case_file),
            "--out",
            str(report_file),
        ],
        text=True,
        capture_output=True,
        timeout=480,
        check=False,
    )
    if not report_file.is_file():
        raise RuntimeError(proc.stdout + proc.stderr)
    return proc.returncode, json.loads(report_file.read_text())


def electrical_values(report, specification):
    expected = {load["id"]: load for load in specification["loads"]}
    assert {r["id"] for r in report["loads"]} == set(expected), report
    measured = {}
    total = sum(p["currentA"] for p in expected.values())
    for load in report["loads"]:
        name = load["id"]
        expect = expected[name]
        vpos, vneg = load["positiveV"], load["negativeV"]
        assert 0 < vneg < vpos < 3.3, load
        assert math.isclose(vpos - vneg, load["deliveredV"], abs_tol=2e-6), load
        assert math.isclose(1e3 * (3.3 - vpos), load["supplyDropMv"], abs_tol=0.003), (
            load
        )
        assert math.isclose(1e3 * vneg, load["returnRiseMv"], abs_tol=0.003), load
        assert math.isclose(
            1e3 * (3.3 - load["deliveredV"]), load["loopDropMv"], abs_tol=0.003
        ), load
        assert math.isclose(load["currentA"], expect["currentA"], abs_tol=1e-9), load
        # Current traverses each full rectangular neck. Additional spreading,
        # pads and series barrels increase each drop. Allow mesh sensitivity.
        for length, value in [
            (6.35, load["supplyDropMv"]),
            (5.08, load["returnRiseMv"]),
        ]:
            lower = 1e3 * total * 1.7241e-5 * length / (0.6096 * 0.0175)
            assert 0.9 * lower < value < lower + 70 * total, (load, lower, value)
        measured[name] = {
            k: load[k]
            for k in (
                "positiveV",
                "negativeV",
                "deliveredV",
                "loopDropMv",
                "supplyDropMv",
                "returnRiseMv",
                "currentA",
            )
        }
    return measured


def verify_conduction(report, specification, layers, readback):
    total = sum(l["currentA"] for l in specification["loads"])
    necks = {}
    expected = {
        "VCC": ("supply", 15, 300, 550, 165),
        "GND": ("return", 16 if layers == 4 else 17, 585, 785, 420),
    }
    for net, (path, layer, lo, hi, cy) in expected.items():
        found = [
            b
            for b in report["bottlenecks"]
            if b["net"] == net
            and b["kind"] == "plane-current-constriction"
            and b["layer"] == layer
            and lo * MIL <= b["x"] <= hi * MIL
            and abs(b["y"] - cy * MIL) <= 12 * MIL
        ]
        assert len(found) == 1, (net, report["bottlenecks"])
        neck = found[0]
        assert neck["path"] == path and math.isclose(
            neck["section"]["widthMm"], 0.6096, abs_tol=0.005
        ), neck
        assert (
            abs(neck["section"]["estimatedSectionCurrentA"] - total) < 0.04 * total
        ), neck
        assert neck["currentDirection"][0] * (1 if net == "VCC" else -1) > 0.98, neck
        necks[net] = {
            "path": path,
            "layer": layer,
            "xyMm": neck["atMm"],
            "widthMm": neck["section"]["widthMm"],
            "sectionCurrentA": neck["section"]["estimatedSectionCurrentA"],
        }
    cover = report["coverage"]
    assert cover["layerCount"] == layers and len(cover["barrels"]) == 6, cover
    assert {v["id"] for v in cover["barrels"]} == {v["id"] for v in readback["vias"]}, (
        cover["barrels"]
    )
    ids = [x["id"] for x in cover["copperLayers"]]
    top_segs = [v for v in report["viaSegments"] if v["fromLayer"] == 1]
    assert len(top_segs) == 6, top_segs
    for via in report["viaSegments"]:
        net = via["net"]
        cy = expected[net][-1]
        if abs(via["x"] - 160 * MIL) < 1e-4:
            current = total
        else:
            assert abs(via["x"] - 840 * MIL) < 1e-4, via
            current = -specification["loads"][0 if via["y"] < cy * MIL else 1][
                "currentA"
            ]
        if net == "GND":
            current = -current
        if ids.index(via["fromLayer"]) >= ids.index(expected[net][1]):
            current = 0.0  # Pads on other layers are blind alleys.
        assert math.isclose(via["currentA"], current, abs_tol=1e-6), via
        barrel_area = math.pi * 0.025 * (18 * MIL + 0.025)
        assert math.isclose(via["areaMm2"], barrel_area, rel_tol=1e-4), via
        assert math.isclose(
            via["resistanceOhm"],
            1.7241e-5 * via["lengthMm"] / barrel_area,
            rel_tol=0.001,
        ), via
    assert len(report["refinements"]) >= 2 and report["kclResidualA"] < 1e-7, report
    return necks


def verify_open_report(report):
    assert report["status"] == "incomplete" and not report["loads"], report
    issues = report["coverage"]["camIssuesOnRequestedNets"]
    assert (
        len(issues) == 1 and issues[0]["code"] == "OPEN" and issues[0]["net"] == "GND"
    ), issues
    gap = issues[0]["nearestGapCandidate"]
    assert gap["layer"] == ".g2" and math.isclose(gap["gapMm"], 5.08, abs_tol=0.003), (
        gap
    )
    assert 585 * MIL <= gap["positionMm"][0] <= 785 * MIL, gap
    return {"net": "GND", "gap": gap}


def scenarios(binary, folder, layers, broken):
    sid, readback = build(binary, folder, layers, broken)
    try:
        result = {"artwork": verify_artwork(folder, layers, broken), "scenarios": {}}
        cases = result["scenarios"]
        if broken:
            code, report = run_check(binary, sid, folder, "open", spec())
            assert code == 2, report
            cases["open"] = verify_open_report(report)
            return result
        for name, definition, code_expected in [
            ("nominal", spec(), 0),
            ("half-load", spec(total=0.75), 0),
            ("tight-voltage-budget", spec(), 1),
        ]:
            if name == "tight-voltage-budget":
                definition["loads"][0]["minVoltageV"] = 3.27
            code, report = run_check(binary, sid, folder, name, definition)
            assert code == code_expected, (
                name,
                report.get("error"),
                report.get("findings"),
            )
            measurements = electrical_values(report, definition)
            necks = verify_conduction(report, definition, layers, readback)
            for load in report["loads"]:
                assert load["status"] == (
                    "issues"
                    if code_expected == 1 and load["id"] == "LOAD_A"
                    else "passed"
                ), load
                for polarity in ("positive", "negative"):
                    matching = next(
                        x for x in definition["loads"] if x["id"] == load["id"]
                    )
                    assert load[polarity] == matching[polarity], load
            cases[name] = {
                "status": report["status"],
                "loads": measurements,
                "necks": necks,
                "kclResidualA": report["kclResidualA"],
                "maxMeshSensitivityMv": max(
                    l["meshSensitivityMv"] for l in report["loads"]
                ),
            }
        for load in ("LOAD_A", "LOAD_B"):
            for key in ("supplyDropMv", "returnRiseMv", "loopDropMv"):
                nominal = cases["nominal"]["loads"][load][key]
                assert math.isclose(
                    cases["half-load"]["loads"][load][key], nominal / 2, rel_tol=0.002
                )
                assert math.isclose(
                    cases["tight-voltage-budget"]["loads"][load][key],
                    nominal,
                    rel_tol=0.001,
                )
        if layers == 4:
            invalid = spec()
            invalid["loads"][0]["negative"]["y"] = (
                7.8  # Exposed substrate between the two domains.
            )
            code, report = run_check(binary, sid, folder, "detached-port", invalid)
            assert (
                code == 2 and report["status"] == "incomplete" and not report["loads"]
            ), report
            assert any(
                "LOAD_A.negative" in finding for finding in report["findings"]
            ), report
            cases["detached-port"] = {
                "status": report["status"],
                "findings": report.get("findings", []),
                "terminal": invalid["loads"][0]["negative"],
            }
        return result
    finally:
        SEED["cli"](binary, "session", "close", "--session", sid)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cli", default=os.environ.get("LCEDA_CLI", "lceda-pro"))
    ap.add_argument(
        "--out",
        type=Path,
        required=True,
        help="new directory for local fixture projects and each input/report",
    )
    args = ap.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    summaries = {}
    for size, broken in [(4, False), (6, False), (4, True)]:
        key = f"{size}-layer" + ("-open" if broken else "")
        summaries[key] = scenarios(args.cli, out / key, size, broken)
        print(f"{key} verified", flush=True)
    SEED["persist"](out / "verified.json", summaries)


if __name__ == "__main__":
    main()
