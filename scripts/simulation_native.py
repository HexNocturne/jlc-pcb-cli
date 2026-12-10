"""Acquire native circuit and manufacturing evidence from the same LCEDA project copy."""

import base64
import hashlib
import json
import runpy
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent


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


def acquire(cli_path, project, dest, nets=None, *, require_clean=True):
    """Read both netlists and CAM from an isolated copy of the native project."""
    invoke = runpy.run_path(str(HERE / "repair-pcb.py"))["invoke"]
    compare = runpy.run_path(str(HERE / "export-production.py"))["compare"]
    reader = (HERE / "read-integrity.js").read_text()
    with tempfile.TemporaryDirectory(prefix="jlc-native-") as folder:
        copy = Path(folder) / "project"
        shutil.copytree(project.parent, copy)
        path = copy / project.name
        sid = cli(cli_path, "open", "--headless", "--path", str(path))["sessionId"]
        options = SimpleNamespace(cli=cli_path, session=sid)

        def active(uuid):
            ready = invoke(
                options,
                """const id=__CLI__.args.uuid;
                const t=await eda.dmt_EditorControl.openDocument(id);
                return await eda.dmt_EditorControl.waitForDocumentReady(t,30000) &&
                    (await eda.dmt_SelectControl.getCurrentDocumentInfo())?.uuid === id;""",
                {"uuid": uuid},
            )
            if not ready:
                raise RuntimeError("Native document did not open: " + uuid)

        try:
            for _ in range(90):
                boards = invoke(
                    options, "return await eda.dmt_Pcb.getAllPcbsInfo() || []"
                )
                if boards:
                    break
                time.sleep(0.4)
            pages = invoke(
                options,
                "return await eda.dmt_Schematic.getAllSchematicPagesInfo() || []",
            )
            if len(pages) != 1 or len(boards) != 1:
                raise ValueError("Expected one schematic page and one PCB")
            active(pages[0]["uuid"])
            erc = invoke(options, "return await eda.sch_Drc.check(true,false,true)")
            sch = invoke(
                options, 'return JSON.parse(await eda.sch_Netlist.getNetlist("JLCEDA"))'
            )
            active(boards[0]["uuid"])
            command = reader[: reader.rfind("return {")] + reader[
                reader.rfind("return {") :
            ].replace(
                "return {",
                'return {pcbNetlist: JSON.parse(await eda.pcb_Net.getNetlist("JLCEDA")),',
                1,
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
    if require_clean and (erc or drc["state"] != "passed" or drc["totalCount"]):
        raise ValueError(f"Native ERC/DRC failed: {len(erc)}/{drc['totalCount']}")
    if not snapshot.get("cam"):
        raise ValueError("Native copper/IPC export unavailable")
    pcb = snapshot.pop("pcbNetlist")
    pins = compare(sch, pcb)
    if pins["status"] != "passed":
        raise ValueError("Schematic and PCB netlists differ")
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
            pcbSourceRenormalizedBeforeAcquisition=renormalized,
            nativePinComparison=pins,
            ercCount=len(erc),
            drcCount=drc["totalCount"],
            sha256=hashes,
        ),
    )
