"""DC drop in constant-width copper tracks and ordinary plated through vias.

Surface pad centers may be ideal source/load terminals. Ignore pad spreading and
contact resistance. Plane current, return-path losses and temperature rise are
outside this model. Snapshot collectors must list unmodeled copper in unsupported.
"""

import math
from collections import defaultdict
from dataclasses import dataclass


COPPER_RHO_20 = 1.7241e-5  # ohm mm
COPPER_ALPHA = 0.00393  # per degree Celsius
EPS = 1e-7  # mm, geometric round-off only


def number(value, label, positive=False):
    if (
        isinstance(value, bool)
        or not isinstance(value, (float, int))
        or not math.isfinite(value)
    ):
        raise ValueError(f"{label} 必须为有限数值")
    if positive and value <= 0:
        raise ValueError(f"{label} 必须大于零")
    return float(value)


def copper_layers(stack, need_barrels):
    scale = {"mm": 1, "mil": 0.0254, "um": 0.001}.get(stack.get("unit"))
    if scale is None:
        raise ValueError("叠层厚度单位缺失或未知")
    physical = [l for l in stack["layers"] if l["kind"] in ("copper", "dielectric")]
    if need_barrels and len({l["zIndex"] for l in physical}) != len(physical):
        raise ValueError("过孔跨层顺序不唯一")
    result = {}
    z = 0.0
    was_copper = False
    for layer in sorted(physical, key=lambda l: l["zIndex"]):
        copper = layer["kind"] == "copper"
        if copper or need_barrels:
            t = scale * number(layer["thickness"], "叠层厚度", positive=True)
            if copper:
                if layer["layerId"] in result or (need_barrels and was_copper):
                    raise ValueError("铜层重复或缺少层间介质")
                result[layer["layerId"]] = t, z + t / 2
            z += t
        was_copper = copper
    if not result or (need_barrels and len(result) < 2):
        raise ValueError("可用铜层不足")
    return result


def point(x, y):
    return (round(number(x, "X"), 7), round(number(y, "Y"), 7))


def cross(a, b):
    return a[0] * b[1] - a[1] * b[0]


def delta(a, b):
    return (a[0] - b[0], a[1] - b[1])


@dataclass
class Track:
    id: str
    layer: int
    a: tuple
    b: tuple
    width: float
    length: float
    cuts: set

    def along(self, p):
        d = delta(self.b, self.a)
        q = delta(p, self.a)
        return (d[0] * q[0] + d[1] * q[1]) / self.length

    def contains(self, p):
        return (
            abs(cross(delta(self.b, self.a), delta(p, self.a))) <= EPS * self.length
            and -EPS <= self.along(p) <= self.length + EPS
        )

    def distance(self, p):
        u = min(max(self.along(p) / self.length, 0), 1)
        d = delta(self.b, self.a)
        return math.dist(p, (self.a[0] + u * d[0], self.a[1] + u * d[1]))


def split_junctions(a, b):
    """Return a coverage gap when copper cannot be represented as a centerline junction."""
    contacts = {p for p in (a.a, a.b, b.a, b.b) if a.contains(p) and b.contains(p)}
    if len(contacts) > 1:
        return "同层中心线重叠，无法唯一分配截面积"
    if contacts:
        a.cuts.update(contacts)
        b.cuts.update(contacts)
        return
    v, w = delta(a.b, a.a), delta(b.b, b.a)
    determinant = cross(v, w)
    if abs(determinant) > 1e-14 * a.length * b.length:
        difference = delta(b.a, a.a)
        u, t = cross(difference, w) / determinant, cross(difference, v) / determinant
        if 0 < u < 1 and 0 < t < 1:
            junction = point(a.a[0] + u * v[0], a.a[1] + u * v[1])
            a.cuts.add(junction)
            b.cuts.add(junction)
            return
    if (
        min(a.distance(b.a), a.distance(b.b), b.distance(a.a), b.distance(a.b))
        <= (a.width + b.width) / 2 + EPS
    ):
        return "铜边接触但中心线不相交，需铜面求解"


def solve(adj, fixed, sinks):
    """Solve grounded conductance Laplacian for voltage drop using diagonally scaled CG."""
    unknown = [n for n in adj if n not in fixed]
    index = {n: i for i, n in enumerate(unknown)}
    d = [sum(adj[n].values()) for n in unknown]
    links = [[(index[p], g) for p, g in adj[n].items() if p in index] for n in unknown]

    def apply(y):
        return [
            d[i] * y[i] - sum(g * y[j] for j, g in row) for i, row in enumerate(links)
        ]

    def dot(a, b):
        return math.fsum(x * y for x, y in zip(a, b))

    b = [sinks.get(n, 0) for n in unknown]
    x = [0.0] * len(b)
    r = b.copy()
    z = [s / g for s, g in zip(r, d)]
    direction = z.copy()
    rz = dot(r, z)
    tolerance = max(1e-16, sum(b) * 1e-10)
    for _ in range(4 * len(b) + 32):
        if max(map(abs, r), default=0) <= tolerance:
            break
        ad = apply(direction)
        denominator = dot(direction, ad)
        if denominator <= 0:
            raise ValueError("导纳矩阵病态，无法验证 KCL")
        alpha = rz / denominator
        x = [v + alpha * p for v, p in zip(x, direction)]
        r = [v - alpha * p for v, p in zip(r, ad)]
        z = [s / g for s, g in zip(r, d)]
        new_rz = dot(r, z)
        direction = [s + new_rz / rz * p for s, p in zip(z, direction)]
        rz = new_rz
    residual = max((abs(y - v) for y, v in zip(apply(x), b)), default=0)
    if (
        not math.isfinite(residual)
        or residual > 10 * tolerance
        or not all(math.isfinite(v) for v in x)
    ):
        raise ValueError("KCL 电流残差超限")
    return {**dict.fromkeys(fixed, 0.0), **dict(zip(unknown, x))}, residual


def analyze_net(snapshot, rule, report):
    net = rule["net"]
    findings = report["findings"]

    def flag(code, message, obj=None, layer=None, xy=None):
        obj = obj or {}
        location = xy or obj.get("a", (obj.get("x"), obj.get("y")))
        findings.append(
            {
                "code": code,
                "message": message,
                "id": obj.get("id"),
                "layer": obj.get("layer", layer),
                "x": location[0],
                "y": location[1],
            }
        )

    lines = [l for l in snapshot["lines"] if l["net"] == net]
    vias = [v for v in snapshot["vias"] if v["net"] == net]
    for obj in snapshot["unsupported"]:
        if obj.get("net") in (net, "", None):
            flag("unsupported", "未建模图元 " + str(obj.get("type")), obj)
    layers = copper_layers(snapshot["stack"], bool(vias))
    temp = number(rule.get("temperatureC", 20), "temperatureC")
    rho = COPPER_RHO_20 * (1 + COPPER_ALPHA * (temp - 20))
    if rho <= 0 or temp < -55 or temp > 150:
        raise ValueError("铜电阻率近似的温度范围为 −55 至 150 °C")
    budget = number(rule["maxDropMv"], "maxDropMv")
    if budget < 0:
        raise ValueError("压降预算必须非负")
    fixed, sinks = {}, defaultdict(float)
    source_v = None
    terminals = []
    load_specs = []
    for group in ("sources", "loads"):
        if not rule[group]:
            raise ValueError("必须同时提供电源及负载")
        for obj in rule[group]:
            pos = point(obj["x"], obj["y"])
            node = (obj["layer"], *pos)
            terminals.append((node, obj))
            if group == "sources":
                voltage = number(obj["voltageV"], "voltageV")
                if source_v is not None and voltage != source_v:
                    raise ValueError("仅支持多个等电位理想电源")
                source_v = voltage
                fixed[node] = voltage
            else:
                current = number(obj["currentA"], "currentA", positive=True)
                sinks[node] += current
                load_specs.append((node, obj, current))
    tracks = defaultdict(list)
    attach = defaultdict(set)
    for n, _ in terminals:
        attach[n[0]].add(n[1:])
    edges = []
    via_positions = set()
    for v in vias:
        pos = point(v["x"], v["y"])
        if pos in via_positions:
            flag("via-overlap", "同一位置存在多个通孔，无法唯一确定孔壁截面", v, xy=pos)
            continue
        via_positions.add(pos)
        if v.get("viaType") != 0:
            flag("via-type", "仅支持普通金属化通孔（viaType=0）", v, xy=pos)
            continue
        if rule.get("viaPlatingMm") is None:
            flag("via-plating", "存在过孔，需提供成品孔壁铜厚 viaPlatingMm", v, xy=pos)
            continue
        plating = number(rule["viaPlatingMm"], "viaPlatingMm", positive=True)
        hole = number(v["holeMm"], "holeMm", positive=True)
        area = math.pi * plating * (hole + plating)
        for layer in layers:
            attach[layer].add(pos)
        for u, w in zip(layers, list(layers)[1:]):
            resistance = rho * (layers[w][1] - layers[u][1]) / area
            edges.append((v["id"], "via", (u, *pos), (w, *pos), resistance))
    for l in lines:
        a, b = point(*l["a"]), point(*l["b"])
        length = math.dist(a, b)
        if length <= EPS or l["layer"] not in layers:
            flag("track-geometry", "线段长度或所在铜层无法验证", l)
            continue
        width = number(l["widthMm"], "widthMm", positive=True)
        tr = Track(l["id"], l["layer"], a, b, width, length, {a, b})
        tr.cuts.update(p for p in attach[tr.layer] if tr.contains(p))
        tracks[tr.layer].append(tr)
    for layer, paths in tracks.items():
        # Sweep broad-phase bounds before testing centerline junctions and edge contacts.
        pending = []
        for tr in sorted(paths, key=lambda t: min(t.a[0], t.b[0]) - t.width / 2):
            left = min(tr.a[0], tr.b[0]) - tr.width / 2
            pending = [
                p for p in pending if max(p.a[0], p.b[0]) + p.width / 2 + EPS >= left
            ]
            for other in pending:
                issue = split_junctions(tr, other)
                if issue:
                    flag(
                        "track-overlap",
                        f"{issue}（{other.id}）",
                        {"id": tr.id},
                        layer,
                        tr.a,
                    )
            pending.append(tr)
        for tr in paths:
            cuts = sorted(tr.cuts, key=tr.along)
            for a, b in zip(cuts, cuts[1:]):
                resistance = rho * math.dist(a, b) / (layers[layer][0] * tr.width)
                edges.append((tr.id, "trace", (layer, *a), (layer, *b), resistance))
    adj = defaultdict(lambda: defaultdict(float))
    object_ids = defaultdict(set)
    for ident, _, a, b, resistance in edges:
        adj[a][b] += 1 / resistance
        adj[b][a] += 1 / resistance
        object_ids[a].add(ident)
        object_ids[b].add(ident)
    for node, obj in terminals:
        if node not in adj:
            flag("terminal-detached", "电源或负载坐标未落在该层的导体中心线上", obj)
    reachable = set(fixed).intersection(adj)
    todo = list(reachable)
    while todo:
        for n in adj[todo.pop()]:
            if n not in reachable:
                reachable.add(n)
                todo.append(n)
    if len(reachable) < len(adj):
        for ident, _, a, b, _ in edges:
            if a not in reachable:
                flag(
                    "isolated-copper",
                    "该导体无法连接至任何已定义电源",
                    {"id": ident},
                    a[0],
                    a[1:],
                )
        for node, obj, _ in load_specs:
            if node in adj and node not in reachable:
                flag("isolated-load", "该负载无可验证的电源路径", obj)
    if findings:
        return
    drop, residual = solve(adj, fixed, sinks)
    report.update(temperatureC=temp, kclResidualA=residual, maxDropMv=budget)
    for node in fixed:
        supplied = sinks[node] + math.fsum(g * drop[p] for p, g in adj[node].items())
        report["sources"].append(
            {
                "layer": node[0],
                "x": node[1],
                "y": node[2],
                "voltageV": source_v,
                "connectedIds": sorted(object_ids[node], key=str),
                "suppliedA": supplied,
            }
        )
    for ident, kind, a, b, resistance in edges:
        da, db = 1000 * drop[a], 1000 * drop[b]
        if max(da, db) > budget + 1e-9:
            # The voltage is affine on an untapped uniform trace or barrel section.
            lo, hi = 0.0, 1.0
            if min(da, db) <= budget:
                at = (budget - da) / (db - da)
                if da < db:
                    lo = at
                else:
                    hi = at

            def location(t):
                return [a[i] + t * (b[i] - a[i]) for i in (1, 2)]

            report["overBudgetSpans"].append(
                {
                    "id": ident,
                    "type": kind,
                    "layer": a[0],
                    "toLayer": b[0],
                    "a": location(lo),
                    "b": location(hi),
                    "fraction": [lo, hi],
                    "dropMv": [da + lo * (db - da), da + hi * (db - da)],
                }
            )
        report["branches"].append(
            {
                "id": ident,
                "type": kind,
                "layer": a[0],
                "toLayer": b[0],
                "a": list(a[1:]),
                "b": list(b[1:]),
                "resistanceOhm": resistance,
                "currentA": (drop[b] - drop[a]) / resistance,
            }
        )
    for node, obj, current in load_specs:
        mv = 1000 * drop[node]
        connected = sorted(object_ids[node], key=str)
        ident = obj.get("id") or connected[0]
        report["loads"].append(
            {
                "id": ident,
                "connectedIds": connected,
                "layer": node[0],
                "x": node[1],
                "y": node[2],
                "dropMv": mv,
                "currentA": current,
                "voltageV": source_v - drop[node],
            }
        )
        if mv > budget + 1e-9:
            flag(
                "drop-exceeded",
                f"压降 {mv:.6g} mV 超出预算 {budget:g} mV",
                dict(obj, id=ident),
            )
            findings[-1]["connectedIds"] = connected
    report["worstDropMv"] = max(l["dropMv"] for l in report["loads"])
    report["status"] = "issues" if findings else "passed"


def analyze(snapshot, spec):
    """Return a separate coverage-qualified DC report for each named rail in spec."""
    reports = []
    for rule in spec:
        report = {
            "net": rule.get("net"),
            "status": "incomplete",
            "findings": [],
            "branches": [],
            "sources": [],
            "loads": [],
            "overBudgetSpans": [],
            "worstDropMv": None,
        }
        try:
            if not report["net"]:
                raise ValueError("需指定电源网络名称")
            analyze_net(snapshot, rule, report)
        except (KeyError, IndexError, TypeError, ValueError, ArithmeticError) as err:
            report["findings"].append(
                {
                    "code": "model-input",
                    "message": str(err),
                    "id": None,
                    "layer": None,
                    "x": None,
                    "y": None,
                }
            )
        reports.append(report)
    return reports
