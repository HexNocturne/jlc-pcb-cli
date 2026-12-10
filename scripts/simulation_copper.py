"""Measure loop transfer resistance on native Gerber, drill and IPC copper."""

import base64
import copy
import json
import math
import runpy
from pathlib import Path

HERE = Path(__file__).resolve().parent
sha = runpy.run_path(str(HERE / "simulation_native.py"))["sha"]


def copper_tools(snap):
    stack = snap["stack"]
    compute_centers = runpy.run_path(str(HERE / "integrity-power.py"))["copper_layers"]
    layers = {
        k: dict(thicknessMm=t, zMm=z)
        for k, (t, z) in compute_centers(stack, True).items()
    }
    power = runpy.run_path(str(HERE / "check-plane-power.py"))
    fem = runpy.run_path(str(HERE / "plane-mesh.py"))
    return layers, power, fem


def solve_matrix(
    name,
    anchors,
    snap,
    layers,
    power,
    fem,
    *,
    temperature=20,
    plating=0.025,
    omit_ground_slots=True,
):
    from shapely import set_precision

    positive, negative, endpoints = anchors
    source = dict(voltageV=5, positive=positive, negative=negative)
    loads = [dict(id=k, positive=p, negative=n, currentA=0) for k, p, n in endpoints]
    spec = dict(
        source=source, loads=loads, temperatureC=temperature, viaPlatingMm=plating
    )
    spec = power["bind_ports"](spec, snap["pads"], layers)
    report = {"resolvedSpec": spec}
    nets = power["validate"](spec)
    rail_snapshot = {**snap, "vias": [v for v in snap["vias"] if v["net"] in nets]}
    try:
        planes, barrels = power["cam_model"](
            rail_snapshot, nets, layers, report, omit_ground_slots=omit_ground_slots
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


def read_capture(folder):
    evidence = json.loads((folder / "acquisition.json").read_text())
    required = {
        "schematic-netlist.json",
        "pcb-netlist.json",
        "pcb.json",
        "board.zip",
        "board.356",
    }
    if set(evidence["sha256"]) != required:
        raise ValueError("Incomplete native capture digests")
    for name, expected in evidence["sha256"].items():
        if sha(folder / name) != expected:
            raise ValueError(f"Native input changed: {name}")
    snap = json.loads((folder / "pcb.json").read_text())
    if (
        evidence["documentUuid"] != snap["documentUuid"]
        or evidence["nativePinComparison"]["status"] != "passed"
    ):
        raise ValueError("Native capture UUID or schematic/PCB pin comparison mismatch")
    snap["cam"] = dict(
        gerber=base64.b64encode((folder / "board.zip").read_bytes()).decode("ascii"),
        ipc=(folder / "board.356").read_bytes().decode("utf-8"),
    )
    return evidence, snap
