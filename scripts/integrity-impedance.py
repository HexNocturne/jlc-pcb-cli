"""Quasi-TEM impedance from the actual straight trace cross section (millimetres)."""

import math
from functools import lru_cache

# CODATA vacuum wave impedance. eps0 and light speed cancel in the ratio below.
VACUUM_OHM = 376.730313668
EPS = 1.0e-7
# Equal nominal widths can round differently on native readback. Limit this
# allowance to the symmetric solver, never to clearance or overlap tests.
PAIR_WIDTH_ROUNDING_MM = 1.0e-6


def positive(value, name):
    if isinstance(value, bool):
        raise TypeError(name + " must be numeric")
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise ValueError(name + " must be finite and positive")
    return result


def axis(anchors, first, growth):
    """Mirror a graded grid in every interval; all material and metal edges are nodes."""
    import numpy as np

    anchors = sorted(set(anchors))
    out = [anchors[0]]
    for lo, hi in zip(anchors, anchors[1:]):
        half = (hi - lo) / 2
        count = max(
            1, math.ceil(math.log1p(half * (growth - 1) / first) / math.log(growth))
        )
        weights = np.power(growth, np.arange(count, dtype=float))
        left = half * np.cumsum(weights) / weights.sum()
        out.extend(lo + left)
        out.extend(hi - left[-2::-1] if count > 1 else [])
        out.append(hi)
    return np.array(out)


def capacitance(x, y, er, conductor):
    """Discrete minimum energy for a 1 V excitation; result is C/epsilon0."""
    import numpy as np

    dx, dy = np.diff(x), np.diff(y)
    wx = (np.r_[0, dx] + np.r_[dx, 0]) / 2
    e_dy = er * dy
    gx = ((np.r_[0, e_dy] + np.r_[e_dy, 0]) / 2)[:, None] / dx
    gy = (er / dy)[:, None] * wx
    diag = np.zeros_like(conductor)
    diag[:, :-1] += gx
    diag[:, 1:] += gx
    diag[:-1] += gy
    diag[1:] += gy
    active = np.isnan(conductor)
    values = np.nan_to_num(conductor)

    def apply(v):
        av = diag * v
        av[:, :-1] -= gx * v[:, 1:]
        av[:, 1:] -= gx * v[:, :-1]
        av[:-1] -= gy * v[1:]
        av[1:] -= gy * v[:-1]
        av[~active] = 0
        return av

    # Dirichlet nodes have zero correction. Solve for free voltages with
    # Jacobi-preconditioned conjugate gradients, without a dense field matrix.
    residual = -apply(values)
    pre = residual / diag
    direction = pre.copy()
    rr = np.sum(residual * pre)
    threshold = rr * 1.0e-18
    for _ in range(5000):
        if rr <= threshold:
            break
        ad = apply(direction)
        alpha = rr / np.sum(ad * direction)
        values += alpha * direction
        residual -= alpha * ad
        pre = residual / diag
        rr_new = np.sum(residual * pre)
        direction = pre + (rr_new / rr) * direction
        rr = rr_new
    else:
        raise ValueError("electrostatic solve did not converge")
    return float(
        np.sum(gx * np.diff(values, axis=1) ** 2)
        + np.sum(gy * np.diff(values, axis=0) ** 2)
    )


@lru_cache(maxsize=1024)
def solve(width, gap, thickness, above, below, resolution=14, coat=None):
    """Each side lists (dielectric thickness, Dk) from trace face towards plane.
    Empty side denotes exterior air. Supports equal-width edge-coupled traces.
    """
    import numpy as np

    sides = [sum(d for d, er in side) for side in (above, below) if side]
    h = max(sides)
    scale = min([width] + sides + ([gap] if gap is not None else []))
    split = scale / resolution
    # The enclosure is artificial on open sides. Grow the box for the fine grid.
    far = (24 if resolution < 20 else 40) * max(h, width)
    electrodes = (
        [(-width / 2, width / 2, 1.0)]
        if gap is None
        else [(-gap / 2 - width, -gap / 2, 0.5), (gap / 2, gap / 2 + width, -0.5)]
    )
    edges = [v for left, right, _ in electrodes for v in (left, right)]
    x = axis([min(edges) - far, *edges, max(edges) + far], split, 1.16)
    lower, upper = -thickness / 2, thickness / 2
    # Outside the conductor rectangle, the trace layer is air on an outer
    # layer, or resin on an inner layer. Distinct inner Dk needs a resin Dk.
    side_er = (
        (coat[1] if coat else 1.0)
        if not above or not below
        else (above[0][1] + below[0][1]) / 2
    )
    bands = [(lower, upper, side_er)]
    for side, start, sign in ((above, upper, 1), (below, lower, -1)):
        exterior = (coat, (far, 1.0)) if coat else ((far, 1.0),)
        for distance, er in side or exterior:
            end = start + sign * distance
            bands.append((min(start, end), max(start, end), er))
            start = end
    bands.sort()
    y = axis([v for lo, hi, _ in bands for v in (lo, hi)], split, 1.16)
    mid = (y[1:] + y[:-1]) / 2
    dielectric = np.full(len(mid), np.nan)
    for lo, hi, er in bands:
        dielectric[(mid >= lo) & (mid < hi)] = er
    if not np.isfinite(dielectric).all():
        raise ValueError("unresolved dielectric interface")
    conductor = np.full((len(y), len(x)), np.nan)
    conductor[[0, -1], :] = 0.0
    conductor[:, [0, -1]] = 0.0
    for left, right, v in electrodes:
        sel_x = (x >= left - 1.0e-13) & (x <= right + 1.0e-13)
        sel_y = (y >= lower - 1.0e-13) & (y <= upper + 1.0e-13)
        conductor[np.ix_(sel_y, sel_x)] = v
    c0 = capacitance(x, y, np.ones_like(dielectric), conductor)
    c = (
        c0 * dielectric[0]
        if np.all(dielectric == dielectric[0])
        else capacitance(x, y, dielectric, conductor)
    )
    return VACUUM_OHM / math.sqrt(c * c0)


def stack_section(stack, layer, refs):
    factor = {"mil": 0.0254, "mm": 1.0, "um": 0.001, "µm": 0.001}.get(stack.get("unit"))
    if factor is None:
        raise ValueError("unknown stack unit")
    layers = sorted(
        [x for x in stack["layers"] if x.get("kind") in ("copper", "dielectric")],
        key=lambda x: x["zIndex"],
    )
    ids = [str(x["layerId"]) for x in layers]
    if (
        len(set(ids)) != len(ids)
        or layer not in ids
        or layers[ids.index(layer)]["kind"] != "copper"
    ):
        raise ValueError("missing or ambiguous trace layer")
    idx = ids.index(layer)
    actual = []
    sides = []
    for run in (reversed(layers[:idx]), layers[idx + 1 :]):
        side = []
        for rec in run:
            if rec["kind"] == "copper":
                actual.append(str(rec["layerId"]))
                if not side:
                    raise ValueError("missing dielectric between copper layers")
                break
            side.append(
                (
                    positive(rec["thickness"], "dielectric thickness") * factor,
                    positive(rec["permittivity"], "dielectric Dk"),
                )
            )
        else:
            if side:
                raise ValueError(
                    "outer dielectric cover requires separate cross section"
                )
        sides.append(tuple(side))
    if not actual or len(set(refs)) != len(refs) or set(refs) != set(actual):
        raise ValueError(
            "reference layers must be the immediate copper layers bounding the trace"
        )
    t = positive(layers[idx]["thickness"], "trace copper thickness") * factor
    return t, sides[0], sides[1]


def surface(stack, rule, above, below):
    if above and below:
        return None, "buried"
    if "surfaceCoating" in rule:
        coat = rule["surfaceCoating"]
        if coat == "bare":
            return None, "project-bare"
        return (
            positive(coat["thicknessMm"], "coating thickness"),
            positive(coat["dk"], "coating Dk"),
        ), "project-uniform-coating"
    side = "TOP_SOLDER_MASK" if not above else "BOT_SOLDER_MASK"
    layers = [x for x in stack["layers"] if x.get("layerType") == side]
    if len(layers) != 1:
        return None, "unknown"
    try:
        layer = layers[0]
        factor = {"mil": 0.0254, "mm": 1.0, "um": 0.001, "µm": 0.001}[stack["unit"]]
        return (
            positive(layer["thickness"], "mask thickness") * factor,
            positive(layer["permittivity"], "mask Dk"),
        ), "EDA-uniform-coating"
    except (KeyError, TypeError, ValueError):
        return None, "unknown"


def evidence(snapshot, ids, refs, name):
    missing = []
    for obj in ids:
        for ref in refs:
            e = snapshot.get("referenceEvidence", {}).get(str(obj), {}).get(ref, {})
            if (
                not isinstance(e, dict)
                or e.get("net") != name
                or e.get("continuous") is not True
            ):
                missing.append({"id": obj, "layer": ref, "observed": e})
    return missing


def segment_details(line):
    x, y = map(float, line["a"])
    endx, endy = map(float, line["b"])
    dx, dy = endx - x, endy - y
    length = positive(math.hypot(dx, dy), "segment length")
    return x, y, dx / length, dy / length, length


def project(line, partners):
    """Split at projected partner ends; flag overlaps that admit multiple mates."""
    x, y, ux, uy, length = segment_details(line)
    candidates = []
    cuts = {0.0, length}
    for other in partners:
        if str(other["layer"]) != str(line["layer"]):
            continue
        ox, oy, vx, vy, olength = segment_details(other)
        if abs(ux * vy - uy * vx) > 1.0e-6:
            continue
        start = (ox - x) * ux + (oy - y) * uy
        end = start + olength * (vx * ux + vy * uy)
        lo, hi = max(0.0, min(start, end)), min(length, max(start, end))
        if hi - lo <= EPS:
            continue
        offset = abs((ox - x) * uy - (oy - y) * ux)
        candidates.append((lo, hi, offset, other))
        cuts.update((lo, hi))
    cuts = sorted(cuts)
    for lo, hi in zip(cuts, cuts[1:]):
        if hi - lo <= EPS:
            continue
        active = [c for c in candidates if c[0] < (lo + hi) / 2 < c[1]]
        a, b = [x + lo * ux, y + lo * uy], [x + hi * ux, y + hi * uy]
        yield a, b, active


def one_report(snapshot, rule):
    pair = rule.get("pair")
    names = pair if pair is not None else [rule.get("net")]
    if "net" in rule and pair is not None:
        raise ValueError("choose either net or pair for one rule")
    if (
        not isinstance(names, list)
        or not all(isinstance(n, str) and n for n in names)
        or len(set(names)) != (2 if pair is not None else 1)
        or len(names) != len(set(names))
    ):
        raise ValueError("supply one net or a pair of distinct net names")
    target = positive(rule.get("targetOhm"), "targetOhm")
    tol = positive(rule.get("tolerancePercent"), "tolerancePercent") / 100
    if tol >= 1:
        raise ValueError("tolerancePercent must be below 100")
    low, high = target * (1 - tol), target * (1 + tol)
    ref_net = rule.get("referenceNet")
    if not isinstance(ref_net, str) or not ref_net:
        raise ValueError("referenceNet required")
    rows = []
    lines_by_net = []
    for name in names:
        valid = []
        for line in snapshot.get("lines", []):
            if line.get("net") != name:
                continue
            try:
                segment_details(line)
                positive(line.get("widthMm"), "trace width")
                if not line.get("id") or line.get("layer") is None:
                    raise ValueError("missing trace id/layer")
                valid.append(line)
            except (KeyError, TypeError, ValueError) as exc:
                rows.append(dict(line, status="incomplete", reason=str(exc)))
        if not valid:
            rows.append(
                {
                    "net": name,
                    "status": "incomplete",
                    "reason": "no valid straight traces",
                }
            )
        lines_by_net.append(valid)
    for obj in [*snapshot.get("unsupported", []), *snapshot.get("vias", [])]:
        if obj.get("net") in names or (
            not obj.get("net") and obj in snapshot.get("unsupported", [])
        ):
            rows.append(
                dict(
                    obj,
                    status="incomplete",
                    reason="transition or unsupported primitive lacks a 3-D cross section",
                )
            )

    def assess(line, partner, a, b, spacing):
        ids = [line["id"]] + ([partner["id"]] if partner else [])
        width = float(line["widthMm"])
        layer = str(line["layer"])
        row = {
            "net": line["net"],
            "ids": ids,
            "layer": line["layer"],
            "a": a,
            "b": b,
            "widthMm": width,
        }
        rows.append(row)
        try:
            if partner:
                row["pairWidthMm"] = float(partner["widthMm"])
                row["edgeGapMm"] = spacing
                if spacing <= EPS:
                    row.update(
                        status="issues",
                        reason="differential copper overlaps or touches",
                    )
                    return
                difference = abs(row["pairWidthMm"] - width)
                if difference > PAIR_WIDTH_ROUNDING_MM:
                    raise ValueError("unequal-width pair requires mixed-mode analysis")
                if difference > EPS:
                    width = (width + row["pairWidthMm"]) / 2
                    row["symmetricModelWidthMm"] = width
            refs = [str(r) for r in rule["references"][layer]]
            t, above, below = stack_section(snapshot["stack"], layer, refs)
            row.update(
                referenceLayers=refs, copperThicknessMm=t, above=above, below=below
            )
            if partner:
                highest = max(sum(d for d, _ in side) for side in (above, below))
                # Match the lateral window inspected by the CAM pair-corridor check.
                if spacing > 10 * highest:
                    raise ValueError(
                        "pair separation outside CAM-verified coupling corridor"
                    )
            gaps = evidence(snapshot, ids, refs, ref_net)
            coat, source = surface(snapshot["stack"], rule, above, below)
            row["coating"] = {"source": source}
            if coat:
                row["coating"].update(thicknessMm=coat[0], dk=coat[1])
            if above and below and above[0][1] != below[0][1]:
                row["resinDkAssumption"] = (above[0][1] + below[0][1]) / 2
            coarse = solve(width, spacing, t, above, below, 14, coat)
            fine = solve(width, spacing, t, above, below, 26, coat)
            # Mesh and box sensitivity; the 1% floor is a screening margin,
            # not a fabrication tolerance or a rigorous bound on the fields.
            margin = max(0.01 * fine, 2 * abs(coarse - fine))
            row.update(estimatedOhm=round(fine, 3), numericalMarginOhm=round(margin, 3))
            if any(
                isinstance(g["observed"], dict)
                and g["observed"].get("net") == ref_net
                and g["observed"].get("continuous") is False
                for g in gaps
            ):
                row.update(
                    status="issues",
                    reason="reference plane has a confirmed interruption",
                    referenceGaps=gaps,
                )
            elif gaps:
                row.update(
                    status="incomplete",
                    reason="continuous named reference plane unverified",
                    referenceGaps=gaps,
                )
            elif source == "unknown":
                row.update(
                    status="incomplete",
                    reason="unknown exterior soldermask; bare-copper estimate only",
                )
            elif abs(fine - coarse) > 0.025 * fine:
                row.update(
                    status="incomplete", reason="mesh refinement has not converged"
                )
            elif fine + margin < low or fine - margin > high:
                row.update(status="issues", reason="impedance outside tolerance")
            elif fine - margin < low or fine + margin > high:
                row.update(
                    status="incomplete",
                    reason="numerical margin crosses tolerance boundary",
                )
            else:
                row["status"] = "passed"
        except (
            KeyError,
            TypeError,
            ValueError,
            ImportError,
            OverflowError,
            AttributeError,
        ) as exc:
            row.update(status="incomplete", reason=str(exc))

    if pair is None:
        for line in lines_by_net[0]:
            assess(line, None, line["a"], line["b"], None)
    else:
        # Validate both legs: an unpaired negative tail must appear even when
        # all positive sections had partners. Solve each matched span once.
        for i, group in enumerate(lines_by_net):
            for line in group:
                for a, b, mates in project(line, lines_by_net[1 - i]):
                    if len(mates) != 1:
                        rows.append(
                            {
                                "net": line["net"],
                                "ids": [line["id"]],
                                "layer": line["layer"],
                                "a": a,
                                "b": b,
                                "status": "incomplete",
                                "reason": "ambiguous parallel partner"
                                if mates
                                else "no overlapping parallel partner",
                            }
                        )
                    elif i == 0:
                        _, _, offset, partner = mates[0]
                        gap = round(
                            offset
                            - (float(line["widthMm"]) + float(partner["widthMm"])) / 2,
                            10,
                        )
                        assess(line, partner, a, b, gap)

    def distinct(key):
        return sorted({round(r[key], 8) for r in rows if key in r})

    junctions = {}
    for row in rows:
        if "widthMm" not in row or "a" not in row:
            continue
        for point in [row["a"], row["b"]]:
            key = (str(row["layer"]), *(round(v, 7) for v in point))
            junctions.setdefault(key, []).append(row)
    changes = []
    for (layer, x, y), group in junctions.items():
        widths = sorted({r["widthMm"] for r in group})
        gaps = sorted({r["edgeGapMm"] for r in group if "edgeGapMm" in r})
        if len(widths) > 1 or len(gaps) > 1:
            changes.append(
                {
                    "layer": layer,
                    "at": [x, y],
                    "widthsMm": widths,
                    "edgeGapsMm": gaps,
                    "ids": sorted({i for r in group for i in r.get("ids", [])}),
                }
            )
    statuses = {row["status"] for row in rows}
    return {
        "nets": names,
        "targetOhm": target,
        "tolerancePercent": tol * 100,
        "status": "issues"
        if "issues" in statuses
        else "incomplete"
        if "incomplete" in statuses
        else "passed",
        "widthsMm": distinct("widthMm"),
        "edgeGapsMm": distinct("edgeGapMm"),
        "geometryChanges": changes,
        "sections": rows,
    }


def analyze(snapshot, spec):
    reports = []
    for rule in spec:
        try:
            reports.append(one_report(snapshot, rule))
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            reports.append(
                {
                    "status": "incomplete",
                    "rule": rule,
                    "reason": str(exc),
                    "sections": [],
                }
            )
    return reports
