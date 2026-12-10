"""Prove local reference-plane continuity from the current Gerber, drill and IPC export."""

import base64
import hashlib
import math
import runpy
import tempfile
import warnings
from pathlib import Path

from shapely.geometry import LineString
from shapely.ops import unary_union

DFM = Path(__file__).with_name("production-dfm.py")
SCALE = {"mil": 0.0254, "mm": 1, "um": 0.001}


def read_cam(files, artwork, collect, inspect_barrel=None, inspect_geometry=None):
    with tempfile.TemporaryDirectory(prefix="jlc-reference-") as tmp:
        archive = Path(tmp) / "board.zip"
        ipc = Path(tmp) / "board.356"
        archive.write_bytes(base64.b64decode(files["gerber"], validate=True))
        ipc.write_text(files["ipc"], encoding="utf-8")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            dfm = runpy.run_path(str(DFM))["run"](
                archive,
                ipc,
                expected_layers=len(artwork),
                inspect_copper=collect,
                inspect_barrel=inspect_barrel,
                inspect_geometry=inspect_geometry,
            )
        notes = sorted(
            {
                str(w.message)
                for w in caught
                if not issubclass(w.category, DeprecationWarning)
            }
        )
        if any(
            "G90 header statement found after end of header" not in note
            for note in notes
        ):
            raise ValueError("Gerber/钻孔解析需复核 " + str(notes))
        if dfm["coverage"]["orderedCopperLayers"] != artwork:
            raise ValueError("Gerber 层序与实际叠层不一致")
        hashes = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (archive, ipc)
        }
    return dfm, hashes, notes


def plane_checks(snap, specs, files):
    ordered = sorted(snap["stack"]["layers"], key=lambda layer: layer["zIndex"])
    copper = [layer["layerId"] for layer in ordered if layer["kind"] == "copper"]
    artwork = [".gtl"] + [f".g{i}" for i in range(1, len(copper) - 1)] + [".gbl"]
    drawings = {}
    scale = SCALE[snap["stack"]["unit"]]
    by_id = {row["layerId"]: i for i, row in enumerate(ordered)}

    def collect(ext, islands):
        drawings[ext] = islands

    dfm, hashes, notes = read_cam(files, artwork, collect)
    index = dict(zip(copper, artwork))
    masks = {}

    def geometry(layer, net):
        key = (layer, net)
        if key not in masks:
            # An island with conflicting IPC labels cannot establish a reference net.
            masks[key] = unary_union(
                [g for g, ns in drawings[index[layer]] if net is None or ns == (net,)]
            )
        return masks[key]

    all_evidence = []
    for spec in specs:
        evidence = {}
        all_evidence.append(evidence)
        nets = set(spec.get("pair") or [spec.get("net")])
        net = spec.get("referenceNet")
        for obj in snap["lines"]:
            if obj["net"] not in nets:
                continue
            lid = obj["layer"]
            profile = LineString([obj["a"], obj["b"]])
            if not profile.length:
                continue
            refs = spec.get("references", {}).get(str(lid), [])
            for ref in refs:
                if ref not in index:
                    continue
                lo, hi = sorted((by_id[lid], by_id[ref]))
                h = (
                    sum(
                        l["thickness"]
                        for l in ordered[lo + 1 : hi]
                        if l["kind"] == "dielectric"
                    )
                    * scale
                )
                # Uniform-line screening includes one dielectric height on each side.
                # For a pair include the space to the partner within their common span.
                corridor = profile.buffer(obj["widthMm"] / 2 + h, cap_style="flat")
                if spec.get("pair"):
                    ux, uy = (
                        (obj["b"][i] - obj["a"][i]) / profile.length for i in range(2)
                    )
                    for mate in snap["lines"]:
                        if mate["layer"] != lid or mate["net"] not in nets - {
                            obj["net"]
                        }:
                            continue
                        vx, vy = (mate["b"][i] - mate["a"][i] for i in range(2))
                        mlen = math.hypot(vx, vy)
                        if not mlen or abs(ux * vy - uy * vx) > 1e-6 * mlen:
                            continue
                        proj = [
                            (p[0] - obj["a"][0]) * ux + (p[1] - obj["a"][1]) * uy
                            for p in (mate["a"], mate["b"])
                        ]
                        start, end = max(0, min(proj)), min(profile.length, max(proj))
                        if end <= start:
                            continue
                        lateral = (
                            -(mate["a"][0] - obj["a"][0]) * uy
                            + (mate["a"][1] - obj["a"][1]) * ux
                        )
                        # Remote branches are not local coupling partners.
                        if abs(lateral) > 10 * h + max(mate["widthMm"], obj["widthMm"]):
                            continue
                        a, b = profile.interpolate(start), profile.interpolate(end)
                        partner = LineString(
                            [(p.x - uy * lateral, p.y + ux * lateral) for p in (a, b)]
                        )
                        corridor = corridor.union(
                            LineString([a, b])
                            .buffer(obj["widthMm"] / 2 + h, cap_style="flat")
                            .union(
                                partner.buffer(
                                    mate["widthMm"] / 2 + h, cap_style="flat"
                                )
                            )
                            .convex_hull
                        )
                plane = geometry(ref, net)
                row = {"net": net, "layer": ref, "marginMm": h, "continuous": None}
                if not geometry(lid, None).buffer(0.002).covers(profile):
                    row["reason"] = "编辑器走线与信号层 Gerber 铜图未对齐"
                elif not plane.covers(corridor):
                    missing = corridor.difference(geometry(ref, None))
                    if not missing.is_empty:
                        row.update(continuous=False, reason="参考层投影范围实际缺铜")
                    else:
                        missing = corridor.difference(plane)
                        row["reason"] = "IPC 无法证实整段为指定参考网络"
                    p = missing.representative_point()
                    row["positionMm"] = [p.x, p.y]
                else:
                    row["continuous"] = True
                evidence.setdefault(obj["id"], {})[str(ref)] = row
    return all_evidence, {
        "sha256": hashes,
        "ipcElectricalPoints": dfm["coverage"]["testPoints"],
        "layerOrder": artwork,
        "parserNotes": notes,
    }
