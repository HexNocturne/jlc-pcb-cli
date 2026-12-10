"""Export clean/mirrored J1 fixtures via LCEDA, break exported copper, and check all three against independent references."""

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CHECK = ROOT.parents[1] / "scripts" / "production-dfm.py"
PCB_ID = "420dfdb84ade2c20"


def cli(binary, *args):
    cmd = [binary, *map(str, args)]
    ran = subprocess.run(cmd, capture_output=True, text=True, check=False)
    try:
        data = json.loads(ran.stdout.splitlines()[0])
    except (ValueError, IndexError) as exc:
        raise RuntimeError(ran.stderr or ran.stdout[-1000:]) from exc
    if ran.returncode or not data["ok"]:
        raise RuntimeError(data.get("error") or ran.stderr)
    return data["value"]


def mirrored(source):
    # Flip contact positions within the footprint, keeping component side, pin IDs,
    # netlist and mating drawing fixed. A file-name switch alone cannot pass this test.
    rows, count, doc = [], 0, None
    for line in source.splitlines():
        header, data = (json.loads(x) for x in line.rstrip("|").split("||", 1))
        if header["type"] == "DOCHEAD":
            doc = data["docType"]
        if doc == "FOOTPRINT" and header["type"] == "PAD":
            data["centerX"] = 80 - data["centerX"]
            line = (
                "||".join(json.dumps(x, separators=(",", ":")) for x in (header, data))
                + "|"
            )
            count += 1
        rows.append(line)
    if count != 3:
        raise RuntimeError("expected three J1 contacts")
    return "\n".join(rows) + "\n"


def export(binary, out, reverse):
    with tempfile.TemporaryDirectory(prefix="jlc-coupon-", dir=out.parent) as tmp:
        root = Path(tmp)
        proj = root / "Manufacturing.eprj3"
        proj.write_text(
            json.dumps(
                {
                    "name": "Manufacturing",
                    "uuid": uuid.uuid4().hex,
                    "format": "folder",
                    "boards": [],
                    "config": {},
                }
            )
        )
        source = (ROOT / "coupon.epcb2").read_text()
        pcb = root / "pcb" / "ManufacturingCoupon.epcb2"
        pcb.parent.mkdir()
        pcb.write_text(mirrored(source) if reverse else source)
        validated = cli(binary, "format", "validate", "--file", pcb)
        if not validated["ok"]:
            raise RuntimeError(validated["problems"])
        session = cli(binary, "open", "--headless", "--path", proj)["sessionId"]
        try:
            deadline = time.monotonic() + 30
            while True:
                boards = cli(
                    binary,
                    "invoke",
                    "--session",
                    session,
                    "--code",
                    "return (await eda.dmt_Pcb.getAllPcbsInfo()) || [];",
                )
                if any(b["uuid"] == PCB_ID for b in boards):
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"coupon missing from project: {boards}")
                time.sleep(0.5)
            script = root / "export.js"
            script.write_text(
                "await eda.dmt_Project.waitForReady();\n"
                "const list = await eda.dmt_Pcb.getAllPcbsInfo();\n"
                "const pcb = await eda.dmt_EditorControl.openDocument("
                + json.dumps(PCB_ID)
                + ");\n"
                'if(!pcb) throw Error("coupon did not open: "+JSON.stringify(list));\n'
                'const gerber = await eda.pcb_ManufactureData.getGerberFile("Coupon");\n'
                'const bytes = new Uint8Array(await gerber.arrayBuffer()); let binary = "";\n'
                "for(let i=0;i<bytes.length;i+=4096) binary += String.fromCharCode(...bytes.subarray(i,i+4096));\n"
                'const ipc = await eda.pcb_ManufactureData.getIpcD356AFile("Coupon");\n'
                "return {zip:btoa(binary), ipc:await ipc.text()};\n"
            )
            result = cli(binary, "invoke", "--session", session, "--code-file", script)
            out.with_suffix(".zip").write_bytes(
                base64.b64decode(result["zip"], validate=True)
            )
            out.with_suffix(".356").write_text(result["ipc"])
        finally:
            cli(binary, "session", "close", "--session", session)


def break_trace(source, target):
    # Fixture exporter uses mm/FSLAX45Y45. Lift the plotting pen across 0.6 mm
    # around the middle of its only trace. All other bytes and IPC stay intact.
    draw = b"G01X508000Y508000D02*\nG01X2032000Y508000D01*"
    broken = b"G01X508000Y508000D02*\nG01X1240000Y508000D01*\nG01X1300000Y508000D02*\nG01X2032000Y508000D01*"
    with zipfile.ZipFile(source) as src, zipfile.ZipFile(target, "x") as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == "Gerber_TopLayer.GTL":
                data = data.replace(b"\r\n", b"\n")
                if (
                    data.count(draw) != 1
                    or b"%FSLAX45Y45*%" not in data
                    or b"%MOMM*%" not in data
                ):
                    raise RuntimeError(
                        "Gerber encoding changed; check the coupon damage operation"
                    )
                data = data.replace(draw, broken)
            dst.writestr(info, data)


def check(out, case, gerber, ipc, expected):
    report = out / (case + "-dfm.json")
    cmd = [
        sys.executable,
        str(CHECK),
        "--gerber",
        str(gerber),
        "--ipc",
        str(ipc),
        "--out",
        str(report),
        "--fpc",
        str(ROOT / "contact-drawing.json"),
        "--layers",
        "2",
    ]
    status = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if not report.exists():
        raise RuntimeError(status.stderr or status.stdout)
    r = json.loads(report.read_text())
    codes = sorted(item["code"] for item in r["issues"])
    if (
        r["status"] != ("issues" if expected else "passed")
        or codes != expected
        or status.returncode != int(bool(expected))
        or r["coverage"]["testPoints"] != 5
    ):
        raise RuntimeError(f"{case}: {r}")
    if expected == ["OPEN"]:
        hit = r["issues"][0]
        candidate = hit["nearestGapCandidate"]
        if (
            candidate["positionMm"] != [12.7, 5.08]
            or abs(candidate["gapMm"] - 0.3968) > 0.001
        ):
            raise RuntimeError(f"wrong copper-gap location: {candidate}")
        if hit["net"] != "TRACE_A" or len(hit["disconnected"]) != 2:
            raise RuntimeError(f"unexpected net/contact split: {hit}")
    if expected == ["FPC_MIRROR"] and r["issues"][0]["ref"] != "J1":
        raise RuntimeError("mirror reported for wrong connector")
    return {
        "case": case,
        "codes": codes,
        "status": r["status"],
        "contacts": r["coverage"]["testPoints"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=os.environ.get("LCEDA_CLI", "lceda-pro"))
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="New directory to retain exported files and reports",
    )
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    clean = out / "clean"
    flipped = out / "mirrored"
    export(args.cli, clean, False)
    export(args.cli, flipped, True)
    damaged = out / "open.zip"
    break_trace(clean.with_suffix(".zip"), damaged)
    results = [
        check(out, "clean", clean.with_suffix(".zip"), clean.with_suffix(".356"), []),
        check(
            out,
            "mirrored",
            flipped.with_suffix(".zip"),
            flipped.with_suffix(".356"),
            ["FPC_MIRROR"],
        ),
        check(out, "open", damaged, clean.with_suffix(".356"), ["OPEN"]),
    ]
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
