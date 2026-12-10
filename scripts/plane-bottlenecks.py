"""Locate current-carrying copper necks in a solved planar DC field. Units: mm, A, ohm."""

from collections import defaultdict
import math

import numpy as np
from scipy.spatial import cKDTree
from shapely import STRtree, contains_xy, get_coordinates, intersection, polygons
from shapely.geometry import LineString, Point

# Dimensionless screening criteria, not PCB current or temperature ratings.
WIDTH_RATIO = 1.5
TOTAL_WIDTH_RATIO = 1.2
FIELD_RATIO = 1.25


def parts(geometry, kind):
    if geometry.geom_type == kind:
        yield geometry
    elif hasattr(geometry, "geoms"):
        for child in geometry.geoms:
            yield from parts(child, kind)


def chord(poly, xy, tangent, reach):
    normal = np.array([-tangent[1], tangent[0]])
    p = np.asarray(xy)
    section = LineString([p - reach * normal, p + reach * normal]).intersection(poly)
    pieces = list(parts(section, "LineString"))
    if not pieces:
        return None
    local = min(pieces, key=lambda line: line.distance(Point(p)))
    if local.length < 1e-8 or local.distance(Point(p)) > 1e-7:
        return None
    ends = np.array([local.coords[0], local.coords[-1]], dtype=float)
    return {
        "atMm": p.tolist(),
        "endsMm": ends.tolist(),
        "widthMm": local.length,
        "totalCopperWidthMm": sum(line.length for line in pieces),
    }


def excluded(p, contact, pitch):
    if contact.get("shape") is not None:
        return contact["shape"].distance(Point(p)) <= 2 * pitch
    radius = contact.get("radiusMm") or 0.0
    return math.hypot(p[0] - contact["x"], p[1] - contact["y"]) <= radius + 2 * pitch


class Field:
    def __init__(self, cells, pitch):
        self.xy = np.array([[c["x"], c["y"]] for c in cells])
        self.sheet = np.array([[c["jxAperMm"], c["jyAperMm"]] for c in cells])
        self.mag = np.hypot(self.sheet[:, 0], self.sheet[:, 1])
        self.thick = np.array([float(c["thicknessMm"]) for c in cells])
        self.rho = np.array([float(c.get("rhoOhmMm") or 0.0) for c in cells])
        self.pitch = pitch
        self.tree = cKDTree(self.xy)

        self.triangles = None
        self.triangle_tree = None
        if all(c.get("verticesMm") is not None for c in cells):
            vertices = np.asarray([c["verticesMm"] for c in cells], dtype=float)
            if vertices.shape != (len(cells), 3, 2) or not np.isfinite(vertices).all():
                raise ValueError("invalid FEM copper triangle coordinates")
            self.triangles = polygons(vertices)

    def triangle_weights(self, a, b):
        if not np.isfinite(a).all() or not np.isfinite(b).all():
            raise ValueError("nonfinite copper cross-section endpoint")
        delta = b - a
        length = math.hypot(delta[0], delta[1])
        if not math.isfinite(length) or length < 1e-9:
            raise ValueError("degenerate copper cross section")
        if self.triangle_tree is None:
            self.triangle_tree = STRtree(self.triangles)
        cut = LineString([a, b])
        tri = self.triangle_tree.query(cut, predicate="intersects")
        if not len(tri):
            return None
        pieces = intersection(self.triangles[tri], cut)
        points, owner = get_coordinates(pieces, return_index=True)
        if not np.isfinite(points).all():
            raise ValueError("nonfinite copper/triangle intersection coordinates")
        along = ((points[:, 0] - a[0]) * delta[0] + (points[:, 1] - a[1]) * delta[1]) / length
        if not np.isfinite(along).all():
            raise ValueError("nonfinite projection on copper cross section")
        lo = np.full(len(tri), np.inf)
        hi = np.full(len(tri), -np.inf)
        np.minimum.at(lo, owner, along)
        np.maximum.at(hi, owner, along)
        live = hi - lo > 1e-10
        tri = tri[live]
        if not len(tri):
            return None
        # Coincident triangle edges have two traces of a piecewise-constant
        # FEM gradient. Average their sides on just the shared interval so the
        # physical copper width is integrated exactly once.
        knots, labels = np.unique(np.round(np.r_[lo[live], hi[live]], 10), return_inverse=True)
        start, end = np.split(labels, 2)
        counts = np.zeros(len(knots), dtype=int)
        np.add.at(counts, start, 1)
        np.add.at(counts, end, -1)
        cover = np.cumsum(counts)[:-1]
        widths = np.diff(knots)
        if widths[cover > 0].sum() < length * (1 - 1e-5):
            return None
        integral = np.r_[0, np.cumsum(widths / np.maximum(cover, 1))]
        weight = (integral[end] - integral[start]) / length
        return tri, weight

    def samples(self, sec, direction):
        a, b = np.array(sec["endsMm"])
        if self.triangles is not None:
            weighted = self.triangle_weights(a, b)
            if weighted is None:
                return None
            idx, weight = weighted
            sec["integration"] = "FEM triangle intersections"
        else:
            # Fallback for field samples imported without FEM vertices.
            n = int(min(65, max(7, math.ceil(sec["widthMm"] / self.pitch) * 2 + 1)))
            pts = a + (b - a) * ((np.arange(n) + 0.5) / n)[:, None]
            distance, idx = self.tree.query(pts)
            if np.max(distance) > 1.8 * self.pitch:
                return None
            weight = np.full(n, 1 / n)
            sec["integration"] = "nearest centroid quadrature"
        current = np.sum(self.sheet[idx] * direction, axis=1)
        signed = float(np.sum(weight * current))
        avg = abs(signed)
        aligned = signed / (float(np.sum(weight * self.mag[idx])) or 1.0)
        volumetric = self.mag[idx] / self.thick[idx]
        e = self.rho[idx] * volumetric * 1000  # ohm mm × A/mm² → V/mm → V/m
        sec.update(
            meanAlongFlowAperMm=signed,
            estimatedSectionCurrentA=avg * sec["widthMm"],
            meanCurrentDensityAperMm2=float(weight @ volumetric),
            flowAlignment=aligned,
        )
        if np.all(self.rho[idx] > 0):
            sec["meanElectricFieldVperM"] = float(weight @ e)
        return avg


def candidates(field, indices, pitch):
    # Keep the maximum current sample per mesh-sized search tile. Tiles are
    # bounded by the physical mesh resolution, independent of the board outline.
    groups = {}
    for ix in indices:
        key = tuple(np.floor(field.xy[ix] / (1.8 * pitch)).astype(int))
        if key not in groups or field.mag[ix] > field.mag[groups[key]]:
            groups[key] = ix
    return sorted(groups.values(), key=lambda ix: -field.mag[ix])


def find_necks(poly, field, indices, contacts):
    pitch = field.pitch
    x0, y0, x1, y1 = poly.bounds
    reach = math.hypot(x1 - x0, y1 - y0) * 1.01
    # For a convex body the total length of parallel sections is concave.
    # A two-sided minimum of their width cannot occur within the body.
    if poly.convex_hull.area - poly.area < 1e-10 * max(poly.area, 1):
        return [], 0
    maximum = max(field.mag[i] for i in indices)
    if maximum <= 0:
        return [], 0
    probes = []
    d = pitch
    while d < reach:
        probes.append(d)
        d *= 1.45
    if not probes:
        return [], 0
    probes = np.array(probes)
    found = []
    scanned = 0
    for i in candidates(field, indices, pitch):
        p = field.xy[i]
        m = field.mag[i]
        if m <= maximum * 1.0e-7 or any(excluded(p, c, pitch) for c in contacts):
            continue
        u = field.sheet[i] / m
        scanned += 1
        peaks = []
        # Cheap field prefilter. Search for lower-density shoulder samples on
        # BOTH sides; a terminal fan-out alone does not meet this criterion.
        for sign in (-1, 1):
            pts = p + sign * probes[:, None] * u
            distance, idx = field.tree.query(pts)
            good = (distance <= 1.8 * pitch) & (field.mag[idx] * FIELD_RATIO < m)
            peaks.append(pts[good])
        if not len(peaks[0]) or not len(peaks[1]):
            continue
        local = chord(poly, p, u, reach)
        if not local:
            continue
        local_current = field.samples(local, u)
        if not local_current or local["flowAlignment"] < 0.65:
            continue
        shoulders = []
        for pts in peaks:
            for q in pts:
                # A ray past a hole, neck ending or another island cannot be
                # used as upstream/downstream evidence for this flow path.
                if not poly.covers(LineString([p, q])):
                    break
                if any(excluded(q, c, pitch) for c in contacts):
                    continue
                side = chord(poly, q, u, reach)
                if not side or side["widthMm"] < WIDTH_RATIO * local["widthMm"]:
                    continue
                if side["totalCopperWidthMm"] < TOTAL_WIDTH_RATIO * local["totalCopperWidthMm"]:
                    continue
                side_current = field.samples(side, u)
                if side_current is None or side_current <= 0 or side["flowAlignment"] < 0.5:
                    continue
                ratio = local_current / side_current
                if ratio < FIELD_RATIO:
                    continue
                side["widthRatio"] = side["widthMm"] / local["widthMm"]
                side["totalCopperWidthRatio"] = (
                    side["totalCopperWidthMm"] / local["totalCopperWidthMm"]
                )
                side["sheetCurrentRatio"] = ratio
                shoulders.append(side)
                break
        if len(shoulders) != 2:
            continue
        # Report the actual geometrical cut midpoint plus the sample that
        # supplied the FEM current direction. These differ near a curved edge.
        center = np.array(local["endsMm"]).mean(axis=0)
        local["sampleMm"] = p.tolist()
        rec = {
            "atMm": center.tolist(),
            "currentDirection": u.tolist(),
            "section": local,
            "shoulders": shoulders,
            "field": {
                "sampleSheetCurrentAperMm": float(m),
                "sampleCurrentDensityAperMm2": float(m / field.thick[i]),
            },
            "widthCells": local["widthMm"] / pitch,
            "meshResolution": "resolved" if local["widthMm"] >= 3 * pitch else "review",
        }
        if field.rho[i] > 0:
            rec["field"]["sampleElectricFieldVperM"] = float(
                m / field.thick[i] * field.rho[i] * 1000
            )
        found.append(rec)

    # Consolidate continuous runs between the same two wider shoulders. Prefer
    # central cuts with comparable upstream/downstream reach over corner cells.
    def balance(row):
        c = np.array(row["section"]["sampleMm"])
        distances = [np.linalg.norm(c - np.array(s["atMm"])) for s in row["shoulders"]]
        return min(distances) / max(distances)

    selected = []
    for row in sorted(found, key=lambda r: (-balance(r), r["section"]["widthMm"])):
        p = np.array(row["atMm"])
        similar = False
        for prev in selected:
            u = np.array(prev["currentDirection"])
            if abs(u @ np.array(row["currentDirection"])) < 0.90:
                continue
            base = np.array(prev["section"]["sampleMm"])
            along = (p - base) @ u
            longitudinal = sorted([(np.array(s["atMm"]) - base) @ u for s in prev["shoulders"]])
            cp = np.array(prev["atMm"])
            lateral = abs((p[1] - cp[1]) * u[0] - (p[0] - cp[0]) * u[1])
            if longitudinal[0] <= along <= longitudinal[1] and lateral <= 0.55 * min(
                prev["section"]["widthMm"], row["section"]["widthMm"]
            ):
                # Two necks separated by a wider middle section must remain distinct.
                distance = np.linalg.norm(p - cp)
                if distance < 1e-7:
                    similar = True
                    break
                if poly.covers(LineString([p, cp])):
                    # Check intervening widths before merging two nearby cuts.
                    midpoint = chord(poly, (p + cp) / 2, u, reach)
                    if midpoint and midpoint["widthMm"] < WIDTH_RATIO * max(
                        prev["section"]["widthMm"], row["section"]["widthMm"]
                    ):
                        similar = True
                        break
        if not similar:
            selected.append(row)
    return selected, scanned


def analyze(planes, mesh, terminals=()):
    pitch = float(mesh["pitchMm"])
    if not math.isfinite(pitch) or pitch <= 0:
        raise ValueError("pitchMm must be finite and positive")
    out = {
        "status": "complete",
        "bottlenecks": [],
        "viaDissipation": [],
        "coverage": {"layers": [], "warnings": []},
        "criteria": {
            "minBothShoulderWidthRatio": WIDTH_RATIO,
            "minTotalCopperWidthRatio": TOTAL_WIDTH_RATIO,
            "minBothShoulderSheetCurrentRatio": FIELD_RATIO,
            "meshPitchMm": pitch,
        },
    }
    out["coverage"]["screeningCriteria"] = dict(out["criteria"])
    groups = defaultdict(list)
    excluded_zones = defaultdict(list)
    for contact in terminals:
        excluded_zones[(contact["net"], str(contact["layer"]))].append(contact)
    for via in mesh.get("vias", []):
        current = float(via["currentA"])
        resistance = float(via["resistanceOhm"])
        if not math.isfinite(current) or not math.isfinite(resistance) or resistance < 0:
            raise ValueError("nonphysical via current or resistance")
        row = {k: via[k] for k in ("id", "net", "x", "y", "fromLayer", "toLayer")}
        row.update(
            currentA=current,
            resistanceOhm=resistance,
            dropMv=1000 * current * resistance,
            dissipationMw=1000 * current**2 * resistance,
        )
        out["viaDissipation"].append(row)
        for layer in (via["fromLayer"], via["toLayer"]):
            excluded_zones[(via["net"], str(layer))].append(via)
    for cell in mesh.get("cells", []):
        groups[(cell["net"], str(cell["layer"]))].append(cell)
    warnings = out["coverage"]["warnings"]
    for (net, layer), poly in planes.items():
        cells = groups.get((net, str(layer)), [])
        if not cells or poly is None or poly.is_empty:
            warnings.append(
                {"net": net, "layer": layer, "reason": "missing FEM field or planar copper"}
            )
            continue
        field = Field(cells, pitch)
        if (
            not np.isfinite(field.thick).all()
            or not np.isfinite(field.xy).all()
            or not np.isfinite(field.mag).all()
            or not np.all(field.thick > 0)
        ):
            warnings.append(
                {"net": net, "layer": layer, "reason": "nonfinite FEM field or invalid thickness"}
            )
            continue
        contacts = excluded_zones.get((net, str(layer)), [])
        scanned = covered = 0
        for geom in parts(poly, "Polygon"):
            indices = np.nonzero(contains_xy(geom, field.xy[:, 0], field.xy[:, 1]))[0]
            if not len(indices):
                continue
            covered += len(indices)
            rows, n = find_necks(geom, field, indices, contacts)
            scanned += n
            for row in rows:
                row.update(net=net, layer=layer, kind="plane-current-constriction")
                out["bottlenecks"].append(row)
        out["coverage"]["layers"].append(
            {
                "net": net,
                "layer": layer,
                "fieldCells": len(cells),
                "coveredCells": int(covered),
                "searchedSamples": int(scanned),
                "excludedContacts": len(contacts),
            }
        )
        if covered != len(cells):
            warnings.append(
                {
                    "net": net,
                    "layer": layer,
                    "reason": "one or more FEM centroids are outside verified copper",
                }
            )
    if not planes:
        warnings.append({"reason": "no verified planes"})
    if warnings:
        out["status"] = "incomplete"
    out["viaDissipation"].sort(key=lambda r: -r["dissipationMw"])
    return out
