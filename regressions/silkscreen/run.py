"""Exercise the complete silkscreen audit in native copies of the released Rev B probe."""

import argparse
import hashlib
import json
import runpy
import subprocess
import sys
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from simulation_native import OPEN, cli

invoke = runpy.run_path(str(SCRIPTS / "repair-pcb.py"))["invoke"]
PROBE_COMMIT = "ec67d4cf383b2c70467bcad74427fcb17bd8d333"

INJECT = """
const api = eda.pcb_PrimitiveString;
const byText = new Map((await api.getAll()).map(t => [t.text,t]));
function get(ref) {
  const row = byText.get(ref);
  if (!row) throw Error("fixture text missing: " + ref);
  return row;
}
async function modify(ref, options) {
  if (!await api.modify(get(ref).primitiveId, options)) throw Error("fixture edit failed: " + ref);
}
if (!await api.delete(get("R9").primitiveId)) throw Error("missing-case delete failed");
const t = get("D3");
if (!await api.create(3, 43/.0254, 7/.0254, t.text, t.fontFamily, t.fontSize, t.lineWidth,
                     t.alignMode, t.rotation, false, 0, false, false)) throw Error("duplicate create failed");
await modify("R13", {fontSize:.76/.0254});
await modify("R14", {lineWidth:.10/.0254});
const connector = (await eda.pcb_PrimitiveComponent.getAll()).find(x => x.designator==="J3");
const pin = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(connector.primitiveId))
  .find(p => p.padNumber === "1");
await modify("D4", {x:pin.x,y:pin.y});
await modify("Y1", {fontFamily:"Arial"});
await modify("D2", {layer:4,mirror:true});
const c = (await eda.pcb_PrimitiveComponent.getAll()).find(x => x.designator==="U6");
const attrIds = await eda.pcb_PrimitiveAttribute.getAllPrimitiveId(c.primitiveId);
const designator = (await eda.pcb_PrimitiveAttribute.get(attrIds)).find(a => a.key==="Designator");
if (!await api.delete(get("U6").primitiveId) ||
    !await eda.pcb_PrimitiveAttribute.modify(designator.primitiveId,{valueVisible:true,keyVisible:false,
      fontFamily:"default",fontSize:1.57/.0254,lineWidth:.16/.0254}))
    throw Error("component attribute case failed");
return true;
"""


def check(args, session, name, expected, *extra):
    out = args.out / name
    run = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "check-silkscreen.py"),
            "--cli",
            args.cli,
            "--session",
            session,
            "--out",
            str(out),
            *map(str, extra),
        ],
        check=False,
    )
    report = json.loads((out / "silkscreen.json").read_text())
    assert run.returncode == expected, report.get("error") or report["issues"][:8]
    return report


@contextmanager
def open_fixture(binary, fixture):
    with zipfile.ZipFile(HERE / "rev-b.zip") as archive:
        archive.extractall(fixture)
    marker = fixture / "eda/DebugProbe.eprj3"
    manifest = json.loads(marker.read_text())
    pcb = next(iter(manifest["profile"]["pcbs"]))
    session = cli(binary, "open", "--headless", "--path", str(marker))["sessionId"]
    opts = SimpleNamespace(cli=binary, session=session)
    try:
        for _ in range(75):
            boards = invoke(opts, "return (await eda.dmt_Pcb.getAllPcbsInfo()) || []")
            found = next((p for p in boards if p["uuid"] == pcb), None)
            if found:
                break
            time.sleep(0.4)
        else:
            raise RuntimeError("Rev B fixture did not become ready")
        assert invoke(
            opts,
            OPEN,
            {"uuid": pcb, "project": found["parentProjectUuid"], "documentType": 3},
        )
        yield opts
    finally:
        cli(binary, "session", "close", "--session", session)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    fixture = args.out / "fixture"
    with open_fixture(args.cli, fixture) as opts:
        published = fixture / "fabrication/gerber.zip"
        baseline = check(args, opts.session, "baseline", 0, "--gerber", published)
        assert baseline["requiredReferences"] == baseline["measuredReferences"] == 66
        assert (
            baseline["gerberSha256"]
            == hashlib.sha256(published.read_bytes()).hexdigest()
        )
        assert all(
            label["strokeWidthMm"] == 0.16
            for ref in baseline["references"].values()
            for label in ref["labels"]
        )
        assert invoke(opts, INJECT)
        rejected = check(args, opts.session, "native-defects", 1)
        expected = {
            ("R9", "MISSING_DESIGNATOR"),
            ("D3", "DUPLICATE_DESIGNATOR"),
            ("R13", "HEIGHT_BELOW_LIMIT"),
            ("R14", "STROKE_BELOW_LIMIT"),
            ("D4", "EXPOSED_COPPER_CLEARANCE"),
            ("Y1", "STROKE_BELOW_LIMIT"),
            ("D2", "LABEL_ON_WRONG_SIDE"),
        }
        actual = {(v["reference"], v["code"]) for v in rejected["issues"]}
        assert expected <= actual, (expected - actual, rejected["issues"])
        assert all(len(i["positionMm"]) == 2 for i in rejected["issues"])
        assert rejected["references"]["U6"]["labels"][0]["source"] == "attribute"
        assert rejected["references"]["D2"]["labels"][0]["side"] == "bottom"
    with open_fixture(args.cli, args.out / "unchanged-fixture") as opts:
        gerber = args.out / "native-defects" / "gerber.zip"
        altered = check(args, opts.session, "archive-defects", 1, "--gerber", gerber)
        actual = {(v["reference"], v["code"]) for v in altered["issues"]}
        assert ("R9", "LABEL_ABSENT_FROM_GERBER") in actual, altered["issues"]
        assert ("D3", "DUPLICATE_DESIGNATOR_IN_GERBER") in actual, altered["issues"]
    print(
        f"Rev B {PROBE_COMMIT[:7]} passed 66/66 labels; rejected {len(expected)} native cases and two CAM-only cases."
    )


if __name__ == "__main__":
    main()
