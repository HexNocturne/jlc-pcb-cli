"""Export a real LCEDA-Pro schematic netlist and measure an ideal RC benchmark in ngspice."""

import argparse
import copy
import ctypes
import ctypes.util
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

HERE = Path(__file__).resolve().parent
PAGE = "3660315a9af3df25"
MAC_CLI = "/Applications/嘉立创EDA(专业版).app/Contents/MacOS/LCEDA-Pro"
KICAD_SPICE = "/Applications/KiCad/KiCad.app/Contents/Frameworks/libngspice.0.dylib"


def cli(binary, *args):
    result = subprocess.run(
        [binary, *args], capture_output=True, text=True, check=False, encoding="utf-8"
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout[:1000])
    reply = json.loads(result.stdout)
    if not reply["ok"]:
        raise RuntimeError(str(reply.get("error")))
    return reply["value"]


def export(binary, dest):
    shutil.copytree(HERE / "rc", dest / "project")
    session = cli(
        binary, "open", "--headless", "--path", str(dest / "project/RC.eprj3")
    )["sessionId"]
    try:
        deadline = time.monotonic() + 30
        while True:
            ready = cli(
                binary,
                "invoke",
                "--session",
                session,
                "--code",
                "return await eda.dmt_Project.waitForReady(undefined,2000)",
            )
            if ready:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("Temporary schematic project did not become ready")
            time.sleep(0.4)
        code = """
if (!await eda.dmt_Project.waitForReady(undefined,20000)) throw Error("RC project is not ready");
const tab = await eda.dmt_EditorControl.openDocument(__CLI__.args.page);
if (!tab || !await eda.dmt_EditorControl.waitForDocumentReady(tab, 20000)) throw Error("RC page is not ready: " + JSON.stringify([tab,(await eda.dmt_Schematic.getAllSchematicPagesInfo()).map(p=>[p.name,p.uuid])]));
const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (doc.uuid !== __CLI__.args.page) throw Error("Unexpected active page");
const f = await eda.sch_ManufactureData.getNetlistFile("rc", "JLCEDA");
if (!f?.size) throw Error("No electrical netlist");
return JSON.parse(await f.text());
"""
        return cli(
            binary,
            "invoke",
            "--session",
            session,
            "--code",
            code,
            "--args",
            json.dumps({"page": PAGE}),
        )
    finally:
        cli(binary, "session", "close", "--session", session)


def benchmark_deck(netlist):
    components = list(netlist["components"].values())
    parts = {c["props"]["Designator"]: c for c in components}
    if set(parts) != {"J1", "R1", "C1"} or len(components) != 3:
        raise ValueError("Fixture must contain only J1, R1 and C1")

    def pins(ref):
        mapping = parts[ref]["pinInfoMap"]
        if set(mapping) != {"1", "2"}:
            raise ValueError(f"Unexpected pin numbers at {ref}")
        return tuple(mapping[str(i)]["net"] for i in (1, 2))

    vin, ground = pins("J1")
    resistor, capacitor = pins("R1"), pins("C1")
    output = (set(resistor) & set(capacitor)) - {vin, ground}
    if len(output) != 1:
        raise ValueError("R1 and C1 have no unique common output")
    vout = output.pop()
    if (
        not all((vin, ground, vout))
        or len({vin, ground, vout}) != 3
        or (set(resistor) != {vin, vout} or set(capacitor) != {ground, vout})
    ):
        raise ValueError(
            "Exported connectivity disagrees with the independent RC topology"
        )
    r, c = (parts[ref]["props"]["Value"] for ref in ("R1", "C1"))
    if r != "1k" or c != "100n":
        raise ValueError("Golden BOM is R1=1k and C1=100n")
    nodes = {vin: "vin", ground: "0", vout: "vout"}

    def passive(ref, terminal_nets, value):
        return " ".join([ref, *(nodes[n] for n in terminal_nets), value])

    return [
        "LCEDA passive RC; connector J1 driven by ideal 1V bench source",
        "Vbench vin 0 DC 1 AC 1 PULSE(0 1 0 1n 1n 10m 20m)",
        passive("R1", resistor, r),
        passive("C1", capacitor, c),
    ]


COMMANDS = [
    "op",
    "wrdata dc.dat v(vout)",
    "ac dec 100 1 1Meg",
    "wrdata ac.dat v(vout)",
    "tran 1u 1m",
    "wrdata step.dat v(vout)",
]


def run_engine(lines, dest, binary, library):
    if binary:
        deck = dest / "rc.cir"
        deck.write_text(
            "\n".join([*lines, ".control", *COMMANDS, "quit", ".endc", ".end", ""])
        )
        p = subprocess.run(
            [binary, "-b", deck.name],
            cwd=dest,
            capture_output=True,
            check=False,
            text=True,
        )
        if p.returncode:
            raise RuntimeError(p.stderr or p.stdout)
        return str(binary)
    if not library:
        raise RuntimeError(
            "Provide ngspice on PATH or --libngspice /path/to/libngspice"
        )
    lib = ctypes.CDLL(str(library))
    messages = []
    callback_type = ctypes.CFUNCTYPE(
        ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p
    )

    @callback_type
    def capture(message, _ident, _user):
        messages.append(message.decode("utf-8", "replace"))
        return 0

    rc = lib.ngSpice_Init(capture, None, None, None, None, None, None)
    data = [s.encode() for s in [*lines, ".end"]]
    deck = (ctypes.c_char_p * (len(data) + 1))(*data, None)
    old = os.getcwd()
    try:
        os.chdir(dest)
        if rc or lib.ngSpice_Circ(deck):
            raise RuntimeError("ngspice initialization or circuit load failed")
        for cmd in COMMANDS:
            if lib.ngSpice_Command(cmd.encode()):
                raise RuntimeError(f"ngspice failed during {cmd}")
    finally:
        os.chdir(old)
    if any("error" in msg.lower() or "fatal" in msg.lower() for msg in messages):
        raise RuntimeError("\n".join(messages))
    return next(
        (m.removeprefix("stdout ** ") for m in messages if "shared library" in m),
        str(library),
    )


def numbers(path, columns):
    rows = [
        list(map(float, line.split()))
        for line in path.read_text().splitlines()
        if line.strip()
    ]
    if not rows or any(
        len(row) != columns or not all(math.isfinite(x) for x in row) for row in rows
    ):
        raise RuntimeError(f"Invalid solver output: {path.name}")
    return rows


def crossing(rows, target):
    for (x, y), (xx, yy) in zip(rows, rows[1:]):
        if min(y, yy) <= target <= max(y, yy) and y != yy:
            return x + (xx - x) * (target - y) / (yy - y)
    raise RuntimeError(f"Missing measurement crossing at {target}")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--cli", default=os.getenv("LCEDA_CLI") or shutil.which("lceda-pro") or MAC_CLI
    )
    p.add_argument("--ngspice", default=shutil.which("ngspice"))
    p.add_argument(
        "--libngspice",
        default=os.getenv("LIBNGSPICE")
        or ctypes.util.find_library("ngspice")
        or (KICAD_SPICE if Path(KICAD_SPICE).is_file() else None),
    )
    args = p.parse_args()
    with tempfile.TemporaryDirectory(prefix="jlc-rc-") as d:
        dest = Path(d)
        netlist = export(args.cli, dest)
        deck = benchmark_deck(netlist)
        floating = copy.deepcopy(netlist)
        connector = next(
            c
            for c in floating["components"].values()
            if c["props"]["Designator"] == "J1"
        )
        connector["pinInfoMap"]["2"]["net"] = ""
        try:
            benchmark_deck(floating)
        except ValueError as error:
            if "connectivity" not in str(error):
                raise
        else:
            raise RuntimeError("Missing reference return was accepted")
        engine = run_engine(deck, dest, args.ngspice, args.libngspice)
        dc = numbers(dest / "dc.dat", 2)[0][1]
        ac = numbers(dest / "ac.dat", 3)
        tr = numbers(dest / "step.dat", 2)
        db = [
            (math.log10(f), 20 * math.log10(abs(complex(re, im)))) for f, re, im in ac
        ]
        corner = 10 ** crossing(db, -10 * math.log10(2))
        t63 = crossing(tr, 1 - math.exp(-1))
        fc = 1 / (2 * math.pi * 1e3 * 100e-9)
        error = abs(corner / fc - 1)
        passed = abs(dc - 1) < 1e-5 and error < 0.01 and abs(t63 / 1e-4 - 1) < 0.01
        print(
            json.dumps(
                {
                    "passed": passed,
                    "schematic": PAGE,
                    "floatingGroundRejected": True,
                    "engine": engine,
                    "input": "LCEDA JLCEDA pin netlist + explicit ideal RC models",
                    "dcVolts": dc,
                    "cornerHz": corner,
                    "analyticHz": fc,
                    "relativeError": error,
                    "step63Seconds": t63,
                    "acSamples": len(ac),
                    "transientSamples": len(tr),
                },
                indent=2,
            )
        )
        if not passed:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
