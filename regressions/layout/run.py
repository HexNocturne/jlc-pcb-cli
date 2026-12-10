"""Offline LCEDA-Pro regression: an input netlist, locked placement, routing, BOM and CPL."""

import argparse
import json
from pathlib import Path
import runpy
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "scripts"
invoke = runpy.run_path(str(SCRIPTS / "repair-pcb.py"))["invoke"]
generate = runpy.run_path(str(HERE / "fixture.py"))["generate"]


def cmd(args):
    p = subprocess.run(args, check=False, text=True, capture_output=True)
    if p.returncode:
        raise RuntimeError(p.stderr or p.stdout)
    return p.stdout


def cli(binary, *args):
    result = json.loads(cmd([binary, *args]))
    if not result["ok"]:
        raise RuntimeError(str(result))
    return result["value"]


def main():
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("--cli", required=True)
    a.add_argument("--out", required=True, type=Path)
    o = a.parse_args()
    o.out = o.out.resolve()
    o.out.mkdir(parents=True, exist_ok=False)
    project = o.out / "Layout.eprj3"
    ids = {k: uuid.uuid4().hex[:16] for k in ("board", "sch", "page", "pcb")}
    manifest = {
        "name": "LayoutRegression",
        "uuid": uuid.uuid4().hex,
        "format": "folder",
        "boards": [],
        "config": {"defaultSheet": ids["page"], "settings": {}},
        "default_sheet": ids["page"],
        "profile": {
            "boards": {
                ids["board"]: {"uuid": ids["board"], "title": "Board1", "zIndex": 1}
            },
            "schematics": {
                ids["sch"]: {
                    "uuid": ids["sch"],
                    "name": "Schematic1",
                    "board": ids["board"],
                }
            },
            "sheets": {
                ids["page"]: {
                    "uuid": ids["page"],
                    "title": "P1",
                    "schematic_uuid": ids["sch"],
                    "zIndex": 1,
                }
            },
            "pcbs": {
                ids["pcb"]: {"uuid": ids["pcb"], "title": "PCB1", "board": ids["board"]}
            },
            "panels": {},
            "blockSymbols": {},
            "owner": {},
            "simSchematics": {},
            "simulations": {},
        },
    }
    project.write_text(json.dumps(manifest))

    def doc(path, kind, uid, metadata):
        path.parent.mkdir(parents=True, exist_ok=True)
        head = {
            "docType": kind,
            "uuid": uid,
            "editVersion": "4.1.126",
            "version": "1",
            "updateTime": 1,
            "user": {},
        }
        path.write_text(
            '{"type":"DOCHEAD","ticket":1}||'
            + json.dumps(head)
            + "|\n"
            + '{"type":"META","ticket":2,"id":"META"}||'
            + json.dumps(metadata)
            + "|\n"
        )

    doc(
        o.out / "pcb/PCB1.epcb2",
        "PCB",
        ids["pcb"],
        {"title": "PCB1", "source": "", "board": ids["board"]},
    )
    doc(
        o.out / "sch/Schematic1/Schematic1.ecfg",
        "SCH",
        ids["sch"],
        {"title": "Schematic1", "source": "", "board": ids["board"]},
    )
    doc(
        o.out / "sch/Schematic1/P1.esch2",
        "SCH_PAGE",
        ids["page"],
        {"title": "P1", "source": "", "schematic": ids["sch"], "zIndex": 1},
    )

    def open_project():
        return cli(o.cli, "open", "--path", str(project), "--headless")["sessionId"]

    specfile = HERE / "netlist.json"
    design = json.loads(specfile.read_text())
    generate(o.out / "pcb" / "PCB1.epcb2", design)
    sid = open_project()
    opts = SimpleNamespace(cli=o.cli, session=sid)
    try:
        for attempt in range(30):
            boards = invoke(
                opts, "return (await eda.dmt_Board.getAllBoardsInfo()) ?? [];"
            )
            if any(b.get("pcb", {}).get("uuid") == ids["pcb"] for b in boards):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("local fixture project did not become ready")
        prepare = invoke(
            opts,
            """
          const board=(await eda.dmt_Board.getAllBoardsInfo())[0];
          await eda.dmt_EditorControl.openDocument(board.pcb.uuid);
          const comps=await eda.pcb_PrimitiveComponent.getAll();
          if(comps.length!==2)throw Error("fixture library did not load");
          for (const c of comps) await eda.pcb_PrimitiveComponent.modify(c.primitiveId,{designator:c.primitiveLock?"J1":"J2"});
          const [x0,y0,x1,y1]=__CLI__.args.outline;
          const polygon=eda.pcb_MathPolygon.createPolygon([x0,y0,"L",x1,y0,x1,y1,x0,y1,x0,y0]);
          await eda.pcb_PrimitivePolyline.create("",11,polygon,4,false);
          return await eda.pcb_Document.save();
        """,
            {"outline": design["mechanical"]["outlineMil"]},
        )
        if not prepare:
            raise RuntimeError("cannot save fixture")
        common = ["--cli", o.cli, "--session", sid]
        protected = o.out / "controlled-net.json"
        protected.write_text(json.dumps({"SENSE": {"impedanceOhm": 50}}))
        refused = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "layout-route.py"),
                *common,
                "--spec",
                str(specfile),
                "--out",
                str(o.out / "blocked.json"),
                "--constraints",
                str(protected),
                "--apply",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if refused.returncode == 0 or "protected networks" not in refused.stderr:
            raise RuntimeError("impedance net not protected")
        for mode in ("preview", "apply"):
            opts_apply = ["--apply"] if mode == "apply" else []
            cmd(
                [
                    sys.executable,
                    str(SCRIPTS / "layout-route.py"),
                    *common,
                    "--spec",
                    str(specfile),
                    "--out",
                    str(o.out / (mode + ".json")),
                    *opts_apply,
                ]
            )
        routed = json.loads((o.out / "apply.json").read_text())
        assert (
            routed["passed"]
            and routed["moves"]
            and routed["before"]["unconnectedPadOrRouteMarkers"] == 4
        )
        assert (
            routed["after"]["unconnectedPadOrRouteMarkers"] == 0
            and routed["anchorsUnchanged"]
        )
        cmd(
            [
                sys.executable,
                str(SCRIPTS / "assembly-preflight.py"),
                *common,
                "--spec",
                str(HERE / "mechanical.json"),
                "--out",
                str(o.out / "assembly"),
            ]
        )
        positive = json.loads((o.out / "assembly/assembly.json").read_text())
        assert (
            positive["passed"]
            and positive["bomReferences"] == 2
            and positive["placementReferences"] == 2
        )
        # A real locked component put 1 mm away from its mechanical datum must fail inspection.
        invoke(
            opts,
            """
           const c=(await eda.pcb_PrimitiveComponent.getAll()).find(c=>c.designator==="J1");
           await eda.pcb_PrimitiveComponent.modify(c.primitiveId,{x:c.x+1/0.0254});
           return (await eda.pcb_PrimitiveComponent.get(c.primitiveId)).x;
        """,
        )
        bad = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "assembly-preflight.py"),
                *common,
                "--spec",
                str(HERE / "mechanical.json"),
                "--out",
                str(o.out / "bad-anchor"),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        neg = json.loads((o.out / "bad-anchor/assembly.json").read_text())
        assert bad.returncode == 1 and any(
            x["rule"] == "anchor-position" and x["reference"] == "J1"
            for x in neg["issues"]
        )
        # Revert the deliberately misplaced anchor so the inspectable project remains the passing design.
        invoke(
            opts,
            'const c=(await eda.pcb_PrimitiveComponent.getAll()).find(c=>c.designator==="J1"); await eda.pcb_PrimitiveComponent.modify(c.primitiveId,{x:250});return await eda.pcb_Document.save();',
        )
        print(
            json.dumps(
                {
                    "pass": True,
                    "controlledRouteRefused": True,
                    "before": routed["before"],
                    "after": routed["after"],
                    "fixed": routed["fixed"],
                    "moves": routed["moves"],
                    "widthsMil": routed["widthsMil"],
                    "assembly": positive,
                    "detectedOffset": neg["issues"],
                },
                ensure_ascii=False,
            )
        )
    finally:
        cli(o.cli, "session", "close", "--session", sid)


if __name__ == "__main__":
    main()
