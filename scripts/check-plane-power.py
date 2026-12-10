"""Read actual LCEDA copper, then solve paired DC supply and return sheets on a 4/6-layer PCB."""

import argparse
import copy
import hashlib
import json
import math
import os
import runpy
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ASSUMPTIONS = [
    "Gerber 最终正负铜图按板框裁切，扣除钻孔/开槽；用 IPC-D-356A 判定铜岛网络，坐标单位 mm。",
    "每层采用叠层标称铜厚、均匀温度及各向同性铜电阻率的二维导电片。热焊盘、铜桥、分割与并行路径沿实际铜形参与求解。",
    "贯通圆形金属化孔按成品内径、给定均匀孔壁镀铜厚度和实际接铜层之间的高度建模。盲埋孔、载流的镀槽及未知镀层需另建模型。",
    "一个理想稳压源，加上各负载从供电端流入对应地端的指定恒流。端口半径描述有限接触区。电压基准为源端地；实得电压为负载正端减负端。",
    "结果为静态标称值。连接器触点、封装与焊点电阻、源的负载调整率、自热、瞬态与频率效应未计入。局部瓶颈用于定位，不代表温升或允许载流量。",
]


def read_module(name):
    return runpy.run_path(str(HERE / name))


def number(value, name):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError(name + " 须为有限数")
    return value


def validate(spec):
    if not isinstance(spec, dict):
        raise ValueError("工况应为 JSON 对象")
    source = spec["source"]
    pos, neg = source["positive"]["net"], source["negative"]["net"]
    if not all(isinstance(n, str) and n.strip() for n in (pos, neg)) or pos == neg:
        raise ValueError("供电与回流须为不同的具名网络")
    if number(source["voltageV"], "source.voltageV") <= 0:
        raise ValueError("电源电压须为正")
    if not isinstance(spec["loads"], list) or not spec["loads"]:
        raise ValueError("需指定负载")
    ids = set()
    for load in spec["loads"]:
        if (
            not isinstance(load["id"], str)
            or not load["id"].strip()
            or load["id"] in ids
        ):
            raise ValueError("负载需有唯一名称")
        ids.add(load["id"])
        if number(load["currentA"], "currentA") < 0:
            raise ValueError("负载恒流值须非负")
        if load.get("minVoltageV") is not None:
            number(load["minVoltageV"], "minVoltageV")
    for device in [source, *spec["loads"]]:
        for side, net in (("positive", pos), ("negative", neg)):
            port = device[side]
            if port["net"] != net:
                raise ValueError("端口网络与所选源的极性不符")
            if number(port["radiusMm"], "radiusMm") <= 0:
                raise ValueError("须提供正接触半径")
    return [pos, neg]


def bind_ports(spec, pads, layers):
    used = copy.deepcopy(spec)
    used.setdefault("meshMm", 0.3)
    used.setdefault("temperatureC", 20)
    for dev in [used["source"], *used["loads"]]:
        for polarity in ("positive", "negative"):
            port = dev[polarity]
            if "ref" in port or "pin" in port:
                matches = [
                    p
                    for p in pads
                    if p["net"] == port["net"]
                    and p["ref"] == port.get("ref")
                    and str(p["pin"]) == str(port.get("pin"))
                ]
                if len(matches) != 1:
                    raise ValueError(f"无法唯一匹配网络与焊盘 {port}")
                pad = matches[0]
                for key in ("x", "y", "layer"):
                    if key == "layer" and pad[key] == 12:
                        continue
                    if key in port and not math.isclose(
                        number(port[key], key), pad[key], abs_tol=1e-5
                    ):
                        raise ValueError(f"指定坐标或层与焊盘不符 {port}")
                    port[key] = pad[key]
                port["padId"] = pad["id"]
            number(port["x"], "端口 x")
            number(port["y"], "端口 y")
            if port.get("layer") not in layers:
                raise ValueError(f"须指定有效端口铜层 {port}")
    return used


def cam_model(snap, nets, layers, report, geometry=None, *, omit_ground_slots=False):
    from shapely.ops import unary_union
    from shapely.geometry import Point

    layer_ids = list(layers)
    exts = [".gtl", *[f".g{i}" for i in range(1, len(layers) - 1)], ".gbl"]
    ids = dict(zip(exts, layer_ids))
    planes = {}
    barrels = []
    conflicts = []
    layer_areas = []
    unmatched = 0
    omitted_slots = []
    checked_ports = []
    bound = report.get("resolvedSpec")
    ports = [
        (device.get("id", "source"), side, device[side])
        for device in ([bound["source"], *bound["loads"]] if bound else [])
        for side in ("positive", "negative")
    ]

    def boundaries(board, drills):
        geometry.update(board=board, drills=drills, occupied={}, copper=planes)

    def collect(ext, islands):
        nonlocal unmatched
        if geometry is not None:
            geometry["occupied"][ids[ext]] = unary_union(
                [shape for shape, _ in islands]
            )
        groups = {net: [] for net in nets}
        for geom, labels in islands:
            if not labels:
                unmatched += 1
            if len(labels) > 1 and set(labels).intersection(nets):
                p = geom.representative_point()
                conflicts.append(
                    {
                        "code": "net-conflict",
                        "nets": list(labels),
                        "layer": ids[ext],
                        "x": p.x,
                        "y": p.y,
                    }
                )
            if len(labels) == 1 and labels[0] in groups:
                groups[labels[0]].append(geom)
        for name, side, port in ports:
            if port["layer"] != ids[ext]:
                continue
            point = Point(port["x"], port["y"])
            disk = point.buffer(port["radiusMm"], quad_segs=24)
            for geom, labels in islands:
                if labels == (port["net"],) or not geom.intersects(disk):
                    continue
                if geom.intersection(disk).area > 1e-10:
                    conflicts.append(
                        {
                            "code": "contact-overlaps-other-copper",
                            "device": name,
                            "side": side,
                            "net": port["net"],
                            "otherNets": labels,
                            "layer": ids[ext],
                            "x": port["x"],
                            "y": port["y"],
                        }
                    )
                    break
        for net, shapes in groups.items():
            if shapes:
                geom = unary_union(shapes)
                planes[net, ids[ext]] = geom
                layer_areas.append(
                    {
                        "net": net,
                        "layer": ids[ext],
                        "areaMm2": geom.area,
                        "islands": len(shapes),
                    }
                )

    unique_holes = {}

    def barrel(shape, circle, contacts, labels):
        if len(labels) != 1 or labels[0] not in nets:
            return
        loc = shape.centroid
        if circle is None:
            if len(contacts) > 1:
                if (
                    omit_ground_slots
                    and labels == ("GND",)
                    and not any(
                        shape.intersects(
                            Point(port["x"], port["y"]).buffer(port["radiusMm"])
                        )
                        for _, _, port in ports
                    )
                ):
                    omitted_slots.append(
                        {
                            "net": "GND",
                            "x": loc.x,
                            "y": loc.y,
                            "layers": [ids[c] for c in contacts],
                        }
                    )
                    return
                conflicts.append(
                    {
                        "code": "unsupported-plated-slot",
                        "net": labels[0],
                        "x": loc.x,
                        "y": loc.y,
                    }
                )
            return
        x, y, d = circle
        # LCEDA can include the same physical via in an aggregate and a via-only drill file.
        key = (round(x, 6), round(y, 6))
        if key in unique_holes:
            other = unique_holes[key]
            if (
                abs(d - other["holeMm"]) > 1e-6
                or labels[0] != other["net"]
                or [ids[c] for c in contacts] != other["layers"]
            ):
                conflicts.append({"code": "conflicting-drill-records", "x": x, "y": y})
            other["camRecords"] += 1
            return
        h = {
            "id": f"drill-{len(barrels) + 1}",
            "net": labels[0],
            "x": x,
            "y": y,
            "holeMm": d,
            "layers": [ids[c] for c in contacts],
            "camRecords": 1,
        }
        unique_holes[key] = h
        barrels.append(h)

    dfm, hashes, notes = read_module("integrity-reference.py")["read_cam"](
        snap["cam"], exts, collect, barrel, boundaries if geometry is not None else None
    )
    if geometry is not None:
        geometry["dfmIssues"] = dfm["issues"]
    # Cross-check drill identities from the native editor. PTH component pads can
    # be valid CAM barrels even if they have no native via primitive.
    for v in snap["vias"]:
        near = [
            h
            for h in barrels
            if h["net"] == v["net"]
            and math.hypot(h["x"] - v["x"], h["y"] - v["y"]) < 0.003
            and abs(h["holeMm"] - v["holeMm"]) < 0.004
        ]
        if v["viaType"] not in (0, 2) or len(near) != 1 or "primitiveId" in near[0]:
            conflicts.append(
                {
                    "code": "via-unverified",
                    "id": v["id"],
                    "net": v["net"],
                    "x": v["x"],
                    "y": v["y"],
                }
            )
        else:
            near[0].update(id=v["id"], primitiveId=v["id"])
    # A Via-subset hit that lacks an IPC label can still be assigned to the
    # requested rail by the source via ID already matched to this CAM barrel.
    rail_holes = {
        (round(h["x"], 6), round(h["y"], 6)): h for h in barrels if "primitiveId" in h
    }
    for issue in dfm["issues"]:
        if issue["code"] == "VIA_IPC_MISSING":
            hole = rail_holes.get(tuple(round(v, 6) for v in issue["positionMm"]))
            if hole is not None:
                conflicts.append(
                    {**issue, "net": hole["net"], "id": hole["primitiveId"]}
                )
            continue
        affects_net = issue.get("net") in nets or bool(
            set(issue.get("nets", [])) & set(nets)
        )
        if affects_net and (
            issue["code"]
            in {"OPEN", "MISSING_CONTACT", "AMBIGUOUS_CONTACT", "VIA_IPC_DUPLICATE"}
            or issue["code"].startswith("VIA_DRILL_")
        ):
            conflicts.append(issue)
    for name, side, port in ports:
        point = Point(port["x"], port["y"])
        shape = planes.get((port["net"], port["layer"]))
        disk = point.buffer(port["radiusMm"], quad_segs=24)
        area = disk.intersection(shape).area if shape is not None else 0.0
        on_barrel = any(
            h["net"] == port["net"]
            and port["layer"] in h["layers"]
            and math.hypot(h["x"] - point.x, h["y"] - point.y)
            < h["holeMm"] / 2 + 0.00001
            for h in barrels
        )
        if area <= 1e-12 or not (shape.covers(point) or on_barrel):
            conflicts.append(
                {"code": "terminal-off-copper", "device": name, "side": side, **port}
            )
        checked_ports.append(
            {
                "device": name,
                "side": side,
                "net": port["net"],
                "layer": port["layer"],
                "x": point.x,
                "y": point.y,
                "contactAreaMm2": area,
                "copperFractionOfDisk": area / disk.area,
            }
        )
    for net in nets:
        if not any(key[0] == net for key in planes):
            conflicts.append({"code": "no-identified-copper", "net": net})
    report["coverage"] = {
        "layerCount": len(layer_ids),
        "copperLayers": [{"id": k, **v} for k, v in layers.items()],
        "copper": layer_areas,
        "barrels": barrels,
        "terminalChecks": checked_ports,
        "unlabelledIslandsOnBoard": unmatched,
        "ipcElectricalPoints": dfm["coverage"]["testPoints"],
        "fileSha256": hashes,
        "parserNotes": notes,
        "camIssuesOnRequestedNets": conflicts,
    }
    if omit_ground_slots:
        report["coverage"]["omittedParallelGroundSlotBarrels"] = omitted_slots
    if conflicts:
        report["findings"] = [
            f"{i['device']}.{i['side']}: {i['code']}"
            if "device" in i
            else f"{i.get('net', i.get('nets', ''))}: {i['code']}"
            for i in conflicts
        ]
    if conflicts:
        raise ValueError(
            "目标网络的生产铜形、连续性或孔壁不能完整确认，见 coverage.camIssuesOnRequestedNets"
        )
    return planes, [b for b in barrels if len(b["layers"]) >= 2]


def inspect(opt, report, geometry=None):
    def invalid(value):
        raise ValueError(f"无效数值 {value}")

    raw = opt.spec.read_bytes()
    spec = json.loads(raw, parse_constant=invalid)
    nets = validate(spec)
    report.update(inputSpec=spec, specSha256=hashlib.sha256(raw).hexdigest())
    snap = read_module("repair-pcb.py")["invoke"](
        opt,
        (HERE / "read-integrity.js").read_text(),
        {"nets": nets, "powerNets": nets, "needCam": True},
    )
    stack = snap["stack"]
    report.update(documentUuid=snap["documentUuid"], stack=stack)
    if not snap["cam"]:
        raise ValueError(snap.get("camError") or "缺少生产文件")
    centers = read_module("integrity-power.py")["copper_layers"](stack, True)
    if len(centers) not in (4, 6):
        raise ValueError("本模式支持四层与六层板")
    layers = {k: {"thicknessMm": t, "zMm": z} for k, (t, z) in centers.items()}
    spec = bind_ports(spec, snap["pads"], layers)
    report["resolvedSpec"] = spec
    planes, barrels = cam_model(snap, nets, layers, report, geometry)
    compute(planes, layers, barrels, spec, report)
    if opt.map and report.get("loads") and report.get("refinements"):
        read_module("plane-map.py")["render"](planes, report, opt.map)
        report["mapFile"] = opt.map.name


def mesh_worker():
    from shapely import from_wkb

    job = json.load(sys.stdin)
    shapes = {
        (net, layer): from_wkb(bytes.fromhex(wkb)) for net, layer, wkb in job["sheets"]
    }
    result = read_module("plane-mesh.py")["solve"](
        shapes, dict(job["layers"]), job["barrels"], job["spec"]
    )
    print(json.dumps(result, allow_nan=False))


def compute(planes, layers, barrels, spec, report):
    # Keep the native triangulator and sparse solver outside the CLI/report process.
    job = {
        "sheets": [
            [net, layer, shape.wkb_hex] for (net, layer), shape in planes.items()
        ],
        "layers": list(layers.items()),
        "barrels": barrels,
        "spec": spec,
    }
    worker = subprocess.run(
        [
            sys.executable,
            "-W",
            "error::RuntimeWarning",
            str(Path(__file__).resolve()),
            "--solve-stdin",
        ],
        input=json.dumps(job, allow_nan=False),
        capture_output=True,
        text=True,
    )
    if worker.returncode:
        raise ValueError(
            f"网格求解进程未正常完成 ({worker.returncode}) " + worker.stderr[-800:]
        )
    solved = json.loads(worker.stdout)
    report.update(
        status=solved["status"],
        findings=solved["findings"],
        refinements=solved["refinements"],
        kclResidualA=solved.get("kclResidualA"),
        viaSegments=solved["viaSegments"],
        viaDissipation=solved.get("viaDissipation", []),
        fieldCoverage=solved.get("diagnosticsCoverage", solved.get("coverage", {})),
        fieldPeaks=solved.get("fieldPeaks", []),
    )
    for load in solved["loads"]:
        request = next(r for r in spec["loads"] if r["id"] == load["id"])
        p, n = load["positiveVoltageV"], load["negativeVoltageV"]
        entry = {
            "id": load["id"],
            "positive": request["positive"],
            "negative": request["negative"],
            "currentA": load["currentA"],
            "minVoltageV": load["minVoltageV"],
            "positiveV": p,
            "negativeV": n,
            "deliveredV": load["terminalVoltageV"],
            "supplyDropMv": 1000 * (spec["source"]["voltageV"] - p),
            "returnRiseMv": 1000 * n,
            "loopDropMv": load["dropMv"],
            "meshSensitivityMv": load.get("meshSensitivityMv"),
        }
        entry["status"] = load.get("status", "incomplete")
        entry["decisionMarginMv"] = load.get("decisionMarginMv")
        entry["meshConverged"] = load.get("meshConverged")
        report["loads"].append(entry)
    via_totals = {}
    for seg in sorted(
        report["viaSegments"], key=lambda s: layers[s["fromLayer"]]["zMm"]
    ):
        key = seg["id"]
        if key not in via_totals:
            via_totals[key] = {
                "id": key,
                "net": seg["net"],
                "x": seg["x"],
                "y": seg["y"],
                "voltageOffsetsMv": [0.0],
                "peakAbsCurrentA": 0.0,
                "dissipationMw": 0.0,
            }
        via = via_totals[key]
        via["voltageOffsetsMv"].append(via["voltageOffsetsMv"][-1] - seg["dropMv"])
        via["peakAbsCurrentA"] = max(via["peakAbsCurrentA"], abs(seg["currentA"]))
        via["dissipationMw"] += 1000 * seg["currentA"] ** 2 * seg["resistanceOhm"]
    for via in via_totals.values():
        voltage = via.pop("voltageOffsetsMv")
        via["maxLayerDifferenceMv"] = max(voltage) - min(voltage)
    report["viaReviewByNet"] = {
        net: sorted(
            (v for v in via_totals.values() if v["net"] == net),
            key=lambda v: -v["dissipationMw"],
        )
        for net in (
            spec["source"]["positive"]["net"],
            spec["source"]["negative"]["net"],
        )
    }
    for b in solved["bottlenecks"]:
        b = dict(b)
        at = b.get("atMm")
        if at:
            b.update(x=at[0], y=at[1])
        b["path"] = (
            "supply" if b["net"] == spec["source"]["positive"]["net"] else "return"
        )
        report["bottlenecks"].append(b)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cli", default=os.environ.get("LCEDA_CLI", "lceda-pro"))
    ap.add_argument("--session", required=True)
    ap.add_argument("--spec", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--map", type=Path, help="另存新 SVG，按层查看实际铜形和窄颈截面")
    opt = ap.parse_args()
    if opt.out.exists():
        raise FileExistsError(opt.out)
    if opt.map and (opt.map.exists() or opt.map.resolve() == opt.out.resolve()):
        raise FileExistsError(opt.map)
    report = {
        "status": "incomplete",
        "loads": [],
        "bottlenecks": [],
        "assumptions": ASSUMPTIONS,
    }
    try:
        inspect(opt, report)
    except Exception as exc:
        report.update(status="incomplete", error=str(exc))
    with opt.out.open("x", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, allow_nan=False)
    print(
        json.dumps(
            {k: report[k] for k in ("status", "documentUuid", "error") if k in report},
            ensure_ascii=False,
        )
    )
    return {"passed": 0, "issues": 1, "incomplete": 2}[report["status"]]


if __name__ == "__main__":
    if sys.argv[1:] == ["--solve-stdin"]:
        mesh_worker()
    else:
        raise SystemExit(main())
