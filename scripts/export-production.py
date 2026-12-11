"""Export production data and compare the associated schematic and PCB pin by pin."""

import argparse
import base64
import hashlib
import json
import runpy
from pathlib import Path

invoke = runpy.run_path(str(Path(__file__).with_name("repair-pcb.py")))["invoke"]

EXPORT = """
const doc=await eda.dmt_SelectControl.getCurrentDocumentInfo();
if(doc?.documentType!==3) throw Error("请激活 PCB");
const board=((await eda.dmt_Board.getAllBoardsInfo())??[]).find(b=>b.pcb?.uuid===doc.uuid);
const sch=board?.schematic?.page?.[0]?.uuid;
let schematic=null,schematicError;
try {
  if(sch) {
    const tab=await eda.dmt_EditorControl.openDocument(sch);
    if (!await eda.dmt_EditorControl.waitForDocumentReady(tab,20000)) throw Error("document not ready");
    schematic=JSON.parse(await eda.sch_Netlist.getNetlist("JLCEDA"));
  } else schematicError="未关联原理图";
} catch(err) { schematicError=String(err); }
finally {
  const tab=await eda.dmt_EditorControl.openDocument(doc.uuid);
  if (!await eda.dmt_EditorControl.waitForDocumentReady(tab,20000)) throw Error("document not ready");
}
const m=eda.pcb_ManufactureData;
const pcb=JSON.parse(await eda.pcb_Net.getNetlist("JLCEDA"));
const before=await eda.pcb_Layer.getStackup();
let nativeDfm;
try {
  const available=await eda.pcb_Dfm.getDfmAvailability();
  nativeDfm={availability:available};
  if (available?.available===true) nativeDfm.result=await eda.pcb_Dfm.checkDfm();
} catch(error) { nativeDfm={unavailable:String(error)}; }
const zip=await m.getGerberFile("production"), ipc=await m.getIpcD356AFile("production");
if(!zip||!ipc)throw Error("缺少 Gerber 或 IPC 文件");
let raw="";const bytes=new Uint8Array(await zip.arrayBuffer());
for(let i=0;i<bytes.length;i+=8192)raw+=String.fromCharCode(...bytes.subarray(i,i+8192));
const last=await eda.dmt_SelectControl.getCurrentDocumentInfo();
if(last?.uuid!==doc.uuid || JSON.stringify(pcb)!==JSON.stringify(JSON.parse(await eda.pcb_Net.getNetlist("JLCEDA"))))throw Error("导出过程中 PCB 改变");
return {uuid:doc.uuid,schematicError,schematic,pcb,stack:before,nativeDfm,zip:btoa(raw),ipc:await ipc.text()};
"""


def pins(data, unnumbered=None):
    mapping = {}
    errors = []
    for comp in data["components"].values():
        ref = comp.get("props", {}).get("Designator")
        if not ref:
            errors.append("缺少位号")
            continue
        if ref in mapping:
            errors.append("位号重复 " + ref)
            continue
        if not isinstance(comp.get("pinInfoMap"), dict):
            errors.append("缺少引脚表 " + ref)
            continue
        mapping[ref] = {}
        for key, p in comp["pinInfoMap"].items():
            if not isinstance(p, dict) or "net" not in p:
                errors.append(f"缺少引脚网络字段 {ref}.{key}")
                continue
            pin = str(p.get("number", key))
            net = p["net"] or ""
            if not pin:
                if net:
                    errors.append(f"未编号焊盘带网络 {ref}: {net}")
                elif unnumbered is not None:
                    unnumbered.append(ref)
                continue
            if pin in mapping[ref] and mapping[ref][pin] != net:
                errors.append(f"同编号引脚网络冲突 {ref}.{pin}")
            mapping[ref][pin] = net
    return mapping, errors


def compare(source, board):
    if source is None:
        return {"status": "incomplete", "reason": "缺少原理图网表"}
    source_unnumbered, board_unnumbered = [], []
    a, ae = pins(source, source_unnumbered)
    b, be = pins(board, board_unnumbered)
    findings = []
    for ref in sorted(a.keys() | b.keys()):
        if ref not in a or ref not in b:
            findings.append(
                {"ref": ref, "missingFrom": "schematic" if ref not in a else "pcb"}
            )
            continue
        for pin in sorted(a[ref].keys() | b[ref].keys()):
            if a[ref].get(pin) != b[ref].get(pin):
                findings.append(
                    {
                        "ref": ref,
                        "pin": pin,
                        "schematicNet": a[ref].get(pin),
                        "pcbNet": b[ref].get(pin),
                    }
                )
    return {
        "status": "incomplete"
        if ae or be or not a or not b
        else "issues"
        if findings
        else "passed",
        "schematicRefs": len(a),
        "pcbRefs": len(b),
        "schematicPins": sum(map(len, a.values())),
        "pcbPins": sum(map(len, b.values())),
        "unnumberedNetlessEntries": {
            "schematic": sorted(source_unnumbered),
            "pcb": sorted(board_unnumbered),
        },
        "errors": ae + be,
        "differences": findings,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    for key in ["cli", "session"]:
        ap.add_argument("--" + key, required=True)
    ap.add_argument("--out", type=Path, required=True)
    opt = ap.parse_args()
    if opt.out.exists():
        raise FileExistsError(opt.out)
    r = invoke(opt, EXPORT)
    folder = opt.out
    folder.mkdir(parents=True)
    (folder / "gerber.zip").write_bytes(base64.b64decode(r.pop("zip"), validate=True))
    (folder / "board.356").write_text(r.pop("ipc"), encoding="utf-8")
    for name in ("pcb", "schematic"):
        if r.get(name) is not None:
            (folder / (name + "-netlist.json")).write_text(
                json.dumps(r[name], ensure_ascii=False, indent=2), encoding="utf-8"
            )
    r["pinCheck"] = compare(r.pop("schematic", None), r.pop("pcb"))
    r["sha256"] = {
        f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in folder.iterdir()
    }
    (folder / "export.json").write_text(
        json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "document": r["uuid"],
                "pinCheck": r["pinCheck"]["status"],
                "output": str(folder),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
