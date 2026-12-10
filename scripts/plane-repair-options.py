"""Select dimensioned, additive repair trials from matched CAM and a nominal DC report.

All lengths are mm, except native pad shape dimensions and pour source geometry (mil).
The caller dry-runs each single action on its own project copy and reruns CAM, native
DRC and the DC solver before reporting a change or requesting permission to apply it.
"""

import hashlib
import json
import math
from collections import defaultdict

from shapely import affinity
from shapely.geometry import GeometryCollection, LineString, Point, Polygon, box
from shapely.ops import linemerge, unary_union
from shapely.strtree import STRtree

MIL = 0.0254
EPS = 1e-8
GAP = 0.20
EDGE = 0.30
HOLE = 0.30
DIAMETER = 0.60
LINK_WIDTH = 0.20
EMPTY = GeometryCollection()


def pieces(g, kind="Polygon"):
    if g.is_empty:
        return []
    if g.geom_type == kind:
        return [g]
    return [p for part in getattr(g, "geoms", ()) for p in pieces(part, kind)]


def dist_ok(a, b, minimum):
    return a.is_empty or b.is_empty or a.distance(b) >= minimum - EPS


def shape_of_pad(p):
    data = p.get("shape") or []
    if len(data) < 3 or not all(
        isinstance(v, (float, int)) and math.isfinite(v) and v > 0 for v in data[1:3]
    ):
        return None
    w, h = float(data[1]) * MIL, float(data[2]) * MIL
    if data[0] in ("ELLIPSE", "OVAL") and abs(w - h) < EPS:
        g = Point(0, 0).buffer(w / 2, quad_segs=32)
    else:
        # The oriented bounding rectangle also conservatively protects rounded pads.
        g = box(-w / 2, -h / 2, w / 2, h / 2)
    return affinity.translate(
        affinity.rotate(g, float(p.get("rotation", 0)), origin=(0, 0)),
        p["xMm"],
        p["yMm"],
    )


def pour_shape(p):
    raw = p.get("sourceMil") or []
    if len(raw) < 7 or raw[2] != "L":
        return None
    coords = [*raw[:2], *raw[3:]]
    if len(coords) % 2 or not all(
        isinstance(v, (int, float)) and math.isfinite(v) for v in coords
    ):
        return None
    shape = Polygon([(a * MIL, b * MIL) for a, b in zip(coords[::2], coords[1::2])])
    return shape if not shape.is_empty and shape.is_valid else None


def option(doc, action, description, evidence, **parameters):
    payload = json.dumps([action, parameters], sort_keys=True, allow_nan=False).encode()
    return dict(
        id=action + "-" + hashlib.sha256(payload).hexdigest()[:12],
        documentUuid=doc,
        action=action,
        description=description,
        geometryEvidence=evidence,
        **parameters,
    )


def port_table(report, net):
    spec = report["resolvedSpec"]
    result = []
    for d in [spec["source"], *spec["loads"]]:
        for side in ("positive", "negative"):
            p = d[side]
            if p["net"] == net:
                current = d.get("currentA", sum(l["currentA"] for l in spec["loads"]))
                result.append((d.get("id", "source"), p, current))
    return result


class Artwork:
    def __init__(self, report, inspect):
        cam = inspect["cam"]
        self.copper = cam["copper"]
        self.board = cam["board"]
        self.drills = cam["drills"]
        self.drill_shapes = pieces(self.drills)
        self.drill_index = STRtree(self.drill_shapes)
        self.occupied = cam["occupied"]
        self.layers = [s["id"] for s in report["coverage"]["copperLayers"]]
        if (
            set(self.layers) - self.occupied.keys()
            or self.board.is_empty
            or not self.board.is_valid
        ):
            raise ValueError("Complete per-layer copper and board cutouts are required")
        self.inner_board = self.board.buffer(-EDGE)
        self.parts = {k: pieces(v) for k, v in self.copper.items()}
        self.foreign = {}
        self.pads = []
        for p in inspect["pads"]:
            g = shape_of_pad(p)
            if g is None:
                # A missing shape cannot be treated as a zero-size solder land.
                raise ValueError("Missing native pad envelope")
            self.pads.append((p, g))

    def obstacles(self, net, layer):
        key = (net, layer)
        if key not in self.foreign:
            self.foreign[key] = self.occupied[layer].difference(
                self.copper.get(key, EMPTY)
            )
        return self.foreign[key]

    def hole_avoids_lands(self, bore):
        # Preserve finished solder lands on both outside layers, including same-net lands.
        return all(
            dist_ok(bore, g, 0.05) for p, g in self.pads if p["layer"] in (1, 2, 12)
        )


def widen_candidates(report, inspect, art, net):
    found = []
    for b in report["bottlenecks"]:
        if b.get("net") != net or b.get("kind") != "plane-current-constriction":
            continue
        layer = b["layer"]
        center = Point(b["atMm"])
        bank = [p for p in art.parts.get((net, layer), []) if p.covers(center)]
        if len(bank) != 1 or len(b["shoulders"]) != 2:
            continue
        bank = bank[0]
        ux, uy = b["currentDirection"]
        length = math.hypot(ux, uy)
        if not length:
            continue
        ux, uy = ux / length, uy / length
        nx, ny = -uy, ux

        def xy(along, across):
            return (
                center.x + along * ux + across * nx,
                center.y + along * uy + across * ny,
            )

        sections = b["shoulders"]
        anchor = sorted(
            (s["atMm"][0] - center.x) * ux + (s["atMm"][1] - center.y) * uy
            for s in sections
        )
        if not anchor[0] < 0 < anchor[1] or not bank.covers(
            LineString([xy(anchor[0], 0), xy(anchor[1], 0)])
        ):
            continue
        width = b["section"]["widthMm"]
        if width <= 0:
            continue
        # Test a centered copper extension first. Permit asymmetric extensions only
        # when both ends still land entirely in the measured wider banks.
        chosen = None
        for factor in (2.0, 1.5):
            w = min(width * factor, 0.8 * min(s["widthMm"] for s in sections))
            if w - width < 0.15:
                continue
            for shift in (0, (w - width) / 2, -(w - width) / 2):
                lo, hi = shift - w / 2, shift + w / 2
                points = [
                    xy(anchor[0], lo),
                    xy(anchor[1], lo),
                    xy(anchor[1], hi),
                    xy(anchor[0], hi),
                ]
                points = [[round(x, 6), round(y, 6)] for x, y in points]
                patch = Polygon(points)
                ends = [
                    LineString([points[0], points[3]]),
                    LineString([points[1], points[2]]),
                ]
                if not all(bank.covers(e) for e in ends):
                    continue
                added = patch.difference(bank)
                if added.area < 0.01 or not art.inner_board.covers(patch):
                    continue
                if not dist_ok(patch, art.obstacles(net, layer), GAP) or not dist_ok(
                    added, art.drills, 0.30
                ):
                    continue
                if any(
                    not dist_ok(added, p, 0.15)
                    for p in art.parts[net, layer]
                    if p is not bank
                ):
                    continue
                if any(
                    not dist_ok(added, g, 0.20)
                    for pad, g in art.pads
                    if pad["layer"] in (layer, 12)
                ):
                    continue
                evidence = dict(
                    layer=layer,
                    atMm=b["atMm"],
                    currentA=abs(b["section"]["estimatedSectionCurrentA"]),
                    oldWidthMm=width,
                    trialWidthMm=w,
                    addedCopperMm2=added.area,
                    shoulderAtMm=[s["atMm"] for s in sections],
                )
                chosen = option(
                    inspect["documentUuid"],
                    "widen",
                    f"{net} 第 {layer} 层铜颈由 {width:.3f} 拓至 {w:.3f} mm",
                    evidence,
                    net=net,
                    layer=layer,
                    polygonMm=points,
                )
                break
            if chosen:
                break
        if chosen:
            found.append(
                (abs(b["section"]["estimatedSectionCurrentA"]) / width, chosen)
            )
    return sorted(found, key=lambda row: (-row[0], row[1]["id"]))


def connected_banks(art, net, via):
    old = Point(via["x"], via["y"])
    banks = {}
    for layer in via["layers"]:
        near = [
            p
            for p in art.parts.get((net, layer), [])
            if p.distance(old) <= via["holeMm"] / 2 + 0.009
        ]
        if len(near) == 1:
            banks[layer] = near[0]
    return banks


def via_obstacles(art, via):
    """Remove exactly the origin barrel from the drill exclusion geometry."""
    center = Point(via["x"], via["y"])
    reach = max(2.0, via["holeMm"] / 2 + .90) + .65
    near = box(center.x-reach, center.y-reach, center.x+reach, center.y+reach)
    holes = [art.drill_shapes[k] for k in art.drill_index.query(near)]
    matching = [g for g in holes if g.covers(center)]
    if len(matching) != 1:
        return None
    source = matching[0]
    radius = via["holeMm"] / 2
    expected = (center.x-radius, center.y-radius, center.x+radius, center.y+radius)
    if any(abs(x-y) > .01 for x,y in zip(source.bounds, expected)) or not math.isclose(
        source.area, math.pi * radius**2, rel_tol=.02
    ):
        return None
    return source, unary_union([g for g in holes if g is not source])


def link_geometry(art, net, layer, bank, old, new, bore, disc, source_hole, other_holes):
    """Validate the entire rounded trace, including its two end caps."""
    centerline = LineString([old.coords[0], new.coords[0]])
    envelope = centerline.buffer(LINK_WIDTH/2, quad_segs=24)
    if not art.inner_board.covers(envelope) or not dist_ok(envelope, art.obstacles(net,layer), GAP):
        return None
    if not dist_ok(envelope, other_holes, GAP):
        return None
    if any(not dist_ok(envelope, g, .05) for p,g in art.pads if p["layer"] in (12,layer)):
        return None
    if any(not dist_ok(envelope, g, .02) for g in art.parts[net,layer] if g is not bank):
        return None
    # Only the destination annulus may extend past the outside copper edge.
    # The intervening trace must stay on the verified copper. Do not plug an
    # antipad or bridge a void even if it falls inside the destination annulus.
    middle = envelope.difference(source_hole.union(disc))
    if middle.difference(bank).area > 1e-9:
        return None
    for ring in bank.interiors:
        void = Polygon(ring)
        if void.covers(old):
            continue
        if void.intersection(envelope.union(disc)).area > 1e-9:
            return None
    return envelope.difference(source_hole.union(bore))


def via_choice(inspect, art, via, net, name, entry, plane, current, site):
    _, x, y, fractions, length, trace = site
    old = [via["x"], via["y"]]
    new = [x, y]
    hole = Point(new).buffer(HOLE/2, quad_segs=24)
    annulus = Point(new).buffer(DIAMETER/2, quad_segs=24).difference(hole)
    added, removed = {}, {}
    for layer in art.layers:
        existing = art.copper.get((net, layer), EMPTY)
        proposed = annulus.union(trace) if layer == entry else annulus
        added[str(layer)] = proposed.difference(existing).area
        removed[str(layer)] = existing.intersection(hole).area
    link = dict(layer=entry, fromMm=old, toMm=new, widthMm=LINK_WIDTH, originalViaId=via["id"])
    evidence = dict(
        originalViaId=via["id"], originalViaAtMm=old, originalViaHoleMm=via["holeMm"],
        entryLayer=entry, targetLayer=plane, port=name, originalExchangeA=current,
        copperCaptureFraction=fractions, centerSeparationMm=length, linkLengthMm=length,
        linkAddedCopperMm2=trace.difference(art.copper[net, entry]).area,
        nominalAddedCopperMm2ByLayer=added, removedCopperForHoleMm2ByLayer=removed,
        sitesCheckedIndividually=True,
    )
    return option(
        inspect["documentUuid"], "via",
        f"{net} 在 {name} 的原铜岛与第 {plane} 层间并联一个过孔，并添加第 {entry} 层 "
        f"{length:.3f} × 0.20 mm 同网连接线",
        evidence, net=net, xMm=x, yMm=y, holeMm=HOLE, diameterMm=DIAMETER, link=link,
    )


def via_candidates(report, inspect, art, net):
    all_vias = {v["id"]: v for v in report["coverage"]["barrels"] if v["net"] == net}
    currents = defaultdict(lambda: defaultdict(float))
    for s in report["viaSegments"]:
        if s["net"] == net and s["id"] in all_vias:
            currents[s["id"]][s["fromLayer"]] += s["currentA"]
            currents[s["id"]][s["toLayer"]] -= s["currentA"]
    found = []
    for ident, flow in currents.items():
        via = all_vias[ident]
        if not via.get("primitiveId") or via["primitiveId"] != ident:
            continue  # The native editor must resolve the original via for the link.
        drill_geometry = via_obstacles(art, via)
        if drill_geometry is None:
            continue
        banks = connected_banks(art, net, via)
        peak = max(map(abs, flow.values()), default=0)
        if peak < 1e-7:
            continue
        old = Point(via["x"], via["y"])
        for name, port, amps in port_table(report, net):
            entry = port["layer"]
            if entry not in banks or abs(flow.get(entry, 0)) < max(1e-7, peak * 0.05):
                continue
            origin = Point(port["x"], port["y"])
            if not origin.buffer(port["radiusMm"]).intersects(banks[entry]):
                continue
            targets = [
                layer
                for layer in banks
                if layer != entry
                and flow.get(layer, 0) * flow[entry] < 0
                and abs(flow[layer]) >= peak * 0.05
            ]
            for plane in targets:
                # Both electrical endpoints must transfer material current. Intermediate
                # dead-end via annuli can be geometrically connected with zero exchange.
                if banks[plane].area < math.pi * DIAMETER**2:
                    continue
                feasible = []
                preferred = math.atan2(origin.y - old.y, origin.x - old.x)
                first = (via["holeMm"] + HOLE) / 2 + 0.26
                # Try a generous radial clearance along the continuation from
                # the existing terminal into the landing, in the board's frame.
                axial_radius = round(max(.98, (via["holeMm"] + HOLE) / 2 + .60), 2)
                rings = [
                    (first, 96),
                    (first + 0.05, 48),
                    (0.8, 24),
                    (.9, 48),
                    (axial_radius, 48),
                    (1.0, 48),
                    (1.09, 72),
                    (1.25, 24),
                    (1.55, 24),
                    (2.0, 24),
                ]
                for r, count in rings:
                    for k in range(count):
                        a = preferred + 2 * math.pi * k / count
                        x, y = (
                            round(old.x + r * math.cos(a), 5),
                            round(old.y + r * math.sin(a), 5),
                        )
                        p = Point(x, y)
                        disc = p.buffer(DIAMETER / 2, quad_segs=24)
                        bore = p.buffer(HOLE / 2, quad_segs=24)
                        if (
                            not art.inner_board.covers(disc)
                            or not dist_ok(bore, art.drills, 0.25)
                            or not art.hole_avoids_lands(bore)
                        ):
                            continue
                        ring = disc.difference(bore)
                        contact = []
                        for bank in (banks[entry], banks[plane]):
                            if not bank.covers(p.buffer(0.045)):
                                break
                            contact.append(min(1., ring.intersection(bank).area / ring.area))
                        if len(contact) != 2 or min(contact) < 0.42:
                            continue
                        if any(
                            not dist_ok(disc, art.obstacles(net, l), GAP)
                            for l in art.layers
                        ):
                            continue
                        # Do not short unrelated same-net islands, split planes or net ties.
                        if any(
                            not dist_ok(disc, g, 0.02)
                            for l in art.layers
                            for g in art.parts.get((net, l), [])
                            if g is not banks.get(l)
                        ):
                            continue
                        trace = link_geometry(art, net, entry, banks[entry], old, p, bore, disc, *drill_geometry)
                        if trace is None:
                            continue
                        length = old.distance(p)
                        # Give the original and new pads ample separation when the
                        # verified landing permits it. Tight footprints remain trial-only.
                        spacing_band = 2 if length >= 1.05 else int(length >= .9)
                        fit = min(contact) - .20 * p.distance(origin) - .04 * length
                        feasible.append(((spacing_band, fit), x, y, contact, length, trace))
                if not feasible:
                    continue
                feasible.sort(key=lambda s: (-s[0][0], -s[0][1], s[1], s[2]))
                picked = []
                if origin.distance(old) > EPS:
                    axial_x = old.x - axial_radius * math.cos(preferred)
                    axial_y = old.y - axial_radius * math.sin(preferred)
                    center_trial = next(
                        (s for s in feasible if math.hypot(s[1]-axial_x, s[2]-axial_y) <= .00002),
                        None,
                    )
                    if center_trial:
                        picked.append(center_trial)
                for site in feasible:
                    if all(math.hypot(site[1]-p[1], site[2]-p[2]) >= .25 for p in picked):
                        picked.append(site)
                    if len(picked) == 4:
                        break
                proposals = [via_choice(inspect, art, via, net, name, entry, plane,
                                        abs(flow[entry]), site) for site in picked]
                trial = proposals[0]
                trial["alternativeEdits"] = proposals[1:]
                trial["geometryEvidence"]["otherFeasibleSitesMm"] = [
                    [t["xMm"],t["yMm"]] for t in proposals[1:]
                ]
                found.append((min(amps, abs(flow[entry]), abs(flow[plane])), trial))
    return sorted(found, key=lambda row: (-round(row[0], 7), row[1]["id"]))


def thermal_candidates(report, inspect, art, net):
    found = []
    for pad, shape in art.pads:
        heat = pad.get("heat") or {}
        layer = pad["layer"]
        if (
            pad.get("net") != net
            or not pad.get("writable")
            or pad.get("locked")
            or layer not in art.layers
        ):
            continue
        if heat.get("connectionMethod") != "Divergent" or not all(
            isinstance(heat.get(k), (int, float)) and math.isfinite(heat[k])
            for k in ("spacingMm", "widthMm", "angleDeg")
        ):
            continue
        old, gap = heat["widthMm"], heat["spacingMm"]
        w = min(0.65, 0.45 * min(pad["shape"][1:3]) * MIL, 1.6 * old)
        if old <= 0 or w - old < 0.04 or gap <= 0:
            continue
        region = shape.buffer(gap)
        coverings = []
        uncertain = False
        for pour in inspect.get("pours", []):
            if pour["net"] != net or pour["layer"] != layer:
                continue
            area = pour_shape(pour)
            if area is None:
                uncertain = True
            elif area.intersects(region):
                coverings.append((pour, area))
        if uncertain or len(coverings) != 1:
            continue
        pour, area = coverings[0]
        if pour.get("locked") or not area.covers(region):
            continue
        if not art.inner_board.covers(region) or not dist_ok(
            region, art.obstacles(net, layer), GAP
        ):
            continue
        copper = art.copper.get((net, layer), EMPTY)
        mid = shape.buffer(gap / 2).boundary
        arcs = pieces(mid.intersection(copper), "LineString")
        if len(arcs) > 1:
            arcs = pieces(linemerge(arcs), "LineString")
        fraction = sum(a.length for a in arcs) / mid.length
        if len(arcs) < 2 or not 0.035 < fraction < 0.8:
            continue  # CAM must show separate spokes and actual thermal void.
        for name, port, amps in port_table(report, net):
            if port["layer"] != layer or not shape.covers(Point(port["x"], port["y"])):
                continue
            after = dict(heat, widthMm=round(w, 5))
            evidence = dict(
                originalPadId=pad["id"],
                pourId=pour["id"],
                port=name,
                portCurrentA=amps,
                actualSpokeSections=len(arcs),
                midGapCopperFraction=fraction,
            )
            trial = option(
                inspect["documentUuid"],
                "thermal",
                f"{net} 焊盘 {pad.get('ref') or ''}/{pad.get('pin', '')} 热焊辐条由 {old:.3f} 加宽至 {w:.3f} mm",
                evidence,
                net=net,
                padId=pad["id"],
                layer=layer,
                beforeHeat=dict(heat),
                afterHeat=after,
            )
            found.append((amps / old, trial))
    return sorted(found, key=lambda row: (-row[0], row[1]["id"]))


def candidates(report, inspect):
    """Generate at most one dimensioned trial per action and supply/return net."""
    if (
        report.get("status") not in ("passed", "issues")
        or not report.get("documentUuid")
        or report["documentUuid"] != inspect.get("documentUuid")
    ):
        return []
    if report["coverage"].get("camIssuesOnRequestedNets") or not report.get("loads"):
        return []
    try:
        art = Artwork(report, inspect)
    except (KeyError, TypeError, ValueError):
        return []
    source = report["resolvedSpec"]["source"]
    result = []
    for action in (widen_candidates, via_candidates, thermal_candidates):
        for net in (source["positive"]["net"], source["negative"]["net"]):
            matches = action(report, inspect, art, net)
            if matches:
                result.append(matches[0][1])
    return result
