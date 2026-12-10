"""Replay the Rev A PD/eFuse/two-buck analyses from a single native PCB acquisition."""

import argparse
import json
import math
import runpy
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from acquire import SCRIPTS, SKILL, acquire, sha, write_json
from copper import measure, read_capture

HERE = Path(__file__).resolve().parent


def imported_layout(snap):
    spec = json.loads((SKILL / "regressions/buck-layout/pdu.json").read_text())
    report = {}
    runpy.run_path(str(SCRIPTS / "check-buck-layout.py"))["assess_snapshot"](
        spec, snap, report
    )
    if report["status"] != "passed" or report["camIssueCount"]:
        raise ValueError("Power layout or copper manufacturing checks failed")
    return report


def run(script, *args):
    subprocess.run([sys.executable, str(HERE / script), *map(str, args)], check=True)


def native_inputs(native, out, cached_copper=None):
    evidence, snap = read_capture(native)
    layout = imported_layout(snap)
    layout_path = out / "layout.json"
    write_json(layout_path, layout)
    if cached_copper is None:
        copper = measure(native, evidence, snap)
    else:
        copper = json.loads(cached_copper.read_bytes())
        if copper["sourceSha256"] != evidence["sha256"]:
            raise ValueError(
                "Reused copper model belongs to a different native acquisition"
            )
    copper["transferCopper_mOhm"] = copper["matrix"]["input"]["transferMatrix_mOhm"][0][
        1
    ]
    arrays = layout["thermalArrays"]
    pitch = 0.40
    holes = {}
    for array in arrays:
        x, y = array["centerMm"]
        holes[array["ref"]] = [
            v["holeMm"]
            for v in snap["vias"]
            if abs(v["x"] - x) < 2 * pitch and abs(v["y"] - y) < 2 * pitch
        ]
        if len(holes[array["ref"]]) != 16:
            raise ValueError("Thermal geometry differs from validated array")
    copper["thermalGeometry"] = dict(
        boardThicknessMm=snap["stack"]["totalThickness"] * 0.0254,
        bottomGroundAreaMm2=layout["boardAreaMm2"]
        * layout["largestBottomGroundFraction"],
        viaHoleDiametersMm={r: holes[r] for r in ("U2", "U3")},
    )
    copper_path = out / "copper.json"
    write_json(copper_path, copper)
    return evidence, layout, copper


def simulate(native, out, cached_copper=None):
    evidence, _, _ = native_inputs(native, out, cached_copper)
    layout_path = out / "layout.json"
    copper_path = out / "copper.json"
    digest = evidence["sha256"]["schematic-netlist.json"]
    netlist = native / "schematic-netlist.json"
    budget_path = out / "budget.json"
    run("budget.py", "--inputs", copper_path, "--out", budget_path)
    budget = json.loads(budget_path.read_text())
    nominal = next(c for c in budget["corners"] if c["name"] == "nominal")
    # Leave 3% headroom for the normal dynamic case in a current-limited PDO.
    # The exact continuous boundary and the attempted 9 V 3+3 A case remain separate.
    limits = {
        f"{row['pd_V']:g}": min(3.0, row["maximumEqualLoad_A"] * 0.97)
        if row["maximumEqualLoad_A"] < 3.0
        else 3.0
        for row in nominal["rails"]
    }
    if set(limits) != {"9", "12", "15"} or any(
        not math.isfinite(i) or i < 0.5 for i in limits.values()
    ):
        raise ValueError("Load points unavailable for the reference three-PDO source")
    load_path = out / "step-limits.json"
    write_json(load_path, limits)
    run(
        "sequence.py",
        "--netlist",
        netlist,
        "--copper",
        copper_path,
        "--out",
        out / "sequence",
    )
    run(
        "transient.py",
        "--netlist",
        netlist,
        "--layout",
        layout_path,
        "--copper",
        copper_path,
        "--limits",
        load_path,
        "--out",
        out / "transient",
    )
    run("check_budget.py", "--inputs", copper_path)
    run(
        "check_transient.py",
        "--netlist",
        netlist,
        "--layout",
        layout_path,
        "--copper",
        copper_path,
    )
    report = {
        "regressionStatus": "passed",
        "nativeNetlistSha256": digest,
        "nativeDocumentUuid": evidence["documentUuid"],
        "inputDigests": evidence["sha256"],
        "nativePinComparison": evidence["nativePinComparison"],
        "layoutReportSha256": sha(layout_path),
        "copperReportSha256": sha(copper_path),
        "budgetReportSha256": sha(budget_path),
        "sequenceReportSha256": sha(out / "sequence/sequence.json"),
        "transientReportSha256": sha(out / "transient/results.json"),
        "dynamicCurrentTarget_A": limits,
        "interpretation": "Regression success includes deliberately failing electrical/thermal screens. Consult the individual results.",
    }
    write_json(out / "checks.json", report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--project", type=Path)
    group.add_argument("--native", type=Path)
    parser.add_argument(
        "--copper", type=Path, help="reuse copper FEM for the same --native inputs"
    )
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if bool(args.native) == bool(args.cli):
        parser.error(
            "Pass --native for a frozen acquisition, or --cli with optional --project"
        )
    if args.copper and not args.native:
        parser.error("--copper requires a matching --native acquisition")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    if args.native:
        native = args.native.resolve()
    else:
        native = out / "native"
        if args.project:
            acquire(args.cli, args.project.resolve(), native)
        else:
            with tempfile.TemporaryDirectory(prefix="jlc-dual-buck-") as directory:
                with zipfile.ZipFile(HERE / "rev-a.zip") as fixture:
                    fixture.extractall(directory)
                acquire(args.cli, Path(directory) / "hardware/PDU.eprj3", native)
    simulate(native, out, args.copper)


if __name__ == "__main__":
    main()
