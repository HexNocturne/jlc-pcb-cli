"""Plan, confirm and compare local PCB edits using LCEDA-Pro's invoke command."""

import argparse
import collections
import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
MIL = 0.0254
EPS = 0.00001
TYPES = {"Line", "Arc", "Polyline", "Via"}


def canonical(obj):
    return json.dumps(
        obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False
    )


def digest(obj):
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


def invoke(options, script, arguments=None):
    # ASCII transport also preserves UTF-8 labels across large CLI output chunks.
    code = (
        "const result = await (async()=>{\n"
        + script
        + "\n})();\n"
        + (
            r'return JSON.stringify(result).replace(/[^\x00-\x7F]/g,c=>"\\u"+c.charCodeAt(0).toString(16).padStart(4,"0"));'
        )
    )
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "invoke.js"
        source.write_text(code, encoding="utf-8")
        cmd = [
            options.cli,
            "invoke",
            "--session",
            options.session,
            "--timeout",
            "600000",
            "--code-file",
            str(source),
            "--args",
            canonical(arguments or {}),
        ]
        run = subprocess.run(
            cmd, check=False, capture_output=True, text=True, encoding="utf-8"
        )
        if run.returncode:
            raise RuntimeError(run.stderr.strip() or run.stdout[:2000])
        result = json.loads(run.stdout)
        if not result["ok"]:
            raise RuntimeError(str(result.get("error")))
        return json.loads(result["value"])


def audit(opts):
    result = invoke(
        opts,
        (HERE / "free-prototype-drc.js").read_text(encoding="utf-8"),
        {
            "limit": 9007199254740991,
            "repairContext": True,
            "constraints": opts.network_constraints,
        },
    )
    if result["page"]["nextOffset"] is not None:
        raise RuntimeError("检查结果分页不完整")
    return result


def point_segment(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    norm = dx * dx + dy * dy
    t = max(0, min(1, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / norm)) if norm else 0
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def orient(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def gap(a, b, c, d):
    if orient(a, b, c) * orient(a, b, d) < 0 and orient(c, d, a) * orient(c, d, b) < 0:
        return 0
    return min(
        point_segment(a, c, d),
        point_segment(b, c, d),
        point_segment(c, a, b),
        point_segment(d, a, b),
    )


def inside(p, rings):
    crossings = 0
    for ring in rings:
        for a, b in zip(ring, ring[1:]):
            if (a[1] > p[1]) != (b[1] > p[1]) and p[0] < (b[0] - a[0]) * (
                p[1] - a[1]
            ) / (b[1] - a[1]) + a[0]:
                crossings += 1
    return crossings % 2 == 1


def near_pad(a, b, radius, pad):
    shape = pad["pad"]
    if shape[0] == "POLYGON" and len(shape) > 1:
        # Absolute polygon paths can contain arcs. Leave this net's move to layout review.
        return True
    if len(shape) < 3 or not all(isinstance(x, (float, int)) for x in shape[1:3]):
        return True
    return (
        point_segment((pad["x"] * MIL, pad["y"] * MIL), a, b)
        <= math.hypot(*shape[1:3]) * MIL / 2 + radius + EPS
    )


def displacement(obj, radius, g, objects, reserved):
    """Translate an interior segment/via and stretch incident straight endpoints."""
    ident = obj["id"]
    if not g["closed"] or not obj.get("net") or obj["type"] not in {"Line", "Via"}:
        return None

    def coord(o, x, y):
        return (o[x] * MIL, o[y] * MIL)

    ends = (
        [coord(obj, "x", "y")]
        if obj["type"] == "Via"
        else [coord(obj, "startX", "startY"), coord(obj, "endX", "endY")]
    )
    a, b = ends[0], ends[-1]
    joints = {
        ident: [("x", "y")]
        if obj["type"] == "Via"
        else [("startX", "startY"), ("endX", "endY")]
    }
    for pad in g["pads"]:
        if pad.get("net") == obj["net"] and near_pad(a, b, radius, pad):
            return None
    obstacles = []
    for oid, c, d, r in g["tracks"]:
        o = objects[oid]
        if oid == ident or (
            obj["type"] == "Line" and o.get("layer") != obj.get("layer")
        ):
            continue
        if o.get("net") != obj["net"]:
            obstacles.append((c, d, r))
            continue
        # A same-net junction along the moving body must remain connected.
        for p in [c, d]:
            if point_segment(p, a, b) <= EPS and all(
                math.dist(p, q) > EPS for q in ends
            ):
                return None
        for p in ends:
            if point_segment(p, c, d) > EPS:
                continue
            if o["type"] != "Line" or o["locked"] or oid in reserved:
                return None
            fields = (
                ("startX", "startY")
                if math.dist(p, c) <= EPS
                else ("endX", "endY")
                if math.dist(p, d) <= EPS
                else None
            )
            if fields is None:
                return None
            if fields not in joints.setdefault(oid, []):
                joints[oid].append(fields)
    for o in objects.values():
        if o["type"] != "Via" or o["id"] == ident:
            continue
        p = coord(o, "x", "y")
        if (
            o["net"] == obj["net"]
            and point_segment(p, a, b) <= o["diameter"] * MIL / 2 + radius
        ):
            return None
        if o["net"] != obj["net"]:
            obstacles.append((p, p, o["diameter"] * MIL / 2))
    for step in (0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.40, 0.50, 0.75, 1.0):
        for deg in range(0, 360, 45):
            dx, dy = (
                step * math.cos(math.radians(deg)),
                step * math.sin(math.radians(deg)),
            )
            c, d = (a[0] + dx, a[1] + dy), (b[0] + dx, b[1] + dy)
            if not all(inside(p, g["rings"]) for p in (c, d)):
                continue
            if any(gap(c, d, e, f) < radius + 0.301 for _, e, f, _ in g["edges"]):
                continue
            if any(gap(c, d, e, f) < radius + r + 0.151 for e, f, r in obstacles):
                continue
            patches = {}
            for oid, pairs in joints.items():
                moved = {}
                for k, l in pairs:
                    moved[k] = round(objects[oid][k] + dx / MIL, 5)
                    moved[l] = round(objects[oid][l] + dy / MIL, 5)
                patches[oid] = moved
            return patches
    return None


def revision(r):
    return digest({"geometry": r["geometry"], "copper": r["copper"]})


def plan_for(r, selected):
    g = r["geometry"]
    objects = {o["id"]: o for o in g["objects"]}
    if set(selected) - set(objects):
        raise ValueError("所选图元不存在于当前铜层走线或过孔中")
    findings = r["findings"]
    by_id = collections.defaultdict(list)
    for n, f in enumerate(findings):
        by_id[f.get("id")].append(n)
        if f.get("other", {}).get("id") in objects:
            by_id[f["other"]["id"]].append(n)
    proposals = []
    reserved = set()
    covered = set()
    native = r.get("nativeDrc", {})
    ready = (
        r["profile"]
        and not r["configuration"]["blockers"]
        and native.get("failedItems") == 0
        and native.get("state") in ("passed", "failed")
    )
    for oid in sorted(objects):
        indices = by_id[oid]
        if not indices or (selected and oid not in selected):
            continue
        obj = objects[oid]
        rules = {findings[i]["rule"] for i in indices if i not in covered}
        if (
            not rules
            or oid in reserved
            or not ready
            or obj["locked"]
            or obj["type"] not in TYPES
            or obj.get("viaType") == 1
        ):
            continue
        constraint = r["netConstraints"].get(obj["net"], {})
        if constraint.get("reasons") or rules == {"细线费用复核"}:
            continue
        changes = {}
        if obj["type"] == "Via":
            hole = max(obj["holeDiameter"], math.ceil(0.3 / MIL))
            diameter = max(
                obj["diameter"], math.ceil(max(0.6 / MIL, hole + 0.15 / MIL))
            )
            for key, value in (("holeDiameter", hole), ("diameter", diameter)):
                if value - obj[key] > EPS / MIL:
                    changes[key] = round(value, 5)
            radius = diameter * MIL / 2
        else:
            width = max(
                obj["lineWidth"],
                math.ceil(constraint.get("minWidthMm", 0.15) / MIL * 10) / 10,
            )
            if width * MIL > constraint.get("maxWidthMm", math.inf) + EPS:
                continue
            if width - obj["lineWidth"] > EPS / MIL:
                changes["lineWidth"] = round(width, 5)
            radius = width * MIL / 2
        move_rules = {"异网线距", "铣边退铜", "位于板框外或开槽内"}
        patches = {}
        if constraint.get("trackRules") and rules & move_rules:
            continue
        if rules & move_rules:
            patches = displacement(obj, radius, g, objects, reserved)
            if not patches:
                continue
        if changes:
            patches.setdefault(oid, {}).update(changes)
        if not patches:
            continue
        edits = []
        for key, patch in sorted(patches.items()):
            item = objects[key]
            edits.append(
                {
                    "id": key,
                    "type": item["type"],
                    "net": item["net"],
                    "layerId": item.get("layer"),
                    "beforeMm": {k: round(item[k] * MIL, 8) for k in patch},
                    "afterMm": {k: round(v * MIL, 8) for k, v in patch.items()},
                }
            )
        proposals.append(
            {
                "primary": oid,
                "issues": [i + 1 for i in indices if i not in covered],
                "edits": edits,
            }
        )
        covered.update(indices)
        reserved.update(patches)
    grouped = {n: g["primary"] for g in proposals for n in g["issues"]}
    rows = []
    for i, f in enumerate(findings):
        row = {"number": i + 1, **f}
        if i in covered:
            row["proposal"] = grouped[i + 1]
        else:
            rule = f["rule"]
            if rule in ("异网线距", "铣边退铜", "位于板框外或开槽内"):
                row["review"] = (
                    "固定连接端点后重布该段，恢复板内路径及所列净距；需校核焊盘和相邻网络。"
                )
                if "limitMm" in f:
                    row["minimumClearanceIncreaseMm"] = round(
                        max(0, f["limitMm"] - f["actualMm"]), 6
                    )
            elif rule in ("线宽", "过孔单边环宽", "过孔孔径", "过孔焊盘直径"):
                row["review"] = "按所列限值调整尺寸，并同步为相邻铜留出空间。"
            else:
                row["review"] = "复核当前叠层、钻孔及订单工艺。"

            if selected and not (
                {f.get("id"), f.get("other", {}).get("id")} & set(selected)
            ):
                row["review"] = "本次未选中"
            elif f.get("id") in objects and objects[f["id"]]["locked"]:
                row["review"] = "图元已锁定，需复核锁定原因"
        c = r["netConstraints"].get(f.get("net"))
        if c:
            row["networkConstraint"] = c
            if c.get("reasons"):
                row["review"] = "保留电气约束：" + ", ".join(c["reasons"])
        rows.append(row)
    # Native violations can include pad/zone or per-net rules outside the prototype profile.
    native_rows = []
    for item in native.get("violations", []):
        candidates = [
            g["primary"]
            for g in proposals
            if any(
                e["id"] in (item.get("object"), item.get("other")) for e in g["edits"]
            )
        ]
        native_rows.append(
            {
                **item,
                "relatedProposals": candidates,
                "review": "按原生规则实测复检"
                if candidates
                else "按工程规则复核关联图元及位置",
            }
        )
    native_rows.sort(key=canonical)
    # Include raw geometry in the digest only; the human-facing file stays readable.
    return {
        "pcb": r["documentUuid"],
        "profile": r["profile"],
        "selected": selected,
        "geometryRevision": revision(r),
        "projectConstraints": g["projectConstraints"],
        "resolvedConstraints": r["netConstraints"],
        "configurationBlockers": r["configuration"]["blockers"],
        "limitations": r["limitations"],
        "nativeIssues": native_rows,
        "issues": rows,
        "proposals": proposals,
    }


def issue_groups(audit):
    groups = collections.defaultdict(list)
    for f in audit["findings"]:
        ids = sorted(str(x) for x in [f.get("id"), f.get("other", {}).get("id")] if x)
        key = ("打样", f["rule"], tuple(ids), f.get("layer") if not ids else None)
        groups[key].append(f)
    for f in audit.get("nativeDrc", {}).get("violations", []):
        ids = sorted(str(x) for x in [f.get("object"), f.get("other")] if x)
        key = (
            "原生DRC",
            f["rule"],
            f.get("config"),
            tuple(ids),
            tuple(sorted(f.get("layers") or [])),
        )
        groups[key].append(f)
    return groups


def compare(before, after):
    old, new = issue_groups(before), issue_groups(after)
    result = {k: [] for k in ("resolved", "remaining", "added", "worsened")}
    for key in sorted(set(old) | set(new), key=str):

        def order(f):
            return (f.get("actualMm") or 0, canonical(f.get("positionMm")))

        a, b = sorted(old[key], key=order), sorted(new[key], key=order)
        for prior, current in zip(a, b):
            v, w = prior.get("actualMm"), current.get("actualMm")
            bucket = (
                "worsened"
                if v is not None and w is not None and w + EPS < v
                else "remaining"
            )
            result[bucket].append({"source": key[0], "before": prior, "after": current})
        result["resolved"].extend({"source": key[0], "before": f} for f in a[len(b) :])
        result["added"].extend({"source": key[0], "after": f} for f in b[len(a) :])
    return result


def save_new(path, data):
    with open(path, "x", encoding="utf-8") as output:
        json.dump(data, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")


def geometry_write(opts, pcb, edits, restore=False):
    if restore:
        edits = [
            {**e, "beforeMm": e["afterMm"], "afterMm": e["beforeMm"]}
            for e in reversed(edits)
        ]
    batch = {"pcb": pcb, "edits": edits, "restore": restore}
    return invoke(
        opts,
        "const batch="
        + canonical(batch)
        + ";\n"
        + (HERE / "repair-edit.js").read_text(encoding="utf-8"),
    )


def native_ok(r):
    n = r.get("nativeDrc", {})
    return (
        n.get("state") in ("passed", "failed")
        and n.get("failedItems") == 0
        and n["total"] == len(n["violations"])
    )


def issue_id(f):
    return (
        f["rule"],
        tuple(sorted(v for v in [f.get("id"), f.get("other", {}).get("id")] if v)),
    )


def save_board(opts, pcb):
    value = invoke(
        opts,
        "const d=await eda.dmt_SelectControl.getCurrentDocumentInfo();"
        "if(d.uuid!==" + canonical(pcb) + ') throw Error("目标 PCB 已切换");'
        "return await eda.pcb_Document.save();",
    )
    if value is not True:
        raise RuntimeError("编辑器未确认保存")


def apply(opts):
    envelope = json.loads(Path(opts.plan).read_text(encoding="utf-8"))
    plan = envelope["plan"]
    if digest(plan) != opts.confirm or envelope["sha256"] != opts.confirm:
        raise ValueError("确认摘要与方案不符")
    if Path(opts.report).exists():
        raise FileExistsError(opts.report)
    opts.network_constraints = plan["projectConstraints"]
    before = audit(opts)
    fresh = plan_for(before, plan["selected"])
    if digest(fresh) != opts.confirm:
        raise ValueError("当前 PCB 已变化，须重新预览方案")
    if not native_ok(before) or not fresh["proposals"]:
        raise ValueError("缺少完整基线或可执行的修改")
    edits = [e for group in fresh["proposals"] for e in group["edits"]]
    report = {
        "pcb": fresh["pcb"],
        "sha256": opts.confirm,
        "beforeCounts": before["countsByRule"],
        "nativeBefore": before["nativeDrc"]["total"],
        "status": "pending",
    }
    # Reserve a recoverable journal before the first editor mutation.
    report["planFile"] = str(Path(opts.plan).resolve())
    save_new(opts.report, report)
    touched = []
    try:
        # If the CLI loses its response the exact edit prefix is unknown. Each inverse
        # checks both the old and the new value before touching a primitive.
        touched = edits
        written = geometry_write(opts, fresh["pcb"], edits)
        touched = [e for e in edits if e["id"] in written["touched"]]
        if not written["ok"]:
            raise RuntimeError(written["error"])
        after = audit(opts)
        if after["documentUuid"] != fresh["pcb"]:
            raise RuntimeError("检查对象已切换")
        difference = compare(before, after)
        report.update(
            afterCounts=after["countsByRule"],
            nativeAfter=after.get("nativeDrc", {}).get("total"),
            difference=difference,
            afterLimitations=after["limitations"],
        )
        wanted = {
            issue_id(fresh["issues"][n - 1])
            for g in fresh["proposals"]
            for n in g["issues"]
        }
        remaining = wanted & {issue_id(f) for f in after["findings"]}
        if (
            not native_ok(after)
            or difference["added"]
            or difference["worsened"]
            or remaining
            or set(after["limitations"]) - set(before["limitations"])
        ):
            raise RuntimeError("复检发现新增、恶化、未解决的目标项或检查不完整")
        report["saveAttempted"] = True
        save_board(opts, fresh["pcb"])
        report["status"] = "saved"
    except Exception as err:
        report["error"] = str(err)
        report["status"] = "rollback-unverified"
        try:
            if "TIMEOUT" in str(err).upper():
                raise RuntimeError("超时调用可能仍在运行；待调用结束后核对方案中的图元")
            restored = geometry_write(opts, fresh["pcb"], touched, True)
            if not restored["ok"]:
                raise RuntimeError(restored["error"])
            final = audit(opts)
            diff = compare(before, final)
            if (
                not native_ok(final)
                or any(diff[k] for k in ("added", "worsened", "resolved"))
                or revision(final) != revision(before)
            ):
                raise RuntimeError("恢复后几何或 DRC 与基线不符")
            if report.get("saveAttempted"):
                save_board(opts, fresh["pcb"])
            report.update(
                status="rolled-back",
                finalCounts=final["countsByRule"],
                nativeFinal=final["nativeDrc"]["total"],
            )
        except Exception as rollback:
            report["rollbackError"] = str(rollback)
    if "difference" in report:
        report["differenceCounts"] = {
            k: len(v) for k, v in report["difference"].items()
        }
    destination = Path(opts.report)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=destination.parent, delete=False
    ) as tmp:
        json.dump(report, tmp, ensure_ascii=False, indent=2, allow_nan=False)
        tmp.write("\n")
    os.replace(tmp.name, destination)
    print(
        json.dumps(
            {
                k: v
                for k, v in report.items()
                if k
                in ("status", "error", "rollbackError", "nativeBefore", "nativeAfter")
            },
            ensure_ascii=False,
        )
    )
    if report["status"] != "saved":
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=os.environ.get("LCEDA_CLI", "lceda-pro"))
    parser.add_argument("--session", required=True)
    modes = parser.add_subparsers(dest="mode", required=True)
    preview = modes.add_parser("plan")
    preview.add_argument("--out", required=True)
    preview.add_argument("--constraints", type=Path, help="项目网络约束 JSON")
    preview.add_argument("--only", action="append", default=[], metavar="PRIMITIVE_ID")
    execute = modes.add_parser("apply")
    execute.add_argument("--plan", required=True)
    execute.add_argument("--confirm", required=True, metavar="SHA256")
    execute.add_argument("--report", required=True)
    opts = parser.parse_args()
    if opts.mode == "apply":
        apply(opts)
        return
    opts.network_constraints = (
        json.loads(opts.constraints.read_text(encoding="utf-8"))
        if opts.constraints
        else {}
    )
    r = audit(opts)
    plan = plan_for(r, sorted(set(opts.only)))
    token = digest(plan)
    save_new(opts.out, {"sha256": token, "plan": plan})
    print(
        json.dumps(
            {
                "pcb": r["documentUuid"],
                "findings": len(plan["issues"]),
                "proposals": len(plan["proposals"]),
                "sha256": token,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError) as error:
        sys.exit(str(error))
