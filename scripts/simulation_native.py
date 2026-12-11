"""Acquire native circuit and manufacturing evidence from the same LCEDA project copy."""

import base64
import hashlib
import json
import re
import runpy
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
INVENTORY = """
return {
    boards: (await eda.dmt_Board.getAllBoardsInfo()) || [],
    pcbs: (await eda.dmt_Pcb.getAllPcbsInfo()) || [],
    pages: (await eda.dmt_Schematic.getAllSchematicPagesInfo()) || []
};
"""
OPEN = """
const {uuid, project, documentType} = __CLI__.args;
const tab = await eda.dmt_EditorControl.openDocument(uuid);
if (!tab || !await eda.dmt_EditorControl.waitForDocumentReady(tab, 30000))
    return false;
const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
return doc?.uuid === uuid && doc.parentProjectUuid === project &&
    doc.documentType === documentType;
"""
SCH = """
const {uuid, project, includeNetlist} = __CLI__.args;
const refs = (await eda.sch_PrimitiveComponent.getAll())
    .map(part => part.designator).filter(ref => typeof ref === "string" && ref);
const netlist = includeNetlist
    ? JSON.parse(await eda.sch_Netlist.getNetlist("JLCEDA"))
    : null;
const erc = includeNetlist ? await eda.sch_Drc.check(true, false, true) : null;
const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (doc?.uuid !== uuid || doc.parentProjectUuid !== project || doc.documentType !== 1)
    throw Error("Active schematic changed during native acquisition");
return {refs, netlist, erc};
"""


def cli(binary, *args):
    result = subprocess.run([binary, *args], capture_output=True, text=True, timeout=45)
    if result.returncode:
        detail = (result.stderr.strip() or result.stdout.strip())[:1000]
        raise RuntimeError(
            f"EDA CLI {args[0]} exited {result.returncode}: {detail}".rstrip(": ")
        )
    reply = json.loads(result.stdout)
    if not reply.get("ok"):
        raise RuntimeError(str(reply.get("error")))
    return reply["value"]


def write_json(path, value):
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    )


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def targets_for(inventory):
    """Join native document listings by UUID, without relying on document ordering."""
    boards = inventory["boards"]
    pages = inventory["pages"]
    targets = []
    for pcb in inventory["pcbs"]:
        project = pcb["parentProjectUuid"]
        matches = [
            board
            for board in boards
            if (board.get("pcb") or {}).get("uuid") == pcb["uuid"]
            and board.get("parentProjectUuid") == project
        ]
        if len(matches) > 1:
            raise ValueError(f"PCB {pcb['uuid']} has ambiguous board ownership")
        board = matches[0] if matches else {}
        schematic = board.get("schematic") or {}
        expected = {page["uuid"] for page in (schematic.get("page") or [])}
        found = [
            {"uuid": page["uuid"], "name": page["name"]}
            for page in pages
            if schematic and page.get("parentSchematicUuid") == schematic["uuid"]
        ]
        if expected != {p["uuid"] for p in found} or len(expected) != len(found):
            raise ValueError(
                f"Native page inventory is inconsistent for PCB {pcb['uuid']}"
            )
        targets.append(
            dict(
                pcbUuid=pcb["uuid"],
                pcbName=pcb["name"],
                projectUuid=project,
                boardUuid=board.get("uuid"),
                boardName=board.get("name"),
                schematicUuid=schematic.get("uuid"),
                schematicName=schematic.get("name"),
                pages=found,
            )
        )
    if len({target["pcbUuid"] for target in targets}) != len(targets):
        raise ValueError("Native PCB UUIDs are not unique")
    return targets


def select_target(targets, selector):
    if selector is None:
        if len(targets) == 1:
            return targets[0]
        reason = "Set targetBoard explicitly for a project with multiple PCBs"
    else:
        if (
            not isinstance(selector, dict)
            or not selector
            or set(selector) - {"pcbUuid", "pcbName"}
            or any(not isinstance(s, str) or not s.strip() for s in selector.values())
        ):
            raise ValueError("targetBoard requires pcbUuid and/or exact pcbName")
        matches = [
            item
            for item in targets
            if all(item[key] == value for key, value in selector.items())
        ]
        if len(matches) == 1:
            return matches[0]
        reason = (
            "Ambiguous targetBoard; use pcbUuid"
            if matches
            else "No PCB matches targetBoard"
        )
    available = ", ".join(f"{t['pcbName']} ({t['pcbUuid']})" for t in targets)
    raise ValueError(f"{reason}. Available PCBs: {available or 'none'}")


def captured_target(evidence, selector):
    """Bind a replay to the same native PCB as fresh acquisition."""
    targets = evidence.get("availablePcbs")
    if targets is None:
        if selector is not None:
            raise ValueError("Capture has no targetBoard inventory; acquire it again")
        return None
    selected = select_target(targets, selector)
    if selected["pcbUuid"] != evidence["documentUuid"]:
        raise ValueError(
            f"Capture PCB {evidence['documentUuid']} does not match targetBoard "
            f"{selected['pcbName']} ({selected['pcbUuid']})"
        )
    return selected


def procurement_erc(findings, schematic):
    """Separate supplier-attribute warnings from other native schematic findings."""
    coded = {
        part["props"].get("Designator")
        for part in schematic["components"].values()
        if re.fullmatch(r"C[0-9]+", str(part["props"].get("Supplier Part", "")))
    }
    warnings, other = [], []
    for finding in findings:
        affected = finding.get("primitives") or []
        refs = [str(item.get("name", "")).split("($", 1)[0] for item in affected]
        if (
            finding.get("type") == "warn"
            and finding.get("rule") == "ATTRMATCHCODE"
            and refs
            and all(ref in coded for ref in refs)
        ):
            warnings.append(finding)
        else:
            other.append(finding)
    return warnings, other


def acquire(
    cli_path, project, dest, nets=None, *, require_clean=True, target_board=None
):
    """Read the selected PCB and its associated native cross-page schematic."""
    invoke = runpy.run_path(str(HERE / "repair-pcb.py"))["invoke"]
    compare = runpy.run_path(str(HERE / "export-production.py"))["compare"]
    reader = (HERE / "read-integrity.js").read_text()
    with tempfile.TemporaryDirectory(prefix="jlc-native-") as folder:
        copy = Path(folder) / "project"
        shutil.copytree(project.parent, copy)
        path = copy / project.name
        sid = cli(cli_path, "open", "--headless", "--path", str(path))["sessionId"]
        options = SimpleNamespace(cli=cli_path, session=sid)

        def active(uuid, doc_type):
            args = dict(uuid=uuid, project=target["projectUuid"], documentType=doc_type)
            if not invoke(options, OPEN, args):
                raise RuntimeError("Native document did not open: " + uuid)

        try:
            for _ in range(90):
                inventory = invoke(options, INVENTORY) or {}
                if inventory.get("pcbs") and inventory.get("boards"):
                    break
                time.sleep(0.4)
            else:
                raise RuntimeError(
                    "Native PCB and board inventory did not become ready"
                )
            targets = targets_for(inventory)
            target = select_target(targets, target_board)
            if not target["pages"]:
                raise ValueError(
                    f"Target PCB {target['pcbName']} has no associated schematic pages"
                )

            page_refs = {}
            for index, page in enumerate(target["pages"]):
                active(page["uuid"], 1)
                data = invoke(
                    options,
                    SCH,
                    dict(
                        uuid=page["uuid"],
                        project=target["projectUuid"],
                        includeNetlist=index == 0,
                    ),
                )
                page_refs[page["uuid"]] = sorted(set(data["refs"]))
                if index == 0:
                    sch, erc = data["netlist"], data["erc"]

            active(target["pcbUuid"], 3)
            command = (
                """
const {pcbUuid, project} = __CLI__.args;
const pcbBefore = await eda.pcb_Net.getNetlist("JLCEDA");
"""
                + reader[: reader.rfind("return {")]
                + """
if (doc.uuid !== pcbUuid || doc.parentProjectUuid !== project ||
    pcbBefore !== await eda.pcb_Net.getNetlist("JLCEDA"))
    throw Error("Target PCB or native netlist changed during copper acquisition");
"""
                + reader[reader.rfind("return {") :].replace(
                    "return {", "return {pcbNetlist: JSON.parse(pcbBefore),", 1
                )
            )
            configured_nets = (
                sorted(set(nets))
                if nets is not None
                else sorted(
                    {
                        pin["net"]
                        for component in sch["components"].values()
                        for pin in component["pinInfoMap"].values()
                        if pin["net"]
                    }
                )
            )
            args = dict(
                nets=configured_nets,
                powerNets=configured_nets,
                needCam=True,
                powerLayout=True,
                pcbUuid=target["pcbUuid"],
                project=target["projectUuid"],
            )
            try:
                snapshot = invoke(options, command, args)
                renormalized = False
            except RuntimeError as exc:
                if "采集期间 PCB 已改变" not in str(exc):
                    raise
                snapshot = invoke(options, command, args)
                renormalized = True
            drc = invoke(options, "return await eda.pcb_Drc.checkDetailed()")
        finally:
            cli(cli_path, "session", "close", "--session", sid)
    sourcing_erc, other_erc = procurement_erc(erc, sch)
    if require_clean and (other_erc or drc["state"] != "passed" or drc["totalCount"]):
        raise ValueError(f"Native ERC/DRC failed: {len(other_erc)}/{drc['totalCount']}")
    if not snapshot.get("cam"):
        raise ValueError("Native copper/IPC export unavailable")
    pcb = snapshot.pop("pcbNetlist")
    pins = compare(sch, pcb)
    if pins["status"] != "passed":
        details = dict(errors=pins["errors"][:8], differences=pins["differences"][:8])
        raise ValueError(
            f"Target {target['pcbName']}: schematic and PCB netlists differ: {details}"
        )
    dest.mkdir(parents=True, exist_ok=False)
    write_json(dest / "schematic-netlist.json", sch)
    write_json(dest / "pcb-netlist.json", pcb)
    cam = snapshot["cam"]
    (dest / "board.zip").write_bytes(base64.b64decode(cam["gerber"], validate=True))
    (dest / "board.356").write_bytes(cam["ipc"].encode("utf-8"))
    snapshot["cam"] = None  # Separate release files avoid duplicating large CAM blobs.
    write_json(dest / "pcb.json", snapshot)
    hashes = {p.name: sha(p) for p in sorted(dest.iterdir())}
    write_json(
        dest / "acquisition.json",
        dict(
            documentUuid=snapshot["documentUuid"],
            availablePcbs=targets,
            schematicNetlistPageUuid=target["pages"][0]["uuid"],
            schematicPageReferences=page_refs,
            nativeCopper=dict(
                layers=[
                    {"layerId": layer["layerId"], "name": layer["layerName"]}
                    for layer in snapshot["stack"]["layers"]
                    if layer["kind"] == "copper"
                ],
                pads=len(snapshot["pads"]),
                vias=len(snapshot["vias"]),
                segments=len(snapshot["lines"]),
            ),
            pcbSourceRenormalizedBeforeAcquisition=renormalized,
            nativePinComparison=pins,
            ercCount=len(erc),
            procurementErcWarnings=sourcing_erc,
            drcCount=drc["totalCount"],
            sha256=hashes,
        ),
    )
