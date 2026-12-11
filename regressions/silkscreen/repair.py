"""Check confirmed repairs to a copy of the pinned Rev B silkscreen fixture."""

import argparse
import json
import runpy
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TEST = runpy.run_path(str(HERE / "run.py"))
SCRIPTS = HERE.parents[1] / "scripts"
ENGINE = runpy.run_path(str(SCRIPTS / "repair-silkscreen.py"))
# Reuse the same native faults as the inspection regression.
FAULTS = (
    TEST["INJECT"].split('await modify("Y1"', 1)[0]
    + """
if (!await eda.pcb_Document.save()) throw Error("fixture save failed");
return true;
"""
)


def run(args, project, mode, title, expected, *extra):
    dest = args.out / title
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "repair-silkscreen.py"),
            mode,
            "--cli",
            args.cli,
            "--project",
            str(project),
            "--out",
            str(dest),
            *map(str, extra),
        ],
        check=False,
    )
    result = json.loads((dest / "result.json").read_text())
    assert res.returncode == expected, result
    return dest, result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    fixture = args.out / "fixture"
    project = fixture / "eda" / "DebugProbe.eprj3"
    with TEST["open_fixture"](args.cli, fixture) as opts:
        assert TEST["invoke"](opts, FAULTS)
    original = ENGINE["project_digest"](project)
    preview, result = run(args, project, "plan", "preview", 0)
    assert result["changes"] == 5 and not result["manual"], result
    assert result["previews"] == ["top-before-after.svg"]
    assert (preview / "top-before-after.svg").is_file()
    summary = (preview / "plan.md").read_text()
    plan = json.loads((preview / "plan.json").read_text())
    targets = {row["ref"]: row for row in plan["changes"]}
    assert set(targets) == {"R9", "D3", "R13", "R14", "D4"}
    assert all(f"| {ref} |" in summary for ref in targets)
    assert targets["D3"]["keepId"] and len(targets["D3"]["remove"]) == 1
    assert targets["R9"]["write"]["original"] is None
    assert targets["D4"]["write"]["predictedClearanceMm"] >= 0.15
    for ref in ("R13", "R14"):
        title = targets[ref]["write"]
        assert title["predictedPrintedHeightMm"] >= 1
        assert title["lineWidth"] * ENGINE["MIL"] >= 0.15
    assert ENGINE["project_digest"](project) == original
    confirm = ["--plan", preview / "plan.json", "--confirm"]
    blocked, denied = run(args, project, "apply", "unconfirmed", 1, *confirm, "0" * 64)
    assert not (blocked / "project").exists() and "SHA-256" in denied["error"]
    pcb = project.parent / "pcb/DebugProbe.epcb2"
    source = pcb.read_bytes()
    try:
        pcb.write_bytes(source + b"\n")
        blocked, denied = run(
            args, project, "apply", "stale", 1, *confirm, plan["planSha256"]
        )
        assert not (blocked / "project").exists() and "已变更" in denied["error"]
    finally:
        pcb.write_bytes(source)
    fixed, report = run(
        args, project, "apply", "approved", 0, *confirm, plan["planSha256"]
    )
    assert report["status"] == "verified"
    assert not report["planPositionOrStyleMismatches"]
    assert report["unchangedManufacturingExceptSilk"] and report["unchangedOtherLabels"]
    for check in ("silkscreen", "drc", "dfm"):
        assert (
            report["comparison"][check]["after"]
            == report["comparison"][check]["new"]
            == 0
        ), report
    assert report["comparison"]["silkscreen"]["before"] == 5
    assert report["comparison"]["dfm"]["before"] >= 1
    assert (fixed / report["project"]).is_file()
    final = json.loads((fixed / "after" / "silkscreen.json").read_text())
    assert final["measuredReferences"] == 66 and final["status"] == "passed"
    assert ENGINE["project_digest"](project) == original
    print(
        "Rev B repaired five injected defects after confirmation; cold native DRC and production DFM passed."
    )


if __name__ == "__main__":
    main()
