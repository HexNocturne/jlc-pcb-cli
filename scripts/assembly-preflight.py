"""Check the editor's exported BOM and placement table against the active PCB."""

import argparse
import collections
import csv
import io
import json
import math
import runpy
from pathlib import Path

HERE = Path(__file__).resolve().parent
invoke = runpy.run_path(str(HERE / "repair-pcb.py"))["invoke"]

EXPORT = """
const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (doc.documentType !== 3) throw Error("请先激活目标 PCB");
const files = eda.pcb_ManufactureData;
async function hex(file) {
  if (!file) throw Error("制造文件导出失败");
  return Array.from(new Uint8Array(await file.arrayBuffer()), b => b.toString(16).padStart(2, "0")).join("");
}
const components = (await eda.pcb_PrimitiveComponent.getAll()).map(c=>({
  ref:c.designator, xMm:c.x*0.0254, yMm:c.y*0.0254, rotation:c.rotation, layer:c.layer,
  inBom:c.addIntoBom, footprint:c.footprint?.name, locked:c.primitiveLock
}));
const bom = await hex(await files.getBomFile("Bom", "csv"));
const cpl = await hex(await files.getPickAndPlaceFile("Placement", "csv", "mm"));
if ((await eda.dmt_SelectControl.getCurrentDocumentInfo()).uuid !== doc.uuid) throw Error("目标 PCB 已切换");
return {pcb:doc.uuid,components,bom,cpl};
"""


def rows(data, required):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        content = data.decode("utf-16")
    else:
        content = data.decode("utf-8-sig")
    reader = csv.DictReader(
        io.StringIO(content), delimiter="\t" if "\t" in content.splitlines()[0] else ","
    )
    missing = set(required) - set(reader.fieldnames or [])
    if missing:
        raise ValueError(f"unsupported table header, missing {sorted(missing)}")
    return list(reader)


def angle_error(a, b):
    return abs((a - b + 180) % 360 - 180)


def check(parts, bom_bytes, cpl_bytes, spec):
    issues = []

    def flag(rule, ref, **data):
        issues.append({"rule": rule, "reference": ref, **data})

    components = {}
    for part in parts:
        ref = part["ref"]
        if not ref or ref in components:
            flag("absent-or-duplicate-board-reference", ref)
        components[ref] = part
    bom = {}
    for line in rows(bom_bytes, ["Designator", "Quantity", "Footprint"]):
        refs = [r.strip() for r in line["Designator"].split(",") if r.strip()]
        if int(line["Quantity"]) != len(refs):
            flag(
                "bom-quantity",
                line["Designator"],
                quantity=line["Quantity"],
                references=len(refs),
            )
        for ref in refs:
            if ref in bom:
                flag("duplicate-bom-reference", ref)
            bom[ref] = line
    cpl = {}
    for line in rows(
        cpl_bytes, ["Designator", "Ref X", "Ref Y", "Footprint", "Layer", "Rotation"]
    ):
        ref = line["Designator"].strip()
        if ref in cpl:
            flag("duplicate-placement-reference", ref)
        cpl[ref] = line

    omitted = set(spec.get("dnp", []))
    hand = set(spec.get("handPlaced", []))
    for ref in sorted(omitted | hand):
        if ref not in components:
            flag("unknown-variant-reference", ref)
    compare = lambda key, v: abs(float(v.strip().removesuffix("mm")) - key) > 0.002
    for ref in sorted(set(components) | set(bom) | set(cpl)):
        part = components.get(ref)
        if not part:
            flag("not-on-board", ref)
            continue
        in_bom = bool(part["inBom"]) and ref not in omitted
        if (ref in bom) != in_bom:
            flag("bom-membership", ref, expected=in_bom)
        in_cpl = in_bom and ref not in hand
        if (ref in cpl) != in_cpl:
            flag("placement-membership", ref, expected=in_cpl)
        for table, entry in [("bom", bom.get(ref)), ("placement", cpl.get(ref))]:
            if entry and part["footprint"] != entry["Footprint"]:
                flag(
                    "footprint-mismatch",
                    ref,
                    table=table,
                    expected=part["footprint"],
                    actual=entry["Footprint"],
                )
        if ref in cpl:
            entry = cpl[ref]
            expected_side = {1: "T", 2: "B"}.get(part["layer"])
            if expected_side != entry["Layer"]:
                flag(
                    "placement-side", ref, expected=expected_side, actual=entry["Layer"]
                )
            if angle_error(float(entry["Rotation"]), part["rotation"]) > 0.01:
                flag(
                    "placement-angle",
                    ref,
                    expected=part["rotation"],
                    actual=entry["Rotation"],
                )
            if compare(part["xMm"], entry["Ref X"]) or compare(
                part["yMm"], entry["Ref Y"]
            ):
                flag(
                    "placement-origin",
                    ref,
                    expected=[part["xMm"], part["yMm"]],
                    actual=[entry["Ref X"], entry["Ref Y"]],
                )
    checks = 0
    for ref, anchor in spec.get("anchors", {}).items():
        part = components.get(ref)
        if not part:
            flag("missing-mechanical-anchor", ref)
            continue
        checks += 1
        if math.dist([part["xMm"], part["yMm"]], anchor["xyMm"]) > anchor.get(
            "toleranceMm", 0.01
        ):
            flag(
                "anchor-position",
                ref,
                expected=anchor["xyMm"],
                actual=[part["xMm"], part["yMm"]],
            )
        if (
            "rotationDeg" in anchor
            and angle_error(part["rotation"], anchor["rotationDeg"]) > 0.01
        ):
            flag(
                "anchor-rotation",
                ref,
                expected=anchor["rotationDeg"],
                actual=part["rotation"],
            )
        if "layerId" in anchor and part["layer"] != anchor["layerId"]:
            flag("anchor-layer", ref, expected=anchor["layerId"], actual=part["layer"])
        if anchor.get("locked") and not part["locked"]:
            flag("anchor-unlocked", ref)
    return {
        "boardComponents": len(parts),
        "bomReferences": len(bom),
        "placementReferences": len(cpl),
        "mechanicalAnchorsChecked": checks,
        "issues": issues,
        "passed": not issues,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default="lceda-pro")
    parser.add_argument("--session", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument(
        "--spec", type=Path, help="Optional assembly variant and mechanical anchor JSON"
    )
    opts = parser.parse_args()
    spec = json.loads(opts.spec.read_text(encoding="utf-8")) if opts.spec else {}
    export = invoke(opts, EXPORT)
    bom = bytes.fromhex(export["bom"])
    cpl = bytes.fromhex(export["cpl"])
    result = {
        "documentUuid": export["pcb"],
        **check(export["components"], bom, cpl, spec),
    }
    opts.out.mkdir(parents=True, exist_ok=False)
    (opts.out / "BOM.tsv").write_bytes(bom)
    (opts.out / "CPL.tsv").write_bytes(cpl)
    (opts.out / "assembly.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
