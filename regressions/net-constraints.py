"""Live ordinary-track repair and controlled-impedance preservation in a fresh local project."""

import argparse
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import uuid

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "repair-pcb.py"
invoke = runpy.run_path(str(SCRIPT))["invoke"]


def cli(*args):
    return json.loads(subprocess.check_output([opt.cli, *args], text=True))["value"]


def widths():
    return invoke(
        opt,
        "return Object.fromEntries((await eda.pcb_PrimitiveLine.getAll()).map(x=>[x.net,x.lineWidth*0.0254]))",
    )


ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument("--cli", required=True)
opt = ap.parse_args()
with tempfile.TemporaryDirectory(prefix="jlc-net-regression-", dir=Path.cwd()) as tmp:
    root = Path(tmp)
    marker = root / "Test.eprj3"
    marker.write_text(
        json.dumps(
            {
                "name": "NetworkRegression",
                "uuid": uuid.uuid4().hex,
                "format": "folder",
                "boards": [],
                "config": {},
            }
        )
    )
    (root / "pcb").mkdir()
    (root / "pcb" / "ManufacturingCoupon.epcb2").write_bytes(
        (Path(__file__).parent / "production" / "coupon.epcb2").read_bytes()
    )
    opt.session = cli("open", "--headless", "--path", str(marker))["sessionId"]
    try:
        deadline = time.monotonic() + 30
        while not any(
            p["uuid"] == "420dfdb84ade2c20"
            for p in invoke(opt, "return (await eda.dmt_Pcb.getAllPcbsInfo()) || []")
        ):
            if time.monotonic() > deadline:
                raise RuntimeError("isolated PCB did not load")
            time.sleep(0.3)
        invoke(
            opt,
            """let step="project ready";try { await eda.dmt_Project.waitForReady();step="open PCB";const tab=await eda.dmt_EditorControl.openDocument("420dfdb84ade2c20");
        if(!await eda.dmt_EditorControl.waitForDocumentReady(tab,20000)) throw Error("timeout");step="make primitives";
        for(const [net,y] of [["NORMAL",100],["DP",300],["DN",320],["POWER",500]])
          await eda.pcb_PrimitiveLine.create(net,1,200,y,700,y,4);
        const d=eda.pcb_Drc;
        step="assign groups";await d.createNetClass("USB90",["DP","DN"]);await d.createDifferentialPair("USB","DP","DN");
        step="clone track rule";const c=(await d.getCurrentRuleConfiguration()).config;
        const rule=JSON.parse(JSON.stringify(c.Physics.Track.copperThickness1oz));
        rule.editName="Z90";rule.isSetDefault=false;
        Object.assign(rule.form.data["1"],{minValue:0.10,defaultValue:0.1016,maxValue:0.11});
        c.Physics.Track.Z90=rule;
        step="save board rules";if(!await d.overwriteCurrentRuleConfiguration(c)) throw Error("write track rule");
        const rows=await d.getNetRules();
        const group=rows.find(r=>r.name==="USB90");
        group.Track="Z90";for(const row of group.sub) row.Track="Z90";
        step="bind track rules";await d.overwriteNetRules(rows);
        return true;}catch(err){throw Error(step+": "+err)}""",
        )
        before = widths()
        target = root / "constraints.json"
        target.write_text(
            json.dumps(
                {
                    "DP": {"impedanceOhm": 90},
                    "DN": {"impedanceOhm": 90},
                    "POWER": {"minWidthMm": 0.35},
                }
            )
        )
        cmd = [sys.executable, str(SCRIPT), "--cli", opt.cli, "--session", opt.session]
        planfile = root / "plan.json"
        subprocess.run(
            cmd + ["plan", "--constraints", str(target), "--out", str(planfile)],
            check=True,
        )
        env = json.loads(planfile.read_text())
        plan = env["plan"]
        changed = {e["net"] for g in plan["proposals"] for e in g["edits"]}
        assert changed == {"NORMAL", "POWER"}, (changed, plan["configurationBlockers"])
        protected = plan["resolvedConstraints"]["DP"]
        assert (
            protected["trackRules"] == ["Z90"]
            and any("USB" in s for s in protected["reasons"])
            and "impedanceOhm=90" in protected["reasons"]
        )
        subprocess.run(
            cmd
            + [
                "apply",
                "--plan",
                str(planfile),
                "--confirm",
                env["sha256"],
                "--report",
                str(root / "comparison.json"),
            ],
            check=True,
        )
        after = widths()
        assert after["NORMAL"] >= 0.15 and after["POWER"] >= 0.35
        assert before["DP"] == after["DP"] and before["DN"] == after["DN"]
        print(
            json.dumps(
                {
                    "beforeMm": before,
                    "afterMm": after,
                    "impedanceConstraint": protected,
                },
                ensure_ascii=False,
            )
        )
    finally:
        cli("session", "close", "--session", opt.session)
