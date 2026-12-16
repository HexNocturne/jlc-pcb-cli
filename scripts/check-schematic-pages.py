"""Audit a functional sheet split in two isolated LCEDA folder projects."""

import argparse
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import simulation_native as native
from audit_tables import config, require
from schematic_pages import audit, check_plan, schematic_config, source_evidence

HERE = Path(__file__).resolve().parent
invoke = runpy.run_path(str(HERE / "repair-pcb.py"))["invoke"]
PCB = """
const {uuid, project} = __CLI__.args;
const netlist = await eda.pcb_Net.getNetlist("JLCEDA");
const drc = await eda.pcb_Drc.checkDetailed();
const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (doc?.uuid !== uuid || doc.parentProjectUuid !== project || doc.documentType !== 3 ||
    netlist !== await eda.pcb_Net.getNetlist("JLCEDA"))
    throw Error("Active PCB or netlist changed during check");
return {netlist: JSON.parse(netlist), drc};
"""


def hashes(project):
    return {
        str(path.relative_to(project.parent)): native.sha(path)
        for path in project.parent.rglob("*")
        if path.suffix.lower() in (".eprj3", ".esch2", ".ecfg", ".epcb2") and path.is_file()
    }


def read_session(options, selector):
    for _ in range(75):
        inventory = invoke(options, native.INVENTORY)
        if inventory.get("pcbs") and inventory.get("boards") and inventory.get("pages"):
            break
        time.sleep(0.4)
    else:
        raise RuntimeError("EDA inventory did not load")
    target = native.select_target(native.targets_for(inventory), selector)
    require(target["pages"], "No schematic pages for selected PCB")

    def active(uuid, doc_type):
        args = dict(uuid=uuid, project=target["projectUuid"], documentType=doc_type)
        require(invoke(options, native.OPEN, args), "Cannot open document " + uuid)
        return args

    pages = {}
    for index, page in enumerate(target["pages"]):
        args = active(page["uuid"], 1)
        data = invoke(options, native.SCH, dict(args, includeNetlist=index == 0))
        require(page["name"] not in pages, "Duplicate native page title " + page["name"])
        pages[page["name"]] = sorted(data["refs"])
        if index == 0:
            schematic, erc = data["netlist"], data["erc"]
    pcb = invoke(options, PCB, active(target["pcbUuid"], 3))
    return dict(target=target, pages=pages, schematic=schematic, erc=erc,
                pcb=pcb["netlist"], drc=pcb["drc"])


def capture(cli, project, selector, fingerprint):
    with tempfile.TemporaryDirectory(prefix="jlc-sheets-") as tmp:
        root = Path(tmp) / "copy"
        shutil.copytree(project.parent, root, ignore=shutil.ignore_patterns(".git"))
        copy = root / project.name
        require(hashes(copy) == fingerprint, "Project changed during copy")
        session = native.cli(cli, "open", "--headless", "--path", str(copy))["sessionId"]
        try:
            data = read_session(SimpleNamespace(cli=cli, session=session), selector)
        finally:
            native.cli(cli, "session", "close", "--session", session, "--destroy")
        changed = hashes(copy)
        for name in sorted(changed.keys() | fingerprint.keys()):
            if changed.get(name) == fingerprint.get(name):
                continue
            if name == project.name and config(copy) == config(project):
                data["projectFormattingNormalized"] = True
                continue
            if name.lower().endswith(".ecfg") and (
                schematic_config(project.parent / name) == schematic_config(root / name)
            ):
                data.setdefault("normalizedConfigs", []).append(name)
                continue
            raise ValueError(f"EDA rewrote source during inspection: {name}")
        data["source"] = source_evidence(copy, data["target"])
        data["hashes"] = fingerprint
        return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=os.environ.get("LCEDA_CLI", "lceda-pro"))
    for name in ("before", "after", "plan", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    try:
        plan_path = args.plan.resolve()
        plan_hash = native.sha(plan_path)
        plan = config(plan_path)
        check_plan(plan)
        out = args.out.resolve()
        projects = [args.before.resolve(), args.after.resolve()]
        for p in projects:
            require(p.is_file() and p.suffix == ".eprj3", f"Expected folder project: {p}")
            require(not out.is_relative_to(p.parent), "Output must be outside the project")
        require(projects[0].parent != projects[1].parent, "Use separate project directories")
        out.mkdir(parents=True, exist_ok=False)
        originals = list(map(hashes, projects))
        evidence = []
        for name, p, fingerprint in zip(("before", "after"), projects, originals):
            item = capture(args.cli, p, plan.get("targetBoard"), fingerprint)
            native.write_json(out / (name + ".json"), item)
            evidence.append(item)
        require(originals == list(map(hashes, projects)) and native.sha(plan_path) == plan_hash,
                "Inputs changed during verification")
        report = audit(plan, *evidence)
        report["planSha256"] = plan_hash
        native.write_json(out / "report.json", report)
        print(json.dumps(dict(status=report["status"], report=str(out / "report.json"),
                              issues=len(report["issues"])), ensure_ascii=False))
        return int(bool(report["issues"]))
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, KeyError, TypeError, AttributeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
