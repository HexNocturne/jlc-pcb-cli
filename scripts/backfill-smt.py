"""Write verified vendor attributes through LCEDA Pro in a new project copy."""

import argparse
import json
import re
import runpy
import shutil
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from simulation_native import (
    INVENTORY,
    OPEN,
    cli,
    procurement_erc,
    select_target,
    targets_for,
    write_json,
)

HERE = Path(__file__).resolve().parent
VENDOR = {"Manufacturer", "Manufacturer Part", "Supplier", "Supplier Part"}
SCH_NETLIST = 'return JSON.parse(await eda.sch_Netlist.getNetlist("JLCEDA"))'
PCB_NETLIST = 'return JSON.parse(await eda.pcb_Net.getNetlist("JLCEDA"))'
READ_PAGE = """
return (await eda.sch_PrimitiveComponent.getAll()).map(c=>c.designator);
"""
EDIT_PAGE = """
const {page, updates} = __CLI__.args;
const active = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (active?.uuid !== page || active.documentType !== 1) throw Error("目标图页已切换");
const components = await eda.sch_PrimitiveComponent.getAll();
for (const {ref, fields} of updates) {
  const matches = components.filter(c=>c.designator===ref);
  if (matches.length !== 1) throw Error("位号无法唯一定位 " + ref);
  const id = matches[0].primitiveId;
  if (!await eda.sch_PrimitiveComponent.modify(id, fields)) throw Error("写入失败 " + ref);
  const updated = await eda.sch_PrimitiveComponent.get(id);
  const {otherProperty, ...direct} = fields;
  if (!updated || Object.entries(direct).some(([k,v])=>updated[k]!==v) ||
      (otherProperty && updated.getState_OtherProperty()?.Value !== otherProperty.Value))
    throw Error("料号属性写入失败 " + ref);
}
return await eda.sch_Document.save();
"""
PCB_SOURCE = "return await eda.sys_FileManager.getDocumentSource();"


def selection(path):
    items = json.loads(path.read_text())
    indexed = {}
    unique = set()
    for item in items:
        for ref in item["references"]:
            if (
                not isinstance(ref, str)
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", ref)
                or ref.upper() in unique
            ):
                raise ValueError(f"Invalid or duplicate selected reference {ref!r}")
            indexed[ref] = item
            unique.add(ref.upper())
    if not indexed:
        raise ValueError("Selection has no reference designators")
    return indexed


def changes(items):
    updated = {}
    for ref, item in items.items():
        mount, code = item["mount"], item.get("code")
        if mount not in {"smd", "mixedMount", "throughHole", "boardOnly", "dnp"}:
            raise ValueError(f"{ref}: invalid mount class")
        if mount == "boardOnly":
            if code or item.get("mpn"):
                raise ValueError(
                    f"{ref}: board-only feature must not have a supplier part"
                )
            continue
        if mount == "dnp":
            continue
        manufacturer, mpn = item["manufacturer"], item["mpn"]
        if not manufacturer.strip() or not mpn.strip():
            raise ValueError(f"{ref}: manufacturer and complete MPN are required")
        if code is not None and not re.fullmatch(r"C[0-9]+", code):
            raise ValueError(f"{ref}: invalid C number")
        if code is None and mount == "smd":
            raise ValueError(
                f"{ref}: machine assembly candidate requires a confirmed C number"
            )
        updated[ref] = {"Manufacturer Part": mpn, "Manufacturer": manufacturer}
        if code:
            updated[ref].update({"Supplier Part": code, "Supplier": "LCSC"})
    if not updated:
        raise ValueError("No verified material assignments")
    return updated


def components(netlist):
    index = {
        entry["props"]["Designator"]: entry for entry in netlist["components"].values()
    }
    if len(index) != len(netlist["components"]):
        raise ValueError("Native export contains repeated designators")
    return index


def require_parts(netlist, items):
    index = components(netlist)
    for ref, item in items.items():
        props = index[ref]["props"]
        for field, expected in (
            ("Value", item["boardValue"]),
            ("FootprintName", item["boardFootprint"]),
            *(
                (("Supplier Part", item["expectedSupplierPart"]),)
                if "expectedSupplierPart" in item
                else ()
            ),
        ):
            if props.get(field) != expected:
                raise ValueError(
                    f"{ref}: selected {field} drifted from native {props.get(field)!r}"
                )


def require_vendors(netlist, updated, stage):
    index = components(netlist)
    for ref, wanted in updated.items():
        props = index[ref]["props"]
        actual = {key: props.get(key) for key in wanted}
        if actual != wanted:
            raise ValueError(
                f"{stage}: {ref} supplier readback {actual!r} != {wanted!r}"
            )


def design_identity(netlist, display_refs):
    return {
        ref: {
            **entry,
            "props": {
                k: v
                for k, v in entry["props"].items()
                if k not in VENDOR
                and (ref not in display_refs or k not in {"Name", "Value"})
            },
        }
        for ref, entry in components(netlist).items()
    }


def pcb_identity(source, display_refs):
    """Preserve native board geometry and rules across approved attribute edits."""
    records, display_ids = [], set()
    doc = None
    for row in source.split("\n"):
        if not row.strip():
            continue
        head, body = row.split("||", 1)
        header = json.loads(head)
        kind = header["type"]
        raw = body.removesuffix("|")
        data = json.loads(raw) if raw else None
        if kind == "DOCHEAD":
            doc = (data["docType"], data["uuid"])
        elif kind != "FONT":
            if (
                display_refs
                and doc[0] == "PCB"
                and kind == "ATTR"
                and data
                and data.get("key") == "Designator"
                and data.get("value") in display_refs
            ):
                display_ids.add((doc, data["parentId"]))
            records.append((doc, kind, header.get("id"), data))
    docs = {}
    for doc, kind, primitive, data in records:
        if (
            doc[0] == "PCB"
            and kind == "COMPONENT"
            and isinstance(data.get("attrs"), dict)
        ):
            omit = VENDOR | (
                {"Name", "Value"} if (doc, primitive) in display_ids else set()
            )
            data["attrs"] = {k: v for k, v in data["attrs"].items() if k not in omit}
        if doc[0] == "PCB" and kind == "ATTR" and data:
            if data.get("key") in VENDOR:
                continue
            if (
                data.get("key") in {"Name", "Value"}
                and (doc, data.get("parentId")) in display_ids
            ):
                data.pop("value", None)
        docs.setdefault(doc, []).append(
            json.dumps([kind, primitive, data], sort_keys=True, ensure_ascii=False)
        )
    return {doc: sorted(rows) for doc, rows in docs.items()}


@contextmanager
def session(binary, project, selector):
    sid = cli(binary, "open", "--headless", "--path", str(project))["sessionId"]
    options = SimpleNamespace(cli=binary, session=sid)
    bridge = runpy.run_path(str(HERE / "repair-pcb.py"))["invoke"]

    def invoke(script, args=None):
        return bridge(options, script, args)

    try:
        for _ in range(90):
            inventory = invoke(INVENTORY) or {}
            if inventory.get("pcbs") and inventory.get("boards"):
                break
            time.sleep(0.4)
        else:
            raise RuntimeError("Native inventory did not become ready")
        target = select_target(targets_for(inventory), selector)
        if not target["pages"]:
            raise ValueError("Target PCB must have an associated schematic")

        def active(uuid, kind):
            args = dict(uuid=uuid, project=target["projectUuid"], documentType=kind)
            if not invoke(OPEN, args):
                raise RuntimeError(f"Native document {uuid} did not open")

        yield invoke, active, target
    finally:
        cli(binary, "session", "close", "--session", sid)


def snapshot(invoke, active, target, display_refs):
    active(target["pages"][0]["uuid"], 1)
    sch = invoke(SCH_NETLIST)
    erc = invoke("return await eda.sch_Drc.check(true,false,true)")
    active(target["pcbUuid"], 3)
    pcb = invoke(PCB_NETLIST)
    geometry = pcb_identity(invoke(PCB_SOURCE), display_refs)
    drc = invoke("return await eda.pcb_Drc.checkDetailed()")
    return sch, pcb, geometry, erc, drc


def run(binary, project, selector, updates, items, out):
    compare = runpy.run_path(str(HERE / "export-production.py"))["compare"]
    display = {
        ref: item["replacementValue"]
        for ref, item in items.items()
        if "replacementValue" in item
    }
    if any(
        ref not in updates or not isinstance(value, str) or not value.strip()
        for ref, value in display.items()
    ):
        raise ValueError(
            "Replacement display values require a material assignment and nonempty text"
        )
    expected = {
        ref: {
            **props,
            **({"Name": display[ref], "Value": display[ref]} if ref in display else {}),
        }
        for ref, props in updates.items()
    }
    with session(binary, project, selector) as (invoke, active, target):
        sch, pcb, geometry, prior_erc, _ = snapshot(invoke, active, target, display)
        require_parts(sch, items)
        require_parts(pcb, items)
        if compare(sch, pcb)["status"] != "passed":
            raise ValueError("Baseline schematic and PCB pins differ")
        page_refs = {}
        for page in target["pages"]:
            active(page["uuid"], 1)
            for ref in invoke(READ_PAGE):
                if ref in updates:
                    page_refs.setdefault(ref, []).append(page["uuid"])
        if any(len(page_refs.get(ref, [])) != 1 for ref in updates):
            invalid = [ref for ref in updates if len(page_refs.get(ref, [])) != 1]
            raise ValueError(
                f"Cannot assign material to a unique native page: {invalid}"
            )
        other_properties = {
            "Manufacturer": "manufacturer",
            "Manufacturer Part": "manufacturerId",
            "Supplier": "supplier",
            "Supplier Part": "supplierId",
        }
        for page in target["pages"]:
            uuid = page["uuid"]
            writes = [
                dict(
                    ref=ref,
                    fields={
                        **{other_properties[k]: v for k, v in props.items()},
                        **(
                            {
                                "name": display[ref],
                                "otherProperty": {"Value": display[ref]},
                            }
                            if ref in display
                            else {}
                        ),
                    },
                )
                for ref, props in updates.items()
                if page_refs[ref] == [uuid]
            ]
            if writes:
                active(uuid, 1)
                if invoke(EDIT_PAGE, dict(page=uuid, updates=writes)) is not True:
                    raise RuntimeError(f"Native schematic save failed for {uuid}")
    # The live schematic netlist can cache pre-save attributes. Reload the saved page
    # before syncing so both verification and import use the persisted source.
    with session(binary, project, {"pcbUuid": target["pcbUuid"]}) as (
        invoke,
        active,
        target,
    ):
        active(target["pages"][0]["uuid"], 1)
        require_vendors(invoke(SCH_NETLIST), expected, "cold schematic before sync")
        active(target["pcbUuid"], 3)
        if (
            invoke(
                "return await eda.pcb_Document.importChanges(__CLI__.args.sch,true)",
                dict(sch=target["schematicUuid"]),
            )
            is not True
        ):
            raise RuntimeError("Native PCB schematic import failed")
        require_vendors(invoke(PCB_NETLIST), expected, "PCB before save")
        if invoke("return await eda.pcb_Document.save()") is not True:
            raise RuntimeError("Native PCB save failed")
    with session(binary, project, {"pcbUuid": target["pcbUuid"]}) as (
        invoke,
        active,
        target,
    ):
        new_sch, new_pcb, new_geometry, erc, drc = snapshot(
            invoke, active, target, display
        )
    require_vendors(new_sch, expected, "cold schematic")
    require_vendors(new_pcb, expected, "cold PCB")
    if design_identity(sch, display) != design_identity(
        new_sch, display
    ) or design_identity(pcb, display) != design_identity(new_pcb, display):
        raise ValueError("An unapproved netlist field changed during synchronization")
    if geometry != new_geometry:
        different = sorted(
            {
                d[0]
                for d in geometry.keys() | new_geometry.keys()
                if geometry.get(d) != new_geometry.get(d)
            }
        )
        raise ValueError(
            f"PCB geometry or design data changed during synchronization: {different}"
        )
    pins = compare(new_sch, new_pcb)
    sourcing_erc, other_erc = procurement_erc(erc, new_sch)
    if (
        other_erc
        or drc["state"] != "passed"
        or drc["totalCount"]
        or pins["status"] != "passed"
    ):
        raise ValueError(
            f"Cold native ERC/DRC/pin validation failed: {len(other_erc)}/{drc['totalCount']}/{pins['status']}"
        )
    write_json(
        out / "backfill.json",
        dict(
            status="passed",
            targetPcb=target["pcbUuid"],
            project=str(project.relative_to(out)),
            references=len(updates),
            cCodeReferences=sum("Supplier Part" in data for data in updates.values()),
            nativePinComparison=pins,
            baselineErcCount=len(prior_erc),
            ercCount=len(erc),
            otherErcCount=len(other_erc),
            procurementErcWarnings=sourcing_erc,
            drcCount=drc["totalCount"],
            pcbDesignDataUnchanged=True,
            approvedDisplayChanges={
                ref: {"before": items[ref]["boardValue"], "after": value}
                for ref, value in display.items()
            },
            parts=updates,
        ),
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cli", default="lceda-pro")
    p.add_argument(
        "--project", type=Path, required=True, help="Folder-based native .eprj3 project"
    )
    p.add_argument("--selection", type=Path, required=True)
    group = p.add_mutually_exclusive_group()
    group.add_argument("--pcb-uuid")
    group.add_argument("--pcb-name")
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    try:
        source, out = args.project.resolve(), args.out.resolve()
        if source.suffix != ".eprj3" or not source.is_file():
            raise ValueError("A folder-based .eprj3 project is required")
        if out.is_relative_to(source.parent):
            raise ValueError("Output must be outside the source project directory")
        items = selection(args.selection)
        updates = changes(items)
        selector = (
            {"pcbUuid": args.pcb_uuid}
            if args.pcb_uuid
            else {"pcbName": args.pcb_name}
            if args.pcb_name
            else None
        )
        out.mkdir(parents=True, exist_ok=False)
        copy = out / "project"
        shutil.copytree(source.parent, copy)
        run(args.cli, copy / source.name, selector, updates, items, out)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError) as error:
        print(f"SMT backfill failed: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
