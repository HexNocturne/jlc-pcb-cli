"""Conforming P1 sheet-conduction FEM with a cylindrical resistor per contacted via span.

Public entry point: solve(copper, layers, vias, spec). All geometry, sheet thickness,
and layer center elevations are in mm. Electrode disks are ideal conductors over
their intersection with the physical sheet. The via contact ends at the outer
plating radius. A manufactured bore must be removed even when the Gerber flashes
solid pads. Potentials are measured relative to the negative source terminal.
"""

import math
import runpy
from collections import defaultdict
from pathlib import Path

import numpy as np
import scipy.sparse as sp
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import spsolve
import shapely
from shapely.geometry import Point, Polygon
from shapely.ops import unary_union
import triangle


MAX_ELEMENTS = 160_000
RHO20 = 1.7241e-5  # ohm mm
CU_ALPHA = 0.00393
POLARITIES = ("positive", "negative")


def finite(value, name, positive=False):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError(f"{name}: a finite number is required")
    if positive and value <= 0:
        raise ValueError(f"{name}: must be positive")
    return float(value)


def polygons(g):
    if g.is_empty:
        return []
    if g.geom_type == "Polygon":
        return [g]
    if g.geom_type in ("MultiPolygon", "GeometryCollection"):
        return [p for part in g.geoms for p in polygons(part)]
    return []


class NodeMap:
    def __init__(self):
        self.parents = []

    def new(self):
        n = len(self.parents)
        self.parents.append(n)
        return n

    def root(self, n):
        while self.parents[n] != n:
            self.parents[n] = self.parents[self.parents[n]]
            n = self.parents[n]
        return n

    def join(self, a, b):
        a, b = self.root(a), self.root(b)
        if a != b:
            self.parents[b] = a


def electrode(port, label):
    x = finite(port["x"], label + ".x")
    y = finite(port["y"], label + ".y")
    r = finite(port["radiusMm"], label + ".radiusMm", True)
    return dict(
        port,
        key=(port["net"], port["layer"]),
        shape=Point(x, y).buffer(r, quad_segs=24),
        label=label,
        radiusMm=r,
    )


def model(copper, layers, vias, spec):
    src = spec["source"]
    volts = finite(src["voltageV"], "voltageV", True)
    nets = [src[k]["net"] for k in POLARITIES]
    if not all(nets) or nets[0] == nets[1]:
        raise ValueError("Source must have distinct named supply and return nets")
    contacts = [electrode(src[k], "source." + k) for k in POLARITIES]
    load_ids = set()
    if not spec["loads"]:
        raise ValueError("At least one load is required")
    for load in spec["loads"]:
        ident = load["id"]
        if not ident or ident in load_ids:
            raise ValueError("Every load needs a unique id")
        load_ids.add(ident)
        if finite(load["currentA"], "currentA") < 0:
            raise ValueError("Negative current sink unsupported")
        if load.get("minVoltageV") is not None:
            finite(load["minVoltageV"], "minVoltageV")
        for i, k in enumerate(POLARITIES):
            if load[k]["net"] != nets[i]:
                raise ValueError(f"{ident}.{k}: net differs from source")
            contacts.append(electrode(load[k], str(ident) + "." + k))
    nports = len(contacts)
    domains = {}
    for key, geo in copper.items():
        if key[0] not in nets or geo.is_empty:
            continue
        if not geo.is_valid or geo.geom_type not in ("Polygon", "MultiPolygon"):
            raise ValueError(f"{key}: invalid polygonal copper")
        finite(layers[key[1]]["thicknessMm"], "thicknessMm", True)
        domains[key] = geo
    for net, layer in domains:
        if (
            net == nets[0]
            and (nets[1], layer) in domains
            and domains[net, layer].intersects(domains[nets[1], layer])
        ):
            raise ValueError(f"Supply and return copper touch on layer {layer}")
    edges = []
    visited_vias = set()
    for v in vias:
        if v["net"] not in nets:
            continue
        hole = finite(v["holeMm"], "finished via hole diameter", True)
        plate = finite(spec["viaPlatingMm"], "viaPlatingMm", True)
        touched = v["layers"]
        if not touched or len(set(touched)) != len(touched):
            raise ValueError(f"{v['id']}: empty or repeated via contact layer")
        xy = (finite(v["x"], "via.x"), finite(v["y"], "via.y"))
        if xy in visited_vias:
            raise ValueError(f"{v['id']}: coincident through vias")
        visited_vias.add(xy)
        area = math.pi * plate * (hole + plate)
        bore = Point(*xy).buffer(hole / 2, quad_segs=24)
        conn = []
        for layer in sorted(touched, key=lambda l: finite(layers[l]["zMm"], "zMm")):
            c = electrode(
                dict(v, layer=layer, radiusMm=hole / 2 + plate),
                str(v["id"]) + "@" + str(layer),
            )
            key = c["key"]
            if key not in domains:
                raise ValueError(f"{c['label']}: missing contacted copper")
            domains[key] = domains[key].difference(bore)
            conn.append((len(contacts), layer, layers[layer]["zMm"]))
            contacts.append(c)
        for (a, la, za), (b, lb, zb) in zip(conn, conn[1:]):
            if zb <= za:
                raise ValueError(f"{v['id']}: invalid layer-center span")
            edges.append(
                dict(
                    id=v["id"],
                    net=v["net"],
                    x=xy[0],
                    y=xy[1],
                    fromLayer=la,
                    toLayer=lb,
                    a=a,
                    b=b,
                    lengthMm=zb - za,
                    areaMm2=area,
                )
            )
    groups = defaultdict(list)
    for i, c in enumerate(contacts):
        if c["key"] not in domains:
            raise ValueError(f"{c['label']}: no copper at specified layer/net")
        other_net = nets[1] if c["net"] == nets[0] else nets[0]
        other = domains.get((other_net, c["layer"]))
        if other is not None and c["shape"].intersects(other):
            raise ValueError(f"{c['label']}: contact touches opposite-polarity copper")
        groups[c["key"]].append(i)
    # A finite electrode must not bridge a slot by straddling two separate islands.
    pieces, found = [], set()
    for key, geometry in domains.items():
        for piece in polygons(geometry):
            ids = [
                i
                for i in groups[key]
                if contacts[i]["shape"].intersects(piece)
                and contacts[i]["shape"].intersection(piece).area > 1e-15
            ]
            if not ids:
                continue  # A component without electrode or barrel cannot carry injected DC.
            for i in ids:
                if i in found:
                    raise ValueError(
                        f"{contacts[i]['label']}: contact spans isolated copper islands"
                    )
                if (
                    i < nports
                    and len(polygons(contacts[i]["shape"].intersection(piece))) != 1
                ):
                    raise ValueError(
                        f"{contacts[i]['label']}: electrode bridges a local copper cut"
                    )
                found.add(i)
            bits = unary_union([contacts[i]["shape"] for i in ids])
            pieces.append((key, piece, ids, polygons(piece.difference(bits))))
    for i, c in enumerate(contacts):
        if i not in found:
            raise ValueError(f"{c['label']}: electrode has no finite area on copper")
    temp = finite(spec.get("temperatureC", 20), "temperatureC")
    if not -55 <= temp <= 150:
        raise ValueError("Copper linear resistivity model covers -55 to 150 degrees C")
    return dict(
        domains=domains,
        layers=layers,
        contacts=contacts,
        nports=nports,
        pieces=pieces,
        vias=edges,
        rho=RHO20 * (1 + CU_ALPHA * (temp - 20)),
        volts=volts,
        nets=nets,
    )


def triangulate(piece, pitch, remaining, min_angle=20):
    area_limit = pitch * pitch / 2
    if piece.area / area_limit > remaining:
        raise ValueError(
            "Mesh element budget exceeded; increase meshMm or limit the modeled area"
        )
    vertices, segments, holes = [], [], []
    for n, ring in enumerate((piece.exterior, *piece.interiors)):
        start = len(vertices)
        xy = list(ring.coords)[:-1]
        vertices.extend(xy)
        segments.extend(
            [(start + i, start + (i + 1) % len(xy)) for i in range(len(xy))]
        )
        if n:
            holes.append(Polygon(ring).representative_point().coords[0])
    if len(vertices) > remaining:
        raise ValueError("Polygon boundary exceeds mesh element budget")
    inputs = dict(vertices=vertices, segments=segments)
    if holes:
        inputs["holes"] = holes
    # Triangle accepts decimal area without scientific notation. The Steiner cap
    # bounds pathological CAM boundaries; verify coverage and area after the call.
    quality = f"q{min_angle}" if min_angle else ""
    options = f"p{quality}a{area_limit:.15f}S{remaining}Q"
    mesh = triangle.triangulate(inputs, options)
    pts, tri = mesh["vertices"], mesh["triangles"]
    if len(tri) > remaining:
        raise ValueError("Mesh element budget exceeded")
    abc = pts[tri]
    v1, v2 = abc[:, 1] - abc[:, 0], abc[:, 2] - abc[:, 0]
    twice_area = v1[:, 0] * v2[:, 1] - v1[:, 1] * v2[:, 0]
    if (
        np.any(twice_area <= 0)
        or np.max(twice_area) > 2.001 * area_limit
        or not math.isclose(
            0.5 * twice_area.sum(), piece.area, rel_tol=2e-8, abs_tol=1e-12
        )
    ):
        raise ValueError("Triangulation failed area or coverage verification")
    grads = np.empty((len(tri), 3, 2))
    for i in range(3):
        d = abc[:, (i + 1) % 3] - abc[:, (i + 2) % 3]
        grads[:, i, 0], grads[:, i, 1] = d[:, 1] / twice_area, -d[:, 0] / twice_area
    return pts, tri, grads, twice_area / 2, abc


def assemble(m, pitch, *, max_elements=MAX_ELEMENTS):
    nodes = NodeMap()
    for _ in m["contacts"]:
        nodes.new()
    sheets = []
    count = 0
    for key, whole, ids, parts in m["pieces"]:
        electrodes = m["contacts"]
        # Overlapping metal electrodes share an ideal potential only across actual copper area.
        for n, i in enumerate(ids):
            for j in ids[:n]:
                ov = electrodes[i]["shape"].intersection(electrodes[j]["shape"])
                if not ov.is_empty and whole.intersection(ov).area > 1e-15:
                    nodes.join(i, j)
        for piece in parts:
            pts, tri, grads, areas, vertices = triangulate(
                piece, pitch, max_elements - count, m.get("minMeshAngleDeg", 20)
            )
            count += len(tri)
            indices = np.array([nodes.new() for _ in pts], dtype=np.int64)
            points = shapely.points(pts)
            for i in ids:
                # Mesh boundary follows each clipped polygonal disk exactly.
                boundary = np.flatnonzero(
                    shapely.distance(electrodes[i]["shape"], points) < 1e-10
                )
                for n in boundary:
                    nodes.join(i, int(indices[n]))
            sheets.append((key, indices[tri], grads, areas, vertices))
    roots, dofs = np.unique(
        [nodes.root(i) for i in range(len(nodes.parents))], return_inverse=True
    )
    rows, cols, vals = [], [], []
    for j, (key, tri, grads, areas, vertices) in enumerate(sheets):
        tri = dofs[tri]
        sheets[j] = (key, tri, grads, areas, vertices)
        conductance = m["layers"][key[1]]["thicknessMm"] / m["rho"]
        local = (
            conductance * areas[:, None, None] * np.einsum("nix,njx->nij", grads, grads)
        )
        rows.append(np.repeat(tri, 3, axis=1).ravel())
        cols.append(np.tile(tri, (1, 3)).ravel())
        vals.append(local.ravel())
    via_pairs = []
    for v in m["vias"]:
        a, b = dofs[v["a"]], dofs[v["b"]]
        r = m["rho"] * v["lengthMm"] / v["areaMm2"]
        rows.append([a, a, b, b])
        cols.append([a, b, a, b])
        vals.append([1 / r, -1 / r, -1 / r, 1 / r])
        via_pairs.append((v, a, b, r))
    if not vals:
        mat = sp.csr_matrix((len(roots), len(roots)))
    else:
        mat = sp.coo_matrix(
            (np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))),
            shape=(len(roots), len(roots)),
        ).tocsr()
    mat.eliminate_zeros()
    return mat, dofs[: m["nports"]], sheets, via_pairs, count


def solve_step(m, spec, pitch, *, assembled=None):
    K, ports, sheets, via_pairs, count = (
        assembled if assembled is not None else assemble(m, pitch)
    )
    src = ports[:2]
    _, labels = connected_components(K, directed=False)
    if labels[src[0]] == labels[src[1]]:
        raise ValueError("Positive and negative source terminals are shorted")
    rhs = np.zeros(K.shape[0])
    for j, load in enumerate(spec["loads"]):
        pos, neg = ports[2 + 2 * j : 4 + 2 * j]
        for node, anchor, name in zip((pos, neg), src, POLARITIES):
            if labels[node] != labels[anchor]:
                raise ValueError(f"{load['id']}.{name}: open circuit to source")
        rhs[pos] -= load["currentA"]
        rhs[neg] += load["currentA"]
    grounded = np.isin(labels, labels[src])
    free = grounded.copy()
    free[src] = False
    # Solve in offsets from the source of each net to avoid subtractive cancellation.
    u = np.zeros_like(rhs)
    if free.any():
        u[free] = spsolve(K[free][:, free], rhs[free])
    if not np.isfinite(u).all():
        raise ValueError("Non-finite potential from sparse solver")
    imbalance = K @ u - rhs
    total = sum(l["currentA"] for l in spec["loads"])
    kcl = max(
        np.max(np.abs(imbalance[free]), initial=0),
        abs(imbalance[src[0]] - total),
        abs(imbalance[src[1]] + total),
    )
    if kcl > max(1e-12, total * 1e-8):
        raise ValueError("KCL residual exceeds tolerance")
    loads = []
    for j, load in enumerate(spec["loads"]):
        pos, neg = ports[2 + 2 * j : 4 + 2 * j]
        voltage = m["volts"] + (u[pos] - u[neg])
        loads.append(
            dict(
                id=load["id"],
                status="incomplete",
                positiveVoltageV=m["volts"] + u[pos],
                negativeVoltageV=u[neg],
                terminalVoltageV=voltage,
                dropMv=1000 * (u[neg] - u[pos]),
                currentA=load["currentA"],
                minVoltageV=load.get("minVoltageV"),
            )
        )
    vias = []
    for v, a, b, r in via_pairs:
        cur = (u[a] - u[b]) / r
        vias.append(
            {
                k: v[k]
                for k in (
                    "id",
                    "net",
                    "x",
                    "y",
                    "fromLayer",
                    "toLayer",
                    "lengthMm",
                    "areaMm2",
                )
            }
            | dict(
                currentA=cur,
                resistanceOhm=r,
                dropMv=(u[a] - u[b]) * 1000,
                gradientVPerMm=abs(u[a] - u[b]) / v["lengthMm"],
            )
        )
    largest = max((float(areas.max()) for _, _, _, areas, _ in sheets), default=0)
    return dict(
        loads=loads,
        kclResidualA=float(kcl),
        viaSegments=vias,
        elements=count,
        nodes=K.shape[0],
        meshMm=pitch,
        largestElementAreaMm2=largest,
    ), (sheets, u, grounded)


def current_cells(m, fields, pitch):
    sheets, u, grounded = fields
    cells, maxima = [], {}
    for (net, layer), tri, grads, areas, vertices in sheets:
        if not grounded[tri[0, 0]]:
            continue
        t = m["layers"][layer]["thicknessMm"]
        centers = vertices.mean(axis=1)
        flux = -t / m["rho"] * np.einsum("ni,nix->nx", u[tri], grads)
        cells.extend(
            dict(
                net=net,
                layer=layer,
                x=float(x),
                y=float(y),
                jxAperMm=float(jx),
                jyAperMm=float(jy),
                areaMm2=float(a),
                thicknessMm=t,
                rhoOhmMm=m["rho"],
                verticesMm=v.tolist(),
            )
            for (x, y), (jx, jy), a, v in zip(centers, flux, areas, vertices)
        )
        near = np.zeros(len(tri), dtype=bool)
        for c in m["contacts"]:
            if c["key"] == (net, layer):
                near |= (
                    np.hypot(centers[:, 0] - c["x"], centers[:, 1] - c["y"])
                    <= c["radiusMm"] + pitch
                )
        mag = np.linalg.norm(flux, axis=1)
        for mask, region in ((near, "contact"), (~near, "copper")):
            idx = np.flatnonzero(mask)
            if not len(idx):
                continue
            i = idx[np.argmax(mag[idx])]
            key = (net, layer, region)
            if key in maxima and maxima[key]["sheetCurrentAperMm"] >= mag[i]:
                continue
            maxima[key] = dict(
                net=net,
                layer=layer,
                region=region,
                kind="copper",
                x=centers[i, 0],
                y=centers[i, 1],
                sheetCurrentAperMm=mag[i],
                currentDensityAperMm2=mag[i] / t,
                gradientVPerMm=mag[i] * m["rho"] / t,
            )
    return cells, list(maxima.values())


def solve(copper, layers, vias, spec):
    """Compare consecutive meshes. A decision inside the measured sensitivity band stays incomplete."""
    out = dict(
        status="incomplete",
        findings=[],
        loads=[],
        refinements=[],
        bottlenecks=[],
        viaSegments=[],
    )
    try:
        m = model(copper, layers, vias, spec)
        pitch = finite(spec.get("meshMm", 0.3), "meshMm", True)
        if pitch < 0.0001:
            raise ValueError("Requested mesh size exceeds geometric precision limit")
        previous = None
        converged = False
        max_actual_pitch = None
        for target in (2 * pitch, pitch, pitch / 2):
            # Narrow sheets may already be much finer than the requested bound.
            # Force actual refinement even when quality constraints dominate.
            h = (
                max_actual_pitch / 2
                if max_actual_pitch and max_actual_pitch < 1.8 * target
                else target
            )
            step, fields = solve_step(m, spec, h)
            max_actual_pitch = math.sqrt(2 * step["largestElementAreaMm2"])
            summary = {
                k: step[k]
                for k in (
                    "elements",
                    "nodes",
                    "meshMm",
                    "kclResidualA",
                    "largestElementAreaMm2",
                )
            }
            summary["loadVoltagesV"] = {
                l["id"]: l["terminalVoltageV"] for l in step["loads"]
            }
            out["refinements"].append(summary)
            out.update({k: step[k] for k in ("loads", "viaSegments", "kclResidualA")})
            if previous is not None:
                converged = True
                ambiguous = False
                for l, p in zip(step["loads"], previous):
                    dv = max(
                        abs(l[k] - p[k])
                        for k in (
                            "terminalVoltageV",
                            "positiveVoltageV",
                            "negativeVoltageV",
                        )
                    )
                    l["meshSensitivityMv"] = 1000 * dv
                    tol = max(1e-6, 0.01 * abs(l["dropMv"]) / 1000)
                    settled = dv <= tol
                    margin = dv + 1e-6
                    limit = l["minVoltageV"]
                    close = (
                        limit is not None
                        and abs(l["terminalVoltageV"] - limit) <= margin
                    )
                    l.update(
                        meshConverged=bool(settled), decisionMarginMv=1000 * margin
                    )
                    if settled and not close:
                        l["status"] = (
                            "computed"
                            if limit is None
                            else (
                                "passed" if l["terminalVoltageV"] > limit else "issues"
                            )
                        )
                    converged &= settled
                    ambiguous |= close
                summary["maxSensitivityMv"] = max(
                    l["meshSensitivityMv"] for l in step["loads"]
                )
                if converged and not ambiguous:
                    break
            previous = step["loads"]
        cells, peaks = current_cells(m, fields, h)
        roles = m["contacts"]
        analyzer = runpy.run_path(
            str(Path(__file__).with_name("plane-bottlenecks.py"))
        )["analyze"]
        surveyed = {(c["net"], c["layer"]) for c in cells}
        planes = {k: g for k, g in m["domains"].items() if k in surveyed}
        hot = analyzer(
            planes, dict(cells=cells, vias=step["viaSegments"], pitchMm=h), roles
        )
        omitted = sorted(set(m["domains"]) - surveyed)
        # A coupon fully covered by ideal contacts may contain only barrel resistors.
        if not planes and not cells and step["viaSegments"]:
            hot["coverage"]["warnings"] = []
            hot["status"] = "complete"
        hot["coverage"]["layersWithOnlyIdealContactsOrFloatingCopper"] = omitted
        out.update(
            bottlenecks=hot["bottlenecks"],
            viaDissipation=hot["viaDissipation"],
            diagnosticsCoverage=hot["coverage"],
            coverage=hot["coverage"],
            fieldPeaks=peaks,
        )
        if not converged:
            out["findings"].append(
                "Load potentials did not converge across successive meshes"
            )
        if ambiguous:
            out["findings"].append(
                "Minimum load voltage is inside the mesh sensitivity band"
            )
        if hot["status"] != "complete":
            out["findings"].append("Bottleneck diagnostics are incomplete")
        incomplete = bool(out["findings"])
        for l in out["loads"]:
            if l["status"] == "issues":
                out["findings"].append(f"{l['id']}: voltage below minimum")
        out["status"] = (
            "incomplete" if incomplete else ("issues" if out["findings"] else "passed")
        )
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        ArithmeticError,
        RuntimeError,
        shapely.errors.GEOSException,
    ) as e:
        out["findings"].append(str(e))
        for load in out["loads"]:
            load["status"] = "incomplete"
    return out
