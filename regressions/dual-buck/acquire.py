"""Acquire one frozen PDU project through LCEDA Pro."""

import argparse
import base64
import hashlib
import json
import runpy
import shutil
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
SKILL = HERE.parents[1]
SCRIPTS = SKILL / "scripts"
NETS = ["VBUS", "VPD", "VOUT5", "VOUT3V3", "GND", "SW5", "SW3V3"]


def write_json(path, value):
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    )


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def acquire(cli_path, project, dest):
    """Read both netlists and the CAM from the same unmodified native project copy."""
    cli = runpy.run_path(str(SKILL / "regressions/layout/run.py"))["cli"]
    invoke = runpy.run_path(str(SCRIPTS / "repair-pcb.py"))["invoke"]
    compare = runpy.run_path(str(SCRIPTS / "export-production.py"))["compare"]
    reader = (SCRIPTS / "read-integrity.js").read_text()
    with tempfile.TemporaryDirectory(prefix="pdu-native-") as folder:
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
            args = dict(nets=NETS, powerNets=NETS, needCam=True, powerLayout=True)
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
    if erc != [] or drc["state"] != "passed" or drc["totalCount"] != 0:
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
            ercCount=0,
            drcCount=0,
            sha256=hashes,
        ),
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cli", required=True)
    p.add_argument("--project", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    acquire(a.cli, a.project.resolve(), a.out.resolve())


if __name__ == "__main__":
    main()
