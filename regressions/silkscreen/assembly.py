"""Check Rev B production and exercise native top and bottom assembly-mark repairs."""

import argparse
import json
import runpy
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "scripts"
TEST = runpy.run_path(str(HERE / "run.py"))
MODULE = runpy.run_path(str(SCRIPTS / "assembly-silkscreen.py"))
SPEC = HERE / "rev-b-assembly.json"

TOP_FAULTS = """
const texts=eda.pcb_PrimitiveString, paths=eda.pcb_PrimitivePolyline, mm=.0254;
const parts = new Map((await eda.pcb_PrimitiveComponent.getAll()).map(c=>[c.designator,c]));
const byText=new Map((await texts.getAll()).map(t=>[t.text,t]));
const chip=parts.get('U1');
if (!await texts.modify(byText.get('U1').primitiveId,{x:chip.x,y:chip.y})) throw Error('occlusion');
if (!await texts.modify(byText.get('D2').primitiveId,{mirror:true})) throw Error('top mirror');
if (!await texts.modify(byText.get('GND').primitiveId,{mirror:true})) throw Error('interface mirror');
const byRef=new Map(__CLI__.args.markers.filter(m=>m.kind==='pin1' && m.pathMm).map(m=>[m.ref,m]));
const path=eda.pcb_MathPolygon.createPolygon([17/.0254,15.1/.0254,'L',17.09/.0254,15.1/.0254]);
if (!await paths.modify(byRef.get('U1').nativeId,{polygon:path})) throw Error('pin 1 position');
if (!await paths.delete(byRef.get('U4').nativeId)) throw Error('pin 1 omission');
return await eda.pcb_Document.save();
"""

BOTTOM_FIXTURE = """
const mm=.0254;
const p=(await eda.pcb_PrimitiveComponent.getAll()).find(c=>c.designator==='C11');
const text=eda.pcb_PrimitiveString;
const label=(await text.getAll()).find(t=>t.text==='C11');
if (!await eda.pcb_PrimitiveComponent.modify(p.primitiveId,{layer:2,x:35/mm,y:5/mm,rotation:35}))
  throw Error('flip component');
if (!await text.modify(label.primitiveId,{
  layer:4,x:35/mm,y:5/mm,rotation:0,mirror:false
})) throw Error('bottom mirror and occlusion');
const mark=await text.create(4,33.3617/mm,3.85285/mm,'B1','default',1.57/mm,.16/mm,5,35,
                               false,0,false,false);
if (!mark) throw Error('bottom marker create');
return {label:label.primitiveId, marker:mark.getState_PrimitiveId()};
"""

BOTTOM_CORRECT = """
const text=eda.pcb_PrimitiveString;
const {label,marker}=__CLI__.args;
if (!await text.modify(label,{x:35/.0254,y:7.5/.0254,mirror:true})) throw Error('bottom label fix');
if (!await text.modify(marker,{mirror:true})) throw Error('bottom marker fix');
return true;
"""


def execute(args, project, name, mode, expected, *extra):
    out = args.out / name
    done = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "assembly-silkscreen.py"),
            mode,
            "--project",
            str(project),
            "--out",
            str(out),
            "--cli",
            args.cli,
            *map(str, extra),
        ],
        check=False,
    )
    result = json.loads((out / "result.json").read_text())
    assert done.returncode == expected, result
    return out, result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cli", required=True)
    p.add_argument("--out", required=True, type=Path)
    args = p.parse_args()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    trial = args.out / "top-fixture"
    marker = trial / "eda/DebugProbe.eprj3"
    policy = json.loads(SPEC.read_text())
    with TEST["open_fixture"](args.cli, trial) as opts:
        initial = MODULE["capture"](opts)
        released = (trial / "fabrication/gerber.zip").read_bytes()
        report, _ = MODULE["inspect"](
            args.cli, initial, released, policy, supplied=True
        )
        assert report["coverage"]["top"] == {
            "modeledPlacements": 66,
            "checkedDesignators": 66,
            "checkedMarks": 18,
        }
        assert report["coverage"]["bottom"] == {
            "modeledPlacements": 0,
            "checkedDesignators": 0,
            "checkedMarks": 0,
        }
        assert not report["productionSilkscreen"]["issues"]
        assert any(
            i["checkId"] == "D5/cathode" and i["closerOpposingPins"] == ["2"]
            for i in report["issues"]
        )
        assert not {i["code"] for i in report["issues"]} & MODULE["MANUAL_CODES"]
        MODULE["write_json"](args.out / "published-rev-b.json", report)
        assert TEST["invoke"](opts, TOP_FAULTS, {"markers": policy["markers"]})
    original = MODULE["BASE"]["project_digest"](marker)
    preview, _result = execute(args, marker, "preview", "plan", 0, "--spec", SPEC)
    plan = json.loads((preview / "plan.json").read_text())
    required = {
        "U1/designator",
        "D2/designator",
        "U1/pin-1",
        "U4/pin-1",
        "J3/gnd",
        "D5/cathode",
    }
    assert required <= {c["key"] for c in plan["changes"]}, plan["manual"]
    assert all(
        (preview / f"{face}-before-after.svg").is_file() for face in ("top", "bottom")
    )
    execute(
        args,
        marker,
        "unconfirmed",
        "apply",
        2,
        "--plan",
        preview / "plan.json",
        "--confirm",
        "0" * 64,
    )
    approved, fixed = execute(
        args,
        marker,
        "approved",
        "apply",
        0,
        "--plan",
        preview / "plan.json",
        "--confirm",
        plan["planSha256"],
    )
    for category in ("drc", "dfm", "assembly", "silkscreen"):
        assert fixed["comparison"][category]["new"] == 0
    assert not fixed["remainingIssues"] and not fixed["unverifiedChanges"]
    assert required <= set(fixed["applied"])
    assert (
        fixed["unchangedManufacturingExceptSilk"] and fixed["unchangedOtherSilkscreen"]
    )
    assert (approved / fixed["project"]).is_file()
    assert original == MODULE["BASE"]["project_digest"](marker)
    with TEST["open_fixture"](args.cli, args.out / "bottom-fixture") as opts:
        ids = TEST["invoke"](opts, BOTTOM_FIXTURE)
        rule = {
            "ref": "C11",
            "name": "bottom-pad-1",
            "kind": "pin1",
            "text": "B1",
            "pin": "1",
            "net": "VBUS",
            "pinMm": policy["bodies"]["C11"]["padAnchorsMm"]["1"],
            "targetMm": [-2, 0],
            "angleDeg": 0,
            "source": "Bottom placement registration fixture",
            "nativeId": ids["marker"],
        }
        bottom = {**policy, "markers": [*policy["markers"], rule]}
        native = MODULE["capture"](opts)
        faults, _ = MODULE["inspect"](
            args.cli, native, MODULE["gerber"](native), bottom
        )
        assert faults["coverage"]["bottom"] == {
            "modeledPlacements": 1,
            "checkedDesignators": 1,
            "checkedMarks": 1,
        }, faults["issues"]
        found = {(i["checkId"], i["code"]) for i in faults["issues"]}
        assert {
            ("C11/designator", "DESIGNATOR_OCCLUDED"),
            ("C11/designator", "DESIGNATOR_DIRECTION"),
            ("C11/bottom-pad-1", "MARK_DIRECTION"),
        } <= found, faults["issues"]
        assert TEST["invoke"](opts, BOTTOM_CORRECT, ids)
        native = MODULE["capture"](opts)
        clean, _ = MODULE["inspect"](args.cli, native, MODULE["gerber"](native), bottom)
        assert not [i for i in clean["issues"] if i["reference"] == "C11"], clean[
            "issues"
        ]
        MODULE["write_json"](args.out / "bottom-injected.json", faults)
        MODULE["write_json"](args.out / "bottom-corrected.json", clean)
    print(
        "Rev B native CPL and production marks verified; confirmed repair and 35° bottom checks passed."
    )


if __name__ == "__main__":
    main()
