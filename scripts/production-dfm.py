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
from collections import Counter, defaultdict
from pathlib import Path

from gerbonara import ExcellonFile, GerberFile
from gerbonara import graphic_primitives as gp
from gerbonara.ipc356 import Netlist
from gerbonara.utils import MM
from shapely.affinity import rotate, scale
from shapely import make_valid
from shapely.geometry import GeometryCollection, LineString, Point, Polygon
from shapely.ops import nearest_points, polygonize_full, unary_union
from shapely.strtree import STRtree

# Chord tolerance in mm for CAM arcs. IPC test coordinates may be rounded.
CHORD = 0.0005
IPC_TOL = 0.003
ROUNDING_EPS_MM = 1e-9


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


def parse_drill(data, plated):
    """Expand LCEDA's explicit start/end G85 slots for the Gerbonara parser.

    G00/M15/G01/M16 describes a single tool-width sweep. Return to drill
    mode for any subsequent round hits and retain the original coordinate units.
    """
    if "G85" in data:
        coordinate = r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
        xy = rf"X{coordinate}Y{coordinate}"
        slot = re.compile(rf"({xy})G85({xy})")
        absolute = False
        lines = []
        for original in data.splitlines():
            line = original.strip()
            if line in ("G90", "ICI,OFF"):
                absolute = True
            elif line in ("G91", "ICI,ON"):
                absolute = False
            if "G85" in line and not line.startswith(";"):
                match = slot.fullmatch(line)
                if not absolute or not match:
                    raise ValueError(
                        "unsupported G85 slot coordinate mode or syntax: " + line
                    )
                start, end = match.groups()
                lines.extend(["G00" + start, "M15", "G01" + end, "M16", "G05"])
            else:
                lines.append(original)
        data = "\n".join(lines) + "\n"
    return ExcellonFile.from_string(data, plated=plated)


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


def via_drill_checks(records, circles, drill_names, min_gap, issue):
    """Cross-check round via hits in LCEDA's Excellon and IPC exports (mm)."""
    if not math.isfinite(min_gap) or min_gap < 0:
        raise ValueError("via gap must be finite and nonnegative")

    hit_keys = sorted(circles)
    inconsistent = {}
    hits = []
    declared = set()
    for x, y, diameter, plated in hit_keys:
        files = circles[x, y, diameter, plated]
        index = len(hits)
        hits.append(
            dict(
                centerMm=[x, y], diameterMm=diameter, plated=plated, files=sorted(files)
            )
        )
        for filename in files:
            if Path(filename).stem.lower().endswith("_via"):
                declared.add(index)
                # The matching LCEDA Through.DRL includes its Through_Via subset.
                aggregate = re.sub(r"_via(?=\.drl$)", "", filename, flags=re.I)
                if aggregate.lower() in drill_names and aggregate.lower() not in {
                    f.lower() for f in files
                }:
                    inconsistent[index] = drill_names[aggregate.lower()]

    centers = [Point(h["centerMm"]) for h in hits]
    tree = STRtree(centers)
    via_records = [r for r in records if r.is_via]
    matched = defaultdict(list)
    verified = set()
    for record in via_records:
        if record.x is None or record.y is None:
            raise ValueError("IPC via missing position")
        xy = [MM(record.x, record.unit), MM(record.y, record.unit)]
        p = Point(xy)
        diameter = (
            MM(record.hole_dia, record.unit) if record.hole_dia is not None else None
        )
        evidence = dict(
            net=record.net_name,
            positionMm=[round(n, 6) for n in xy],
            ipcDiameterMm=diameter,
        )
        near = sorted(
            map(
                int,
                tree.query(p, predicate="dwithin", distance=IPC_TOL + ROUNDING_EPS_MM),
            )
        )
        if not near:
            nearest = tree.nearest(p)
            if nearest is not None:
                evidence.update(
                    nearestDrill=hits[nearest],
                    centerOffsetMm=round(p.distance(centers[nearest]), 6),
                )
            issue("VIA_DRILL_UNMATCHED", **evidence)
            continue
        for i in near:
            matched[i].append(record)
        if len(near) != 1:
            issue("VIA_DRILL_AMBIGUOUS", drills=[hits[i] for i in near], **evidence)
            continue
        i = near[0]
        hit = hits[i]
        if not hit["plated"] or record.is_plated is not True:
            issue(
                "VIA_DRILL_PLATING", drill=hit, ipcPlated=record.is_plated, **evidence
            )
        elif (
            diameter is None
            or diameter <= 0
            or abs(hit["diameterMm"] - diameter) > IPC_TOL + ROUNDING_EPS_MM
        ):
            issue("VIA_DRILL_DIAMETER", drill=hit, **evidence)
        else:
            verified.add(i)
    for i, filename in inconsistent.items():
        verified.discard(i)
        issue(
            "VIA_DRILL_FILE_CONFLICT",
            positionMm=hits[i]["centerMm"],
            drill=hits[i],
            missingFrom=filename,
            nets=[r.net_name for r in matched.get(i, [])],
        )
    for i in sorted(declared - matched.keys()):
        issue("VIA_IPC_MISSING", positionMm=hits[i]["centerMm"], drill=hits[i])
    for i, labels in matched.items():
        if len(labels) > 1:
            verified.discard(i)
            issue(
                "VIA_IPC_DUPLICATE",
                positionMm=hits[i]["centerMm"],
                drill=hits[i],
                nets=[r.net_name for r in labels],
            )

    # An IPC-labelled round hit or a hit in an explicit via drill file establishes
    # membership. Ordinary component holes are outside this via-to-via rule.
    via_candidates = {i for i in declared | matched.keys() if hits[i]["plated"]}
    centers_count = Counter(key[:2] for key in hit_keys)
    via_ids = sorted(
        i
        for i in via_candidates
        if i not in inconsistent and centers_count[hit_keys[i][:2]] == 1
    )
    via_tree = STRtree([centers[i] for i in via_ids])
    max_radius = max((hits[i]["diameterMm"] / 2 for i in via_ids), default=0)
    for n, i in enumerate(via_ids):
        a = hits[i]
        radius = a["diameterMm"] / 2
        neighbors = via_tree.query(
            centers[i], predicate="dwithin", distance=radius + max_radius + min_gap
        )
        for m in sorted(int(k) for k in neighbors if k > n):
            j = via_ids[m]
            b = hits[j]
            distance = centers[i].distance(centers[j])
            gap = distance - radius - b["diameterMm"] / 2
            if gap + ROUNDING_EPS_MM >= min_gap:
                continue
            direction = [
                (v - u) / distance for u, v in zip(a["centerMm"], b["centerMm"])
            ]
            edge_a = [u + radius * t for u, t in zip(a["centerMm"], direction)]
            edge_b = [
                v - b["diameterMm"] * t / 2 for v, t in zip(b["centerMm"], direction)
            ]
            mid = [(u + v) / 2 for u, v in zip(edge_a, edge_b)]
            issue(
                "VIA_HOLE_GAP",
                positionMm=[round(u, 6) for u in mid],
                actualMm=round(gap, 6),
                requiredMm=min_gap,
                edgePointsMm=[[round(v, 6) for v in edge] for edge in (edge_a, edge_b)],
                drills=[a, b],
                nets=[
                    next((r.net_name for r in matched.get(k, []) if r.net_name), None)
                    for k in (i, j)
                ],
            )
    verified_hits = {id(matched[i][0]): hit_keys[i] for i in verified}
    coverage = dict(
        ipcVias=len(via_records),
        verifiedVias=len(verified),
        spacingHoles=len(via_ids),
        excludedConflictingHits=len(via_candidates) - len(via_ids),
        minRequiredGapMm=min_gap,
        ipcMatchToleranceMm=IPC_TOL,
        uniqueRoundDrills=len(hits),
        viaSubsetHoles=len(declared),
    )
    return coverage, verified_hits


def via_silk_clearance(inventory, inks, records, verified, minimum, issue, limitations):
    """Measure finished legend against verified through-via lands, including tented holes."""
    if not math.isfinite(minimum) or minimum < 0:
        raise ValueError("via silk clearance must be finite and nonnegative")
    report = {"requiredMm": minimum, "sides": {}}
    for copper, silk in ((".gtl", ".gto"), (".gbl", ".gbo")):
        rows = []
        side = report["sides"][silk] = {
            "checked": 0, "landContacts": 0, "drillContacts": 0, "belowGap": 0,
            "minLandGapMm": None, "measurements": rows,
        }
        if silk not in inks:
            limitations.append("Missing via silk layer " + silk)
            continue
        regions = parts(inks[silk])
        side["emptyArtwork"] = not regions
        tree = STRtree(regions)
        # A via in a plane need not have an isolated copper island. Use the
        # round flashed pad, not the boundary of the plane or the solder mask.
        flashes = [
            p for obj in GerberFile.from_string(inventory[copper]).objects
            for p in obj.to_primitives(unit=MM)
            if isinstance(p, gp.Circle) and p.polarity_dark
        ]
        centers = [Point(p.x, p.y) for p in flashes]
        pads = STRtree(centers)
        for record in records:
            if id(record) not in verified:
                continue
            x, y, drill, _ = verified[id(record)]
            pt = Point(x, y)
            row = dict(net=record.net_name, positionMm=[x, y], drillMm=drill, layer=silk)
            width = MM(record.w, record.unit) if record.w else 0
            matches = {
                (flashes[i].x, flashes[i].y, flashes[i].r)
                for i in pads.query(pt, predicate="dwithin", distance=IPC_TOL)
                if abs(2 * flashes[i].r - width) <= IPC_TOL + ROUNDING_EPS_MM
            }
            if len(matches) != 1 or (record.h and record.h != record.w):
                issue("VIA_SILK_PAD_UNVERIFIED", **row, matches=len(matches))
                continue
            cx, cy, radius = matches.pop()
            center = Point(cx, cy)
            if radius <= drill / 2 + center.distance(pt):
                issue("VIA_SILK_PAD_UNVERIFIED", **row, padMm=2 * radius)
                continue
            side["checked"] += 1
            if not regions:
                continue
            region = regions[tree.nearest(center)]
            land_gap = center.distance(region) - radius
            drill_gap = pt.distance(regions[tree.nearest(pt)]) - drill / 2
            closest = nearest_points(center, region)[1]
            row.update(
                padMm=2 * radius, padCenterMm=[cx, cy],
                inkMm=[round(closest.x, 6), round(closest.y, 6)],
                landGapMm=round(land_gap, 6), drillGapMm=round(drill_gap, 6),
            )
            rows.append(row)
            side["drillContacts"] += int(drill_gap <= ROUNDING_EPS_MM)
            if land_gap <= ROUNDING_EPS_MM:
                side["landContacts"] += 1
                issue("SILK_ON_VIA", **row)
            elif land_gap + ROUNDING_EPS_MM < minimum:
                side["belowGap"] += 1
                issue("SILK_VIA_GAP", **row, requiredMm=minimum)
            elif land_gap - minimum <= CHORD:
                limitations.append(f"{silk} via {x},{y} within CAM chord tolerance")
        if rows:
            side["minLandGapMm"] = min(r["landGapMm"] for r in rows)
    return report


def run(
    gerber,
    ipc,
    reference=None,
    expected_layers=None,
    preview_dir=None,
    inspect_copper=None,
    inspect_barrel=None,
    inspect_geometry=None,
    via_gap_mm=0.20,
    via_silk_mm=None,
):
    issues = []
    limitations = []
    inventory = {}
    probes = []
    holes = []
    hole_data = {}
    drill_keys = {}
    round_drills = defaultdict(set)
    drill_names = {}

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
                file_type = (
                    "NPTH"
                    if "NPTH" in p.name.upper()
                    else "PTH"
                    if "PTH" in p.name.upper()
                    else None
                )
                declared_types = set(
                    re.findall(r"^;TYPE=(PLATED|NON_PLATED)\s*$", data.upper(), re.M)
                )
                plating = {t == "PLATED" for t in declared_types}
                if file_type is not None:
                    plating.add(file_type == "PTH")
                if len(plating) != 1:
                    raise ValueError("unknown or conflicting drill plating " + name)
                plated = plating.pop()
                drill_names[name.lower()] = name
                drill = parse_drill(data, plated)
                for o in drill.objects:
                    for prim in o.to_primitives(unit=MM):
                        shape = image(prim)
                        holes.append((shape, plated))
                        if isinstance(prim, gp.Circle):
                            key = (
                                round(prim.x, 9),
                                round(prim.y, 9),
                                round(2 * prim.r, 9),
                                plated,
                            )
                            round_drills[key].add(name)
                            drill_keys[id(shape)] = key
                        elif p.stem.lower().endswith("_via"):
                            note = (
                                "过孔钻孔文件包含非圆形槽或路径，圆孔检查未覆盖 " + name
                            )
                            if note not in limitations:
                                limitations.append(note)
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
    inks = {}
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
            if silk in inventory and (mask in inventory or via_silk_mm is not None):
                inks[silk] = composed(inventory[silk])
            if mask not in inventory:
                limitations.append("缺少阻焊层 " + mask)
            elif silk in inventory:
                overlap = artwork.intersection(composed(inventory[mask])).intersection(
                    inks[silk]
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
    round_contacts = {}
    for hole, plated in holes:
        if plated:
            # Barrel contacts copper along its wall only (inner antipads stay isolated).
            ids = touched(hole.boundary.buffer(0.00001), range(len(layers)))
            for i in ids[1:]:
                parent[root(i)] = root(ids[0])
            plated_holes.append((hole, ids))
            if id(hole) in drill_keys:
                round_contacts[drill_keys[id(hole)]] = ids
    hole_tree = STRtree([h for h, _ in plated_holes])
    records = Netlist.from_string(
        Path(ipc).read_text(encoding="utf-8-sig"), filename=ipc
    ).test_records
    if not records:
        raise ValueError("empty IPC test record set")
    via_coverage, verified_hits = via_drill_checks(
        records, round_drills, drill_names, via_gap_mm, issue
    )
    extra_coverage = {}
    if via_silk_mm is not None:
        extra_coverage["viaSilk"] = via_silk_clearance(
            inventory, inks, records, verified_hits, via_silk_mm, issue, limitations
        )
    via_keys = list(set(verified_hits.values()))
    via_tree = STRtree([Point(x, y) for x, y, _, _ in via_keys])
    via_in_pad_probes = 0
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
        if r.is_via:
            if id(r) not in verified_hits:
                continue  # A mismatched drill cannot establish this IPC net's connectivity.
            ids = round_contacts[verified_hits[id(r)]]
        elif r.is_plated and r.hole_dia:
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
            # LCEDA places the SMD test coordinate inside a center-drilled via-in-pad.
            # Require a verified plated drill and actual surrounding copper on the access face.
            if not ids and r.w and side in (1, len(layers)):
                near = via_tree.query(
                    p, predicate="dwithin", distance=IPC_TOL + ROUNDING_EPS_MM
                )
                if len(near) == 1:
                    key = via_keys[int(near[0])]
                    # IPC lists land dimensions in local axes. An ellipse contained within
                    # the land also fits roundrect/oval pads. Discount all physical drill
                    # openings: large capacitor lands often contain multiple thermal vias.
                    rx, ry = 0.45 * MM(r.w, r.unit), 0.45 * MM(r.h or r.w, r.unit)
                    if min(rx, ry) > key[2] / 2 + IPC_TOL:
                        ellipse = rotate(
                            scale(p.buffer(1, quad_segs=24), rx, ry, origin=p),
                            r.rotation or 0,
                            origin=p,
                            use_radians=True,
                        )
                        sample = ellipse.difference(cut)
                        ids = [
                            i
                            for i in round_contacts[key]
                            if offsets[side - 1]
                            <= i
                            < (offsets[side] if side < len(layers) else len(copper))
                            and sample.area > 0.25 * ellipse.area
                            and sample.difference(copper[i]).area < 0.01 * sample.area
                        ]
                        if ids:
                            via_in_pad_probes += 1
        roots = {root(i) for i in ids}
        if not roots:
            issue("MISSING_CONTACT", **probe)
            continue
        if len(roots) > 1:
            issue("AMBIGUOUS_CONTACT", **probe)
            continue
        # Compound IC leads can emit two IPC records for the same unconnected pin.
        # Keep every other unconnected pin electrically independent.
        nc_id = (
            f"NC:{r.ref_des}:{probe['pin']}"
            if r.ref_des and probe["pin"]
            else f"NC:{pos(p)}"
        )
        net = r.net_name or nc_id
        group = roots.pop()
        if r.net_name:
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
            "viaDrills": via_coverage,
            **extra_coverage,
            "testPoints": len(probes),
            "verifiedViaInPadProbes": via_in_pad_probes,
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
    ap.add_argument(
        "--via-gap-mm",
        type=float,
        default=0.20,
        help="minimum round via hole-edge spacing in mm (default 0.20)",
    )
    ap.add_argument(
        "--via-silk-mm", type=float,
        help="check both legends against full round via lands, including tented vias (mm)",
    )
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
                via_gap_mm=args.via_gap_mm,
                via_silk_mm=args.via_silk_mm,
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
