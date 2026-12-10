"""Derive the three-rail board power paths from native terminals and post-drill CAM copper."""

import argparse
import base64
import copy
import json
import math
import runpy

from shapely import set_precision
from pathlib import Path

from acquire import SCRIPTS, sha, write_json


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


def solve_matrix(name, anchors, snap, layers, power, fem):
    positive, negative, endpoints = anchors
    source = dict(voltageV=5, positive=positive, negative=negative)
    loads = [dict(id=k, positive=p, negative=n, currentA=0) for k, p, n in endpoints]
    spec = dict(source=source, loads=loads, temperatureC=20, viaPlatingMm=0.025)
    # Both J3 plated terminal contacts are modeled at the top copper land.
    spec = power["bind_ports"](spec, snap["pads"], layers)
    report = {"resolvedSpec": spec}
    nets = power["validate"](spec)
    rail_snapshot = {**snap, "vias": [v for v in snap["vias"] if v["net"] in nets]}
    try:
        planes, barrels = power["cam_model"](
            rail_snapshot, nets, layers, report, omit_ground_slots=True
        )
    except ValueError as exc:
        raise ValueError(f"{name}: {report.get('findings', exc)}") from exc
    # CAM polygon arcs and merged endpoint disks may create sub-micron slivers.
    # Snap the CAM boundary to a 2 µm grid before constructing the plate electrodes.
    planes = {
        key: set_precision(geometry.simplify(0.002, preserve_topology=True), 0.002)
        for key, geometry in planes.items()
    }
    model = fem["model"](planes, layers, barrels, spec)
    model["minMeshAngleDeg"] = 0
    print(f"Meshing {name}", flush=True)
    refinements = []
    for pitch in (0.64, 0.42):
        columns, mesh = [], []
        # This four-plane fixture includes every connected ground barrel and
        # the additional Rev B stitching and copper-fill contours.
        assembled = fem["assemble"](model, pitch, max_elements=320_000)
        for active in range(len(spec["loads"])):
            test = copy.deepcopy(spec)
            test["loads"][active]["currentA"] = 1.0
            result, _ = fem["solve_step"](model, test, pitch, assembled=assembled)
            # Keep native FEM and replayed JSON identical at the model boundary.
            columns.append([float(load["dropMv"]) for load in result["loads"]])
            mesh.append({k: result[k] for k in ("nodes", "elements", "kclResidualA")})
        matrix = list(map(list, zip(*columns)))
        if any(
            not math.isfinite(row[i]) or row[i] <= 0 for i, row in enumerate(matrix)
        ):
            raise ValueError(f"{name}: invalid local DC resistance")
        for i, row in enumerate(matrix):
            for j, r in enumerate(row):
                if not math.isclose(r, matrix[j][i], abs_tol=0.00001):
                    raise ValueError(f"{name}: transfer impedance reciprocity failed")
        refinements.append(dict(meshMm=pitch, matrix_mOhm=matrix, solver=mesh))
    old, fine = (r["matrix_mOhm"] for r in refinements)
    sensitivity = max(abs(v - w) for x, y in zip(old, fine) for v, w in zip(x, y))
    if sensitivity > max(1.8, max(fine[i][i] for i in range(len(fine))) * 0.10):
        raise ValueError(f"{name}: copper mesh sensitivity {sensitivity:.3f} mΩ")
    return dict(
        terminals=spec,
        transferMatrix_mOhm=fine,
        meshSensitivity_mOhm=sensitivity,
        refinements=refinements,
        terminalChecks=report["coverage"]["terminalChecks"],
        nativeCopper=report["coverage"]["copper"],
        omittedGroundSlotBarrels=report["coverage"]["omittedParallelGroundSlotBarrels"],
    )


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


def read_capture(folder):
    evidence = json.loads((folder / "acquisition.json").read_text())
    for name, expected in evidence["sha256"].items():
        if sha(folder / name) != expected:
            raise ValueError(f"Native input changed: {name}")
    snap = json.loads((folder / "pcb.json").read_text())
    snap["cam"] = dict(
        gerber=base64.b64encode((folder / "board.zip").read_bytes()).decode("ascii"),
        ipc=(folder / "board.356").read_bytes().decode("utf-8"),
    )
    return evidence, snap


def measure(folder, evidence, snap):
    stack = snap["stack"]
    compute_centers = runpy.run_path(str(SCRIPTS / "integrity-power.py"))[
        "copper_layers"
    ]
    layers = {
        k: dict(thicknessMm=t, zMm=z)
        for k, (t, z) in compute_centers(stack, True).items()
    }
    power = runpy.run_path(str(SCRIPTS / "check-plane-power.py"))
    fem = runpy.run_path(str(SCRIPTS / "plane-mesh.py"))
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
