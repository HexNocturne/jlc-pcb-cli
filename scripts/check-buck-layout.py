"""Check a dual-buck layout against native pads, actual CAM copper and plated holes."""

import argparse
import heapq
import json
import math
import runpy
from pathlib import Path

from shapely.affinity import rotate
from shapely.geometry import LineString, MultiPoint, Point, box
from shapely.ops import unary_union
from shapely.prepared import prep

HERE = Path(__file__).resolve().parent
MIL = 0.0254


def xy(row):
    return row["x"], row["y"]


def copper_path(copper, start, end, max_length, width):
    """Return one bounded, same-layer path whose swept width fits the actual copper."""
    area = prep(
        copper.intersection(Point(start).buffer(max_length + width)).buffer(-width / 2)
    )
    if math.dist(start, end) > max_length or not area.covers(Point(start)):
        return None
    grid = 0.10
    queue = [(math.dist(start, end), 0.0, (0, 0))]
    best = {(0, 0): 0.0}
    parent = {}

    def pos(node):
        return (start[0] + grid * node[0], start[1] + grid * node[1])

    while queue:
        _, length, node = heapq.heappop(queue)
        if length != best[node]:
            continue
        a = pos(node)
        if length + math.dist(a, end) <= max_length and area.covers(
            LineString([a, end])
        ):
            path = [end, a]
            while node in parent:
                node = parent[node]
                path.append(pos(node))
            return path[::-1]
        for dx, dy in (
            (1, 0),
            (-1, 0),
            (0, 1),
            (0, -1),
            (1, 1),
            (-1, -1),
            (-1, 1),
            (1, -1),
        ):
            nxt = (node[0] + dx, node[1] + dy)
            b = pos(nxt)
            travelled = length + math.dist(a, b)
            estimate = travelled + math.dist(b, end)
            if estimate > max_length or travelled >= best.get(nxt, math.inf):
                continue
            if area.covers(LineString([a, b])):
                parent[nxt], best[nxt] = node, travelled
                heapq.heappush(queue, (estimate, travelled, nxt))
    return None


def contact_path(copper, start_pad, end_pad, length, width):
    """Choose copper contacts inside each pad, including via-in-pad terminals."""

    def contacts(p):
        center = xy(p)
        shape, w, h, *_ = p["shapeMil"]
        if shape not in ("RECT", "OVAL", "ELLIPSE"):
            raise ValueError(f"unsupported terminal shape {shape}")
        # This disk fits within rectangles (including rounded corners), ovals and circles.
        radius = min(w, h) * MIL / 2 - width / 2 - 0.005
        if radius <= 0:
            return []
        land_extent = max(w, h) * MIL / 2
        safe = prep(
            copper.intersection(Point(center).buffer(land_extent + width + 0.1)).buffer(
                -width / 2
            )
        )
        points = [center]
        for factor in (0.55, 0.95):
            for i in range(8):
                angle = i * math.pi / 4
                points.append(
                    (
                        center[0] + radius * factor * math.cos(angle),
                        center[1] + radius * factor * math.sin(angle),
                    )
                )
        # Narrow rectangular IC lands can carry the valid return corridor at a
        # heel or toe well outside the central inscribed circle.
        if shape == "RECT":
            long_axis = math.radians(p["angleDeg"] + (90 if h > w else 0))
            span = land_extent - width / 2 - 0.005
            for factor in (-0.8, -0.4, 0.4, 0.8):
                points.append(
                    (
                        center[0] + span * factor * math.cos(long_axis),
                        center[1] + span * factor * math.sin(long_axis),
                    )
                )
        return [a for a in points if safe.covers(Point(a))]

    # Prefer pad centers; if drilled, try physical annular contact points.
    a, b = xy(start_pad), xy(end_pad)
    if copper_path_result := copper_path(copper, a, b, length, width):
        return copper_path_result
    candidates = sorted(
        (math.dist(i, j), i, j) for i in contacts(start_pad) for j in contacts(end_pad)
    )
    for d, i, j in candidates:
        if d > length:
            break
        path = copper_path(copper, i, j, length, width)
        if path:
            return path
    return None


def assess(spec, snap, planes, barrels, board_area):
    issues, arrays, loops, axes = [], [], [], []
    ground = spec["ground"]
    lookup = {}
    for p in snap["pads"]:
        lookup.setdefault((p["ref"], str(p["pin"])), []).append(p)

    def pad(ref, pin, net):
        candidates = lookup.get((ref, str(pin)), [])
        if (
            len(candidates) != 1
            or candidates[0]["net"] != net
            or candidates[0]["layer"] != 1
        ):
            raise ValueError(
                f"unresolved top pad or wrong net {ref}.{pin}: expected {net}"
            )
        return candidates[0]

    def flag(code, ref, at=None, **details):
        issues.append(dict(code=code, ref=ref, atMm=at, **details))

    def copper(net, layer):
        return planes.get((net, layer), MultiPoint([]))

    bottom = copper(ground, 2)
    islands = list(bottom.geoms) if bottom.geom_type == "MultiPolygon" else [bottom]
    main = max(islands, key=lambda s: s.area)
    fraction = main.area / board_area
    if fraction < spec["minBottomGroundFraction"]:
        flag("BOTTOM_PLANE_AREA", ground, actual=fraction)
    drill, diameter, pitch = (spec[k] for k in ("holeMm", "viaPadMm", "pitchMm"))
    for ref, pin in spec["thermalPads"]:
        ep = pad(ref, pin, ground)
        cx, cy = xy(ep)
        shape, w, h, *_ = ep["shapeMil"]
        if shape != "RECT":
            raise ValueError(f"{ref}.{pin}: expected rectangular thermal land")
        land = rotate(
            box(cx - w * MIL / 2, cy - h * MIL / 2, cx + w * MIL / 2, cy + h * MIL / 2),
            ep["angleDeg"],
            origin=(cx, cy),
        )
        holes = [v for v in snap["vias"] if land.covers(Point(xy(v)))]
        verified = 0
        for i in range(4):
            for j in range(4):
                target = rotate(
                    Point(cx + (i - 1.5) * pitch, cy + (j - 1.5) * pitch),
                    ep["angleDeg"],
                    origin=(cx, cy),
                )
                near = [v for v in holes if target.distance(Point(xy(v))) <= 0.02]
                if len(near) != 1:
                    flag("GRID_POSITION", ref, list(target.coords[0]), hits=len(near))
                    continue
                v = near[0]
                point = Point(xy(v))
                rings = [
                    d
                    for d in barrels
                    if point.distance(Point(d[:2])) <= 0.004
                    and abs(d[2] - drill) <= 0.004
                    and d[3] == ground
                    and d[4]
                ]
                if (
                    v["net"] != ground
                    or v["viaType"] not in (0, 2)
                    or abs(v["holeMm"] - drill) > 0.004
                    or abs(v["diameterMm"] - diameter) > 0.004
                    or not land.buffer(0.002).covers(point.buffer(v["diameterMm"] / 2))
                ):
                    flag("VIA_LAND_OR_SIZE", ref, xy(v), via=v["id"])
                elif (
                    len(set(rings)) != 1
                    or main.is_empty
                    or main.distance(point) > drill / 2 + 0.004
                ):
                    flag("NO_GROUND_BARREL_TO_PLANE", ref, xy(v), via=v["id"])
                else:
                    verified += 1
        if len(holes) != 16:
            flag("GRID_COUNT", ref, [cx, cy], actual=len(holes))
        arrays.append(
            dict(
                ref=ref,
                pin=pin,
                centerMm=[cx, cy],
                nativeVias=len(holes),
                verifiedBarrels=verified,
            )
        )

    for cell in spec["cells"]:
        ref, cap, coil = cell["regulator"], cell["inputCap"], cell["inductor"]
        limits = spec["loop"]
        # TPS62130A RGT pin functions; both PVIN and PGND pins must be connected locally.
        power = [pad(ref, i, cell["inputNet"]) for i in (11, 12)]
        ret = [pad(ref, i, ground) for i in (15, 16)]
        sw = [pad(ref, i, cell["switchNet"]) for i in (1, 2, 3)]
        plus = pad(cap, cell["capPositivePin"], cell["inputNet"])
        minus = pad(cap, cell["capGroundPin"], ground)
        bulk_plus = pad(cell["bulkCap"], cell["capPositivePin"], cell["inputNet"])
        bulk_minus = pad(cell["bulkCap"], cell["capGroundPin"], ground)
        swpad = pad(coil, cell["inductorSwitchPin"], cell["switchNet"])
        outpad = pad(coil, cell["inductorOutputPin"], cell["outputNet"])
        dx, dy = outpad["x"] - swpad["x"], outpad["y"] - swpad["y"]
        if math.hypot(dx, dy) < 0.1:
            raise ValueError(f"{coil}: degenerate terminal axis")
        axes.append(math.degrees(math.atan2(dy, dx)) % 180)
        paths, hot_points = [], []
        for target, pins, branch in [
            (plus, power, "PVIN"),
            (minus, ret, "PGND"),
            (swpad, sw, "SW"),
            (bulk_plus, power, "BULK_PVIN"),
            (bulk_minus, ret, "BULK_PGND"),
        ]:
            for p in pins:
                path = contact_path(
                    copper(p["net"], 1),
                    target,
                    p,
                    limits["maxBulkArmMm"]
                    if branch.startswith("BULK")
                    else limits["maxArmMm"],
                    limits["minCorridorWidthMm"],
                )
                if path is None:
                    flag(
                        "NO_LOCAL_COPPER_PATH",
                        ref,
                        xy(p),
                        branch=branch,
                        pin=p["pin"],
                        to=target["ref"],
                    )
                else:
                    paths.append(
                        dict(
                            branch=branch,
                            pin=p["pin"],
                            pointsMm=path,
                            lengthMm=LineString(path).length,
                        )
                    )
                    if branch in ("PVIN", "PGND"):
                        hot_points.extend(path)
        area = (
            MultiPoint(hot_points).convex_hull.area
            if sum(p["branch"] in ("PVIN", "PGND") for p in paths) == 4
            else None
        )
        if area is not None and area > limits["maxHullMm2"]:
            flag("HOT_LOOP_ENVELOPE", ref, xy(plus), areaMm2=area)
        loops.append(
            dict(
                regulator=ref,
                inputCap=cap,
                bulkCap=cell["bulkCap"],
                inductor=coil,
                hullMm2=area,
                topCopperPaths=paths,
            )
        )
    if len(axes) != 2:
        raise ValueError("expected two buck cells")
    error = abs(90 - abs(axes[0] - axes[1]))
    if error > spec["orthogonalityToleranceDeg"]:
        flag(
            "INDUCTOR_AXES",
            ",".join(c["inductor"] for c in spec["cells"]),
            orthogonalityErrorDeg=error,
        )
    return dict(
        findings=issues,
        thermalArrays=arrays,
        cells=loops,
        inductorTerminalAxesDeg=axes,
        orthogonalityErrorDeg=error,
        largestBottomGroundFraction=fraction,
    )


def assess_snapshot(spec, snap, report):
    """Validate already acquired CAM and pads without reopening the editor."""
    nets = {spec["ground"]}
    for cell in spec["cells"]:
        nets.update(cell[k] for k in ("inputNet", "switchNet", "outputNet"))
    report["documentUuid"] = snap["documentUuid"]
    if not snap["cam"]:
        raise ValueError(snap.get("camError") or "missing CAM")
    layer_count = sum(x["kind"] == "copper" for x in snap["stack"]["layers"])
    exts = [".gtl", *[f".g{i}" for i in range(1, layer_count - 1)], ".gbl"]
    planes, barrels, geometry = {}, [], {}

    def collect(ext, islands):
        if ext in (".gtl", ".gbl"):
            layer = 1 if ext == ".gtl" else 2
            for net in nets:
                planes[net, layer] = unary_union(
                    [g for g, labels in islands if labels == (net,)]
                )

    def barrel(shape, circle, contacts, labels):
        if circle and len(labels) == 1:
            barrels.append(
                (*circle, labels[0], ".gtl" in contacts and ".gbl" in contacts)
            )

    def boundary(board, drills):
        geometry["area"] = board.area

    dfm, hashes, notes = runpy.run_path(str(HERE / "integrity-reference.py"))[
        "read_cam"
    ](snap["cam"], exts, collect, barrel, boundary)
    report.update(
        boardAreaMm2=geometry["area"],
        sourceSha256=hashes,
        camParserNotes=notes,
        camIssueCount=len(dfm["issues"]),
        camConnectivity=[
            v
            for v in dfm["issues"]
            if v["code"] in ("OPEN", "SHORT", "AMBIGUOUS_CONTACT", "MISSING_CONTACT")
        ],
    )
    report.update(assess(spec, snap, planes, barrels, geometry["area"]))
    report["status"] = "issues" if report["findings"] else "passed"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("cli", "session", "spec", "out"):
        parser.add_argument("--" + arg, required=True)
    args = parser.parse_args()
    report = {"status": "incomplete"}
    try:
        spec = json.loads(Path(args.spec).read_text())
        if not spec["thermalPads"] or len(set(map(tuple, spec["thermalPads"]))) != len(
            spec["thermalPads"]
        ):
            raise ValueError("thermal pad list empty or duplicated")
        positive_limits = [
            spec[k]
            for k in ("pitchMm", "holeMm", "viaPadMm", "minBottomGroundFraction")
        ]
        positive_limits.extend(
            spec["loop"][k]
            for k in ("maxArmMm", "maxBulkArmMm", "maxHullMm2", "minCorridorWidthMm")
        )
        if any(not math.isfinite(n) or n <= 0 for n in positive_limits):
            raise ValueError("expected finite positive dimensional limits")
        if (
            not 0 <= spec["orthogonalityToleranceDeg"] < 90
            or spec["minBottomGroundFraction"] > 1
        ):
            raise ValueError("invalid angle tolerance or board-area fraction")
        if len(spec["cells"]) != 2 or len({c["regulator"] for c in spec["cells"]}) != 2:
            raise ValueError("two distinct regulator cells required")
        nets = {spec["ground"]}
        for c in spec["cells"]:
            nets.update(c[k] for k in ("inputNet", "switchNet", "outputNet"))
        invoke = runpy.run_path(str(HERE / "repair-pcb.py"))["invoke"]
        reader = (HERE / "read-integrity.js").read_text()
        arguments = dict(
            nets=sorted(nets), powerNets=sorted(nets), needCam=True, powerLayout=True
        )
        # First manufacturing export may normalize pinSwapInfo keys and PAD_NET tickets.
        # Discard that entire acquisition. The second must be stable in its own right.
        try:
            snap = invoke(args, reader, arguments)
        except RuntimeError as exc:
            if "采集期间 PCB 已改变" not in str(exc):
                raise
            snap = invoke(args, reader, arguments)
            report["discardedUnstableAcquisition"] = True
        assess_snapshot(spec, snap, report)
    except (KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
        report["error"] = str(exc)
    Path(args.out).write_text(
        json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    )
    print(report["status"], report.get("error", ""))
    return {"passed": 0, "issues": 1, "incomplete": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
