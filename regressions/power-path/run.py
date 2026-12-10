"""Run the Rev A charger and hot-plug models on a native schematic export."""

import argparse
import gzip
import hashlib
import json
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from fixture_identity import circuit_signature

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "fixture"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def export_fixture(cli, output):
    rc = runpy.run_path(str(HERE.parent / "simulation/check-rc.py"))["cli"]
    invoke = runpy.run_path(str(HERE.parents[1] / "scripts/repair-pcb.py"))["invoke"]
    with tempfile.TemporaryDirectory(prefix="jlc-power-path-") as temp:
        temp = Path(temp)
        shutil.copytree(FIXTURE / "sch", temp / "sch")
        project = temp / "Breather.eprj3"
        shutil.copyfile(FIXTURE / project.name, project)
        session = rc(cli, "open", "--headless", "--path", str(project))["sessionId"]
        try:
            deadline = time.monotonic() + 45
            while not rc(
                cli,
                "invoke",
                "--session",
                session,
                "--code",
                "return await eda.dmt_Schematic.getAllSchematicPagesInfo() || []",
            ):
                if time.monotonic() >= deadline:
                    raise RuntimeError("fixture schematic did not load")
                time.sleep(0.4)
            code = """
            const pages=await eda.dmt_Schematic.getAllSchematicPagesInfo();
            if(pages.length!==1) throw Error("expected one fixture page");
            const tab=await eda.dmt_EditorControl.openDocument(pages[0].uuid);
            if(!await eda.dmt_EditorControl.waitForDocumentReady(tab,30000)) throw Error("page timeout");
            const doc=await eda.dmt_SelectControl.getCurrentDocumentInfo();
            if(doc.uuid!==pages[0].uuid) throw Error("active page changed");
            const erc=await eda.sch_Drc.check(true,false,true);
            if(!Array.isArray(erc) || erc.length) throw Error("fixture ERC failed: "+JSON.stringify(erc));
            const f=await eda.sch_ManufactureData.getNetlistFile("charge-path","JLCEDA");
            if(!f?.size) throw Error("empty netlist");
            return JSON.parse(await f.text());
            """
            data = invoke(SimpleNamespace(cli=cli, session=session), code)
            output.write_text(
                json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        finally:
            rc(cli, "session", "close", "--session", session)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--cli", help="open the bundled native schematic in this editor"
    )
    source.add_argument(
        "--netlist", type=Path, help="fresh JLCEDA schematic export of the project"
    )
    p.add_argument("--waveform", type=Path)
    p.add_argument("--waveform-report", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--ngspice")
    p.add_argument("--libngspice")
    args = p.parse_args()
    if args.netlist and (not args.waveform or not args.waveform_report):
        p.error(
            "--netlist also needs --waveform and --waveform-report from the same run"
        )
    if args.cli and (args.waveform or args.waveform_report):
        p.error("the native fixture has its own validated reference waveform")
    dest = args.out.resolve()
    dest.mkdir(parents=True, exist_ok=False)
    if args.cli:
        netlist = dest / "schematic-netlist.json"
        export_fixture(args.cli, netlist)
        waveform = dest / "last-cycle.csv"
        waveform.write_bytes(
            gzip.decompress((FIXTURE / "last-cycle.csv.gz").read_bytes())
        )
        report = json.loads((FIXTURE / "baseline.json").read_text())
    else:
        netlist = args.netlist.resolve()
        waveform = args.waveform.resolve()
        report = json.loads(args.waveform_report.read_text())
    raw = netlist.read_bytes()
    signature = circuit_signature(json.loads(raw))
    source_sha = digest(raw)
    wave_sha = digest(waveform.read_bytes().replace(b"\r\n", b"\n"))
    if args.cli and signature != report["circuitSignature"]:
        raise ValueError("native circuit differs from the waveform fixture")
    if args.netlist and (
        report.get("status") != "passed"
        or source_sha != report.get("sourceNetlistSha256")
    ):
        raise ValueError("waveform and schematic are from different runs")
    if wave_sha != report.get("waveformSha256LF"):
        raise ValueError("waveform does not match its evidence")
    engines = []
    for key in ("ngspice", "libngspice"):
        value = getattr(args, key)
        if value:
            engines.extend(["--" + key, value])
    source_report = (
        FIXTURE / "baseline.json" if args.cli else args.waveform_report.resolve()
    )
    engines.extend(["--waveform-report", str(source_report)])
    checks = {}
    for name in ("charge", "switch"):
        command = [
            sys.executable,
            str(HERE / (name + ".py")),
            "--netlist",
            str(netlist),
            "--waveform",
            str(waveform),
            "--out",
            str(dest / name),
        ]
        checks[name] = subprocess.run(
            command + (engines if name == "switch" else []), check=False
        ).returncode
    with tempfile.TemporaryDirectory(prefix="jlc-charge-negative-") as injected:
        checks["rejectedInputs"] = subprocess.run(
            [
                sys.executable,
                str(HERE / "check-entry.py"),
                "--netlist",
                str(netlist),
                "--waveform",
                str(waveform),
                "--out",
                injected,
            ],
            check=False,
        ).returncode
        negative = Path(injected) / "negative-entry-results.json"
        if negative.is_file():
            shutil.copyfile(negative, dest / negative.name)
    switch_report = dest / "switch/results.json"
    switch_status = (
        json.loads(switch_report.read_text()) if switch_report.is_file() else {}
    )
    observed = {
        (case["variant"], case["event"], violation)
        for case in switch_status.get("sensitivityCases", [])
        for violation in case["violations"]
    }
    expected = {("hot-leakage-stress", "port-off", "steadyOffPortBackfeed")}
    switch_regression = (
        checks["switch"] == 1
        and switch_status.get("regressionStatus") == "passed"
        and switch_status.get("nominalDesignScreen") == "passed"
        and observed == expected
    )
    passed = checks["charge"] == checks["rejectedInputs"] == 0 and switch_regression
    summary = dict(
        regressionStatus="passed" if passed else "failed",
        nominalSwitchScreen=switch_status.get("nominalDesignScreen", "incomplete"),
        sensitivitySwitchScreen=switch_status.get(
            "sensitivityDesignScreen", "incomplete"
        ),
        expectedSensitivityFindings=sorted(expected),
        observedSensitivityFindings=sorted(observed),
        exitCodes=checks,
        sourceNetlistSha256=source_sha,
        circuitSignature=signature,
        waveformSha256LF=wave_sha,
    )
    (dest / "checks.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary))
    return int(not passed)


if __name__ == "__main__":
    raise SystemExit(main())
