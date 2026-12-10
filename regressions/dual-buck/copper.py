"""Derive the three-rail board power paths from native terminals and post-drill CAM copper."""

import argparse
import json
import runpy

from pathlib import Path

from acquire import SCRIPTS, write_json

engine = runpy.run_path(str(SCRIPTS / "simulation_copper.py"))
solve_matrix, read_capture = engine["solve_matrix"], engine["read_capture"]


def pad(net, ref, pin, radius):
    return dict(net=net, ref=ref, pin=str(pin), radiusMm=radius, layer=1)


def supply_cases():
    ground = "GND"
    return {
        "usb": (
            pad("VBUS", "U4", 5, 0.12),
            pad(ground, "U4", 8, 0.10),
            [
                ("A", pad("VBUS", "J1", "A9", 0.12), pad(ground, "J1", "A12", 0.12)),
                ("B", pad("VBUS", "J1", "B9", 0.12), pad(ground, "J1", "B12", 0.12)),
            ],
        ),
        "input": (
            pad("VPD", "U4", 6, 0.12),
            pad(ground, "U4", 8, 0.10),
            [
                ("U2", pad("VPD", "C12", 1, 0.41), pad(ground, "C12", 2, 0.41)),
                ("U3", pad("VPD", "C22", 1, 0.41), pad(ground, "C22", 2, 0.41)),
                ("RAW", pad("VPD", "J3", 1, 0.80), pad(ground, "J3", 2, 0.80)),
            ],
        ),
        **{
            rail: (
                pad(rail, cap, 1, 0.41),
                pad(ground, cap, 2, 0.41),
                [(rail, pad(rail, "J3", pin, 0.80), pad(ground, "J3", 2, 0.80))],
            )
            for rail, cap, pin in [("VOUT5", "C14", 3), ("VOUT3V3", "C24", 4)]
        },
    }


def circuit_input(netlist):
    parts = {p["props"]["Designator"]: p for p in netlist["components"].values()}

    def value(ref):
        return parts[ref]["props"]["Value"]

    def kilo(ref):
        return 1000 * float(value(ref).split()[0].removesuffix("k"))

    return dict(
        efuseRilmOhm=kilo("R36"),
        outputV=[
            round(0.8 * (1 + kilo(r) / kilo(g)), 4)
            for r, g in [("R11", "R12"), ("R21", "R22")]
        ],
        inductance_uH=[
            float(value(r).split()[-1].removesuffix("uH")) for r in ("L1", "L2")
        ],
    )


def measure(folder, evidence, snap):
    layers, power, fem = engine["copper_tools"](snap)
    cases = {
        name: solve_matrix(name, anchors, snap, layers, power, fem)
        for name, anchors in supply_cases().items()
    }
    common = sum(map(sum, cases["usb"]["transferMatrix_mOhm"])) / 4.0
    inputs = circuit_input(json.loads((folder / "schematic-netlist.json").read_text()))
    return dict(
        **inputs,
        documentUuid=evidence["documentUuid"],
        sourceSha256=evidence["sha256"],
        copperTemperature_C=20,
        viaPlatingMm=0.025,
        layers=layers,
        commonVBUS_mOhm=common,
        transferCopper_mOhm=cases["input"]["transferMatrix_mOhm"][0][1],
        inputCopper_mOhm=[cases["input"]["transferMatrix_mOhm"][i][i] for i in (0, 1)],
        outputCopper_mOhm=[
            cases[rail]["transferMatrix_mOhm"][0][0] for rail in ("VOUT5", "VOUT3V3")
        ],
        matrix=cases,
        notes=[
            "Copper-only DC resistance at 20 C from actual Gerber, drill and IPC islands.",
            "VBUS current splits equally between the two USB contact pairs in this model.",
            "Buck input ports are at the bulk capacitors. Output ports are at the first output capacitor to J3.",
            "Parallel grounded USB mounting-slot barrels omitted. Circular plated via and through-hole barrels included.",
            "Transfer matrices are within each rail/return system; the reduced model uses self resistance unless explicitly stated.",
        ],
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--native", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    write_json(a.out, measure(a.native, *read_capture(a.native)))


if __name__ == "__main__":
    main()
