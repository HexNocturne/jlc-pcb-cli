"""Independent CAM preflight for LCEDA through-hole FR-4 output (RS-274X, Excellon, IPC-D-356A)."""

import argparse
import hashlib
import json
import html
import math
import re
import warnings
import zipfile
from bisect import bisect_right
from collections import defaultdict
from pathlib import Path

from gerbonara import ExcellonFile, GerberFile
from gerbonara import graphic_primitives as gp
from gerbonara.ipc356 import Netlist
from gerbonara.utils import MM
from shapely import make_valid
from shapely.geometry import GeometryCollection, LineString, Point, Polygon
from shapely.ops import nearest_points, polygonize_full, unary_union
from shapely.strtree import STRtree

# Chord tolerance in mm for CAM arcs. IPC test coordinates may be rounded.
CHORD = 0.0005
IPC_TOL = 0.003


def arc(a, b, center, clockwise):
    dx, dy = a[0] - center[0], a[1] - center[1]
    radius = math.hypot(dx, dy)
    if not radius:
        raise ValueError("zero radius arc")
    start = math.atan2(dy, dx)
    span = (math.atan2(b[1] - center[1], b[0] - center[0]) - start) % (2 * math.pi)
    if clockwise:
        span = span - 2 * math.pi
    if math.dist(a, b) < 1e-8:
        span = (-1 if clockwise else 1) * 2 * math.pi
    n = max(1, math.ceil(abs(span) / (2 * math.acos(max(-1, 1 - CHORD / radius)))))
    return (
        [a]
        + [
            (
                center[0] + radius * math.cos(start + span * i / n),
                center[1] + radius * math.sin(start + span * i / n),
            )
            for i in range(1, n)
        ]
        + [b]
    )


def centerline(p):
    a, b = (p.x1, p.y1), (p.x2, p.y2)
    pts = (
        arc(a, b, (p.x1 + p.cx, p.y1 + p.cy), p.clockwise)
        if isinstance(p, gp.Arc)
        else [a, b]
    )
    return LineString(pts)


def image(p):
    if isinstance(p, gp.Circle):
        return Point(p.x, p.y).buffer(p.r, quad_segs=64)
    if isinstance(p, (gp.Line, gp.Arc)):
        return centerline(p).buffer(p.width / 2, quad_segs=64)
    if isinstance(p, gp.Rectangle):
        p = p.to_arc_poly()
    if isinstance(p, gp.ArcPoly):
        points = []
        for a, b, curve in p.segments:
            points.extend(
                arc(a, b, (a[0] + curve[1][0], a[1] + curve[1][1]), curve[0])[:-1]
                if curve
                else [a]
            )
        poly = Polygon(points)
        if not poly.is_valid:
            # RS-274X keyhole contours retrace a cut-in to express an interior void.
            # GEOS linework validation polygonizes using even/odd parity; drop cut-in lines.
            poly = unary_union(parts(make_valid(poly)))
        return poly
    raise ValueError("unsupported aperture " + type(p).__name__)


def composed(data):
    result = GeometryCollection()
    pending = []
    dark = True
    for obj in GerberFile.from_string(data).objects:
        for p in obj.to_primitives(unit=MM):
            if p.polarity_dark != dark:
                group = unary_union(pending)
                result = result.union(group) if dark else result.difference(group)
                pending = []
                dark = p.polarity_dark
            pending.append(image(p))
    group = unary_union(pending)
    return result.union(group) if dark else result.difference(group)


def outline(data):
    lines = []
    for o in GerberFile.from_string(data).objects:
        for p in o.to_primitives(unit=MM):
            if not isinstance(p, (gp.Line, gp.Arc)):
                raise ValueError("unsupported outline artwork")
            lines.append(centerline(p))
    polys, cuts, dangles, invalid = polygonize_full(lines)
    if polys.is_empty or any(not g.is_empty for g in (cuts, dangles, invalid)):
        raise ValueError("board outline not closed")
    board = GeometryCollection()
    # Nested loops toggle material; polygonize_full may emit both an annulus and its hole.
    for poly in polys.geoms:
        board = board.symmetric_difference(Polygon(poly.exterior))
    return board


def parts(g):
    return (
        [g]
        if g.geom_type == "Polygon" and not g.is_empty
        else [p for sub in getattr(g, "geoms", []) for p in parts(sub)]
    )


def run(
    gerber,
    ipc,
    reference=None,
    expected_layers=None,
    preview_dir=None,
    inspect_copper=None,
    inspect_barrel=None,
    inspect_geometry=None,
):
    issues = []
    limitations = []
    inventory = {}
    probes = []
    holes = []
    hole_data = {}

    def issue(code, **fields):
        issues.append({"code": code, **fields})

    def pos(p):
        return [round(p.x, 5), round(p.y, 5)]

    with zipfile.ZipFile(gerber) as archive:
        for name in archive.namelist():
            p = Path(name)
            ext = p.suffix.lower()
            if p.name and ext in inventory and ext not in {".drl", ".txt", ".json"}:
                raise ValueError("ambiguous layer extension " + ext)
            if ext in {
                ".gtl",
                ".gbl",
                ".gko",
                ".gts",
                ".gbs",
                ".gto",
                ".gbo",
            } or re.fullmatch(r"\.g[0-9]+", ext):
                inventory[ext] = archive.read(name).decode("utf-8-sig")
            elif ext == ".drl":
                data = archive.read(name).decode("utf-8-sig")
                if re.search(r"blind|buried", name, re.I):
                    raise ValueError("blind/buried drill span requires review")
                plated = "NPTH" not in name.upper() and (
                    "PTH" in name.upper() or ";TYPE=PLATED" in data.upper()
                )
                if (
                    not plated
                    and "NPTH" not in name.upper()
                    and "NON_PLATED" not in data.upper()
                ):
                    raise ValueError("unknown drill plating " + name)
                drill = ExcellonFile.from_string(data, plated=plated)
                for o in drill.objects:
                    for prim in o.to_primitives(unit=MM):
                        shape = image(prim)
                        holes.append((shape, plated))
                        if plated and inspect_barrel is not None:
                            hole_data[id(shape)] = (
                                (prim.x, prim.y, 2 * prim.r)
                                if isinstance(prim, gp.Circle)
                                else None
                            )
    for k in (".gtl", ".gbl", ".gko"):
        if k not in inventory:
            raise ValueError("missing required layer " + k)
    layers = (
        [".gtl"]
        + sorted(
            [k for k in inventory if re.fullmatch(r"\.g\d+", k)],
            key=lambda x: int(x[2:]),
        )
        + [".gbl"]
    )
    if expected_layers and expected_layers != len(layers):
        issue("STACK_LAYER_COUNT", expected=expected_layers, actual=len(layers))
    board = outline(inventory[".gko"])
    cut = unary_union([h for h, _ in holes])
    if inspect_geometry is not None:
        inspect_geometry(board, cut)
    copper = []
    layer_trees = []
    offsets = []
    for index, k in enumerate(layers):
        artwork = composed(inventory[k])
        for island in parts(artwork):
            distance = island.distance(board.boundary)
            if distance < 0.20 - CHORD or not board.covers(island):
                issue(
                    "EDGE_CLEARANCE",
                    layer=k,
                    actualMm=round(distance, 5),
                    positionMm=pos(nearest_points(island, board.boundary)[0]),
                )
        actual = parts(artwork.intersection(board).difference(cut))
        offsets.append(len(copper))
        copper.extend(actual)
        layer_trees.append(STRtree(actual))
        if index in (0, len(layers) - 1):
            suffix = "t" if index == 0 else "b"
            mask, silk = ".g" + suffix + "s", ".g" + suffix + "o"
            if mask not in inventory:
                limitations.append("缺少阻焊层 " + mask)
            elif silk in inventory:
                overlap = artwork.intersection(composed(inventory[mask])).intersection(
                    composed(inventory[silk])
                )
                for region in parts(overlap):
                    if region.area > CHORD**2:
                        issue(
                            "SILK_ON_EXPOSED_COPPER",
                            layer=silk,
                            positionMm=pos(region.representative_point()),
                        )
    parent = list(range(len(copper)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def touched(g, indices):
        return [
            offsets[i] + int(j)
            for i in indices
            for j in layer_trees[i].query(g, predicate="intersects")
        ]

    plated_holes = []
    for hole, plated in holes:
        if plated:
            # Barrel contacts copper along its wall only (inner antipads stay isolated).
            ids = touched(hole.boundary.buffer(0.00001), range(len(layers)))
            for i in ids[1:]:
                parent[root(i)] = root(ids[0])
            plated_holes.append((hole, ids))
    hole_tree = STRtree([h for h, _ in plated_holes])
    records = Netlist.from_string(
        Path(ipc).read_text(encoding="utf-8-sig"), filename=ipc
    ).test_records
    if not records:
        raise ValueError("empty IPC test record set")
    by_net = defaultdict(dict)
    by_island = defaultdict(dict)
    npth = [h for h, plated in holes if not plated]
    npth_tree = STRtree(npth)
    mechanical_records = 0
    for r in records:
        if r.x is None or r.y is None:
            raise ValueError("IPC missing position")
        p = Point(MM(r.x, r.unit), MM(r.y, r.unit))
        probe = {
            "ref": r.ref_des,
            "pin": str(getattr(r, "pin", None) or r.pin_num or ""),
            "net": r.net_name,
            "positionMm": pos(p),
            "access": r.access_layer,
        }
        if r.pad_type.name == "NONPLATED_HOLE":
            mechanical_records += 1
            matches = npth_tree.query(p.buffer(IPC_TOL), predicate="intersects")
            if not len(matches):
                issue("MISSING_NPTH", **probe)
            continue
        probes.append(probe)
        if (r.is_plated and r.hole_dia) or r.is_via:
            hs = hole_tree.query(p.buffer(IPC_TOL), predicate="intersects")
            ids = [i for h in hs for i in plated_holes[h][1]]
        else:
            side = r.access_layer
            if side is None or side == 0:
                indices = range(len(layers))
            elif 1 <= side <= len(layers):
                indices = [side - 1]
            else:
                raise ValueError("unrecognized IPC access layer " + str(side))
            ids = touched(p.buffer(IPC_TOL), indices)
        roots = {root(i) for i in ids}
        if not roots:
            issue("MISSING_CONTACT", **probe)
            continue
        if len(roots) > 1:
            issue("AMBIGUOUS_CONTACT", **probe)
            continue
        net = r.net_name or (
            "NC:" + str(r.ref_des) + ":" + probe["pin"] + ":" + str(pos(p))
        )
        group = roots.pop()
        by_net[net][group] = probe
        by_island[group][net] = probe
    # Provide the same post-drill geometry and IPC-derived net identities to the SI check.
    if inspect_copper is not None:
        for n, layer in enumerate(layers):
            end = offsets[n + 1] if n + 1 < len(layers) else len(copper)
            inspect_copper(
                layer,
                [
                    (copper[i], tuple(by_island[root(i)]))
                    for i in range(offsets[n], end)
                ],
            )
    if inspect_barrel is not None:
        for hole, ids in plated_holes:
            contact_layers = sorted({bisect_right(offsets, i) - 1 for i in ids})
            labels = tuple(by_island[root(ids[0])]) if ids else ()
            inspect_barrel(
                hole, hole_data[id(hole)], [layers[i] for i in contact_layers], labels
            )
    # Report both disconnected test pads and a copper-boundary gap candidate.
    # Adjacent geometry is only a candidate; a branched net can have several breaks.
    by_root = defaultdict(list)
    for index, geom in enumerate(copper):
        by_root[root(index)].append(index)

    def candidate(groups):
        best = None
        for n, g1 in enumerate(groups):
            for g2 in list(groups)[n + 1 :]:
                for i in by_root[g1]:
                    for j in by_root[g2]:
                        layer = next(
                            k for k in reversed(range(len(layers))) if offsets[k] <= i
                        )
                        if j < offsets[layer] or (
                            layer + 1 < len(layers) and j >= offsets[layer + 1]
                        ):
                            continue
                        a, b = nearest_points(copper[i], copper[j])
                        dist = a.distance(b)
                        if best is None or dist < best[0]:
                            best = (dist, a, b, layer)
        if best:
            dist, a, b, layer = best
            return {
                "gapMm": round(dist, 5),
                "positionMm": pos(Point((a.x + b.x) / 2, (a.y + b.y) / 2)),
                "copperEdgesMm": [pos(a), pos(b)],
                "layer": layers[layer],
            }

    for net, groups in by_net.items():
        if len(groups) > 1:
            locations = list(groups.values())
            c = candidate(groups)
            issue(
                "OPEN",
                net=net,
                disconnected=locations,
                nearestGapCandidate=c,
                positionMm=c["positionMm"] if c else locations[-1]["positionMm"],
            )
    for nets in by_island.values():
        if len(nets) > 1:
            issue("SHORT", nets=list(nets), contacts=list(nets.values()))
    if reference is not None and (
        not isinstance(reference, dict)
        or not isinstance(reference.get("connectors"), list)
        or not reference["connectors"]
    ):
        raise ValueError("independent connector drawing has no connectors")
    for ref in (reference or {}).get("connectors", []):
        pins = ref["pins"]
        side = (
            1
            if ref["side"] == "top"
            else len(layers)
            if ref["side"] == "bottom"
            else None
        )
        if not side or len(pins) < 2 or len(set(pins)) != len(pins):
            raise ValueError("invalid independent footprint reference")
        ordered = []
        for pin in pins:
            found = [
                r for r in probes if r["ref"] == ref["ref"] and r["pin"] == str(pin)
            ]
            if len(found) != 1:
                issue("FPC_PIN_MAPPING", ref=ref["ref"], pin=pin)
                break
            if found[0]["access"] != side:
                issue("FPC_SIDE", contact=found[0], expected=side)
            ordered.append(found[0]["positionMm"])
        if len(ordered) != len(pins):
            continue
        dx, dy = ref["pin1ToLast"]
        norm = math.hypot(dx, dy)
        tolerance_deg = ref.get("toleranceDeg", 5)
        if not math.isfinite(norm) or not norm or not 0 <= tolerance_deg < 90:
            raise ValueError("invalid footprint direction or tolerance")
        for a, b in zip(ordered, ordered[1:]):
            vx, vy = b[0] - a[0], b[1] - a[1]
            dist = math.hypot(vx, vy)
            if not dist or (dx * vx + dy * vy) / (norm * dist) < math.cos(
                math.radians(tolerance_deg)
            ):
                issue("FPC_MIRROR", ref=ref["ref"], pins=pins, positionsMm=ordered)
                break
    if preview_dir:
        from shapely.geometry import box

        preview_dir.mkdir(exist_ok=False, parents=True)
        for i, f in enumerate(issues):
            xy = f.get("positionMm") or next(iter(f.get("positionsMm", [])), None)
            if xy is None and f.get("contacts"):
                xy = f["contacts"][0]["positionMm"]
            if not xy:
                continue
            x, y = xy
            radius = max(
                1.25, (f.get("nearestGapCandidate") or {}).get("gapMm", 0) * 0.75
            )
            window = box(x - radius, y - radius, x + radius, y + radius)
            items = []
            for n, tree in enumerate(layer_trees):
                color = ["#b85132", "#236aa3", "#518b5e", "#9d71b4"][n % 4]
                for j in tree.query(window, predicate="intersects"):
                    trimmed = copper[offsets[n] + j].intersection(window)
                    if not trimmed.is_empty:
                        items.append(trimmed.svg(fill_color=color, scale_factor=0.015))
            label = html.escape(f["code"] + " " + str(f.get("net", f.get("ref", ""))))
            filename = f"{i + 1:04d}-{f['code']}.svg"
            svg = (
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{x - radius} {-y - radius} {2 * radius} {2 * radius}">'
                f'<title>{label}</title><g transform="scale(1,-1)">'
                + "".join(items)
                + f'<circle cx="{x}" cy="{y}" r="0.10" fill="none" stroke="red" stroke-width=".025"/></g></svg>'
            )
            (preview_dir / filename).write_text(svg, encoding="utf-8")
            f["preview"] = filename
    return {
        "status": "issues" if issues else "partial" if limitations else "passed",
        "issues": issues,
        "limitations": limitations,
        "coverage": {
            "orderedCopperLayers": layers,
            "testPoints": len(probes),
            "ipcMechanicalHoles": mechanical_records,
            "drillShapes": len(holes),
            "testedNets": len(by_net),
            "copperIslands": len(copper),
        },
        "inputsSha256": {
            str(p): hashlib.sha256(Path(p).read_bytes()).hexdigest()
            for p in (gerber, ipc)
        },
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    for k in ("gerber", "ipc", "out"):
        ap.add_argument("--" + k, type=Path, required=True)
    ap.add_argument("--preview-dir", type=Path)
    ap.add_argument("--fpc", type=Path)
    ap.add_argument("--layers", type=int, choices=(2, 4, 6))
    args = ap.parse_args()
    try:
        with warnings.catch_warnings(record=True) as captured:
            warnings.simplefilter("always")
            report = run(
                args.gerber,
                args.ipc,
                json.loads(args.fpc.read_text()) if args.fpc else None,
                args.layers,
                args.preview_dir,
            )
            parser_notes = sorted(
                {
                    str(w.message)
                    for w in captured
                    if "Deprecation" not in w.category.__name__
                }
            )
            if parser_notes:
                report["parserNotes"] = parser_notes
                unknown = [
                    note
                    for note in parser_notes
                    if not re.fullmatch(
                        r'.* "G90": G90 header statement found after end of header',
                        note,
                    )
                ]
                if unknown and report["status"] == "passed":
                    report["status"] = "partial"
    except Exception as exc:
        report = {"status": "incomplete", "error": str(exc), "issues": []}
    with args.out.open("x", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(report["status"], len(report["issues"]), report.get("error", ""))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
