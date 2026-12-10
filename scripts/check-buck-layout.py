"""Check declared buck power paths and thermal vias against native pads and CAM."""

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
PATH_LIMITS = ("maxArmMm", "maxBulkArmMm", "maxHullMm2", "minCorridorWidthMm")
PIN_GROUPS = ("inputPins", "returnPins", "switchPins")


def required_text(row, key):
    value = row[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key}: expected a nonempty string")
    return value


def pin_number(pin):
    if isinstance(pin, bool) or not isinstance(pin, (str, int)) or not str(pin).strip():
        raise ValueError("pin identifiers must be nonempty strings or integers")
    return str(pin)


def number(value, key, low=0, high=math.inf, inclusive=False):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < low
        or (not inclusive and value == low)
        or value > high
    ):
        raise ValueError(f"{key}: invalid numeric limit")
    return value


def requested_nets(spec):
    """Validate project bindings before looking up any PCB geometry."""
    ground = required_text(spec, "ground")
    cells = spec.get("cells", [])
    thermal = spec.get("thermalPads", [])
    if not cells and not thermal and "minBottomGroundFraction" not in spec:
        raise ValueError(
            "declare at least one power path, thermal pad or plane-area limit"
        )
    if "minBottomGroundFraction" in spec:
        number(spec["minBottomGroundFraction"], "minBottomGroundFraction", high=1)
    nets, regulators, inductors, pads = {ground}, set(), set(), set()
    for entry in thermal:
        ref, pin = required_text(entry, "ref"), pin_number(entry["pin"])
        if (ref, pin) in pads:
            raise ValueError(f"duplicate thermal pad {ref}.{pin}")
        pads.add((ref, pin))
        nets.add(required_text(entry, "net"))
        for key in ("rows", "columns"):
            if type(entry[key]) is not int or entry[key] < 1:
                raise ValueError(f"{key}: expected a positive integer")
        for key in ("pitchXmm", "pitchYmm", "holeMm", "viaPadMm"):
            number(entry[key], key)
        if entry["holeMm"] >= entry["viaPadMm"]:
            raise ValueError(f"{ref}.{pin}: via land must exceed drill diameter")
    for cell in cells:
        ref = required_text(cell, "regulator")
        coil = required_text(cell, "inductor")
        if ref in regulators or coil in inductors:
            raise ValueError("regulator and inductor bindings must be unique")
        regulators.add(ref)
        inductors.add(coil)
        nets.update(
            required_text(cell, key)
            for key in ("inputNet", "returnNet", "switchNet", "outputNet")
        )
        for key in PIN_GROUPS:
            pin_group = cell[key]
            if not isinstance(pin_group, list) or not pin_group:
                raise ValueError(f"{ref}.{key}: declare at least one pin")
            if len(set(map(pin_number, pin_group))) != len(pin_group):
                raise ValueError(f"{ref}.{key}: repeated pin")
        required_text(cell, "inputCap")
        for key in (
            "capPositivePin",
            "capGroundPin",
            "inductorSwitchPin",
            "inductorOutputPin",
        ):
            pin_number(cell[key])
        if "bulkCap" in cell:
            required_text(cell, "bulkCap")
            pin_number(cell["bulkCapPositivePin"])
            pin_number(cell["bulkCapGroundPin"])
        limits = cell.get("loop", spec.get("loop", {}))
        for key in PATH_LIMITS:
            if key != "maxBulkArmMm" or "bulkCap" in cell:
                number(limits[key], key)
    for rule in spec.get("inductorAxisChecks", []):
        pair = rule["inductors"]
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("inductors: expected a pair")
        a, b = pair
        if a == b or not {a, b} <= inductors:
            raise ValueError("axis check requires two distinct, declared inductors")
        number(rule["targetDeg"], "targetDeg", high=90, inclusive=True)
        number(rule["toleranceDeg"], "toleranceDeg", high=90, inclusive=True)
    return sorted(nets)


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
    issues, arrays, loops, axes = [], [], [], {}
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

    def largest_bottom(net):
        sheet = copper(net, 2)
        return (
            max(sheet.geoms, key=lambda g: g.area)
            if sheet.geom_type == "MultiPolygon"
            else sheet
        )

    fraction = largest_bottom(ground).area / board_area
    if fraction < spec.get("minBottomGroundFraction", 0):
        flag("BOTTOM_PLANE_AREA", ground, actual=fraction)
    for entry in spec.get("thermalPads", []):
        ref, pin, net = entry["ref"], entry["pin"], entry["net"]
        rows, columns = entry["rows"], entry["columns"]
        drill, diameter = entry["holeMm"], entry["viaPadMm"]
        main = largest_bottom(net)
        ep = pad(ref, pin, net)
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
        matched = set()
        for i in range(columns):
            for j in range(rows):
                target = rotate(
                    Point(
                        cx + (i - (columns - 1) / 2) * entry["pitchXmm"],
                        cy + (j - (rows - 1) / 2) * entry["pitchYmm"],
                    ),
                    ep["angleDeg"],
                    origin=(cx, cy),
                )
                near = [v for v in holes if target.distance(Point(xy(v))) <= 0.02]
                if len(near) != 1 or near[0]["id"] in matched:
                    flag("GRID_POSITION", ref, list(target.coords[0]), hits=len(near))
                    continue
                v = near[0]
                matched.add(v["id"])
                point = Point(xy(v))
                rings = [
                    d
                    for d in barrels
                    if point.distance(Point(d[:2])) <= 0.004
                    and abs(d[2] - drill) <= 0.004
                    and d[3] == net
                    and d[4]
                ]
                if (
                    v["net"] != net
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
                    flag(
                        "NO_GROUND_BARREL_TO_PLANE"
                        if net == ground
                        else "NO_BARREL_TO_PLANE",
                        ref,
                        xy(v),
                        via=v["id"],
                    )
                else:
                    verified += 1
        if len(holes) != rows * columns:
            flag(
                "GRID_COUNT", ref, [cx, cy], actual=len(holes), expected=rows * columns
            )
        arrays.append(
            dict(
                ref=ref,
                pin=pin,
                centerMm=[cx, cy],
                net=net,
                rows=rows,
                columns=columns,
                nativeVias=len(holes),
                verifiedBarrels=verified,
            )
        )

    for cell in spec.get("cells", []):
        ref, cap, coil = cell["regulator"], cell["inputCap"], cell["inductor"]
        limits = cell.get("loop", spec.get("loop", {}))
        input_net, return_net = cell["inputNet"], cell["returnNet"]
        power = [pad(ref, i, input_net) for i in cell["inputPins"]]
        ret = [pad(ref, i, return_net) for i in cell["returnPins"]]
        sw = [pad(ref, i, cell["switchNet"]) for i in cell["switchPins"]]
        plus = pad(cap, cell["capPositivePin"], input_net)
        minus = pad(cap, cell["capGroundPin"], return_net)
        swpad = pad(coil, cell["inductorSwitchPin"], cell["switchNet"])
        outpad = pad(coil, cell["inductorOutputPin"], cell["outputNet"])
        dx, dy = outpad["x"] - swpad["x"], outpad["y"] - swpad["y"]
        if math.hypot(dx, dy) < 0.1:
            raise ValueError(f"{coil}: degenerate terminal axis")
        axes[coil] = math.degrees(math.atan2(dy, dx)) % 180
        paths, hot_points = [], []
        branches = [(plus, power, "PVIN"), (minus, ret, "PGND"), (swpad, sw, "SW")]
        bulk = cell.get("bulkCap")
        if bulk:
            bulk_plus = pad(bulk, cell["bulkCapPositivePin"], input_net)
            bulk_minus = pad(bulk, cell["bulkCapGroundPin"], return_net)
            branches.extend(
                [(bulk_plus, power, "BULK_PVIN"), (bulk_minus, ret, "BULK_PGND")]
            )
        for target, pins, branch in branches:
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
            if sum(p["branch"] in ("PVIN", "PGND") for p in paths)
            == len(power) + len(ret)
            else None
        )
        if area is not None and area > limits["maxHullMm2"]:
            flag("HOT_LOOP_ENVELOPE", ref, xy(plus), areaMm2=area)
        loops.append(
            dict(
                regulator=ref,
                inputCap=cap,
                bulkCap=bulk,
                inductor=coil,
                hullMm2=area,
                topCopperPaths=paths,
            )
        )
    angle_checks = []
    for rule in spec.get("inductorAxisChecks", []):
        a, b = rule["inductors"]
        difference = abs(axes[a] - axes[b])
        angle = min(difference, 180 - difference)
        error = abs(angle - rule["targetDeg"])
        angle_checks.append(dict(**rule, actualDeg=angle, errorDeg=error))
        if error > rule["toleranceDeg"]:
            flag(
                "INDUCTOR_AXES",
                f"{a},{b}",
                actualDeg=angle,
                targetDeg=rule["targetDeg"],
                errorDeg=error,
            )
    return dict(
        findings=issues,
        thermalArrays=arrays,
        cells=loops,
        inductorTerminalAxesDeg=list(axes.values()),
        inductorAxisChecks=angle_checks,
        largestBottomGroundFraction=fraction,
    )


def assess_snapshot(spec, snap, report):
    """Validate already acquired CAM and pads without reopening the editor."""
    nets = requested_nets(spec)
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
        nets = requested_nets(spec)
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
