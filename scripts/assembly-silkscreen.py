"""Check assembly visibility and declared orientation marks against native placement and CAM."""

import argparse
import base64
import hashlib
import itertools
import json
import math
import runpy
import shutil
import tempfile
import zipfile
from collections import defaultdict
from pathlib import Path

from shapely.geometry import LineString, Polygon
from shapely.ops import unary_union

HERE = Path(__file__).resolve().parent
BASE = runpy.run_path(str(HERE / "repair-silkscreen.py"))
SILK, CAM, LAYERS = BASE["silk"], BASE["cam"], BASE["layers"]
invoke, digest, write_json = (BASE[key] for key in ("invoke", "digest", "write_json"))
placements = runpy.run_path(str(HERE / "assembly-preflight.py"))["rows"]
EDIT = (HERE / "edit-assembly-silkscreen.js").read_text()
DIMENSION_TOL = 0.005
OVERLAP_TOL = 0.001
MIL = 0.0254
KINDS = {"pin1", "polarity", "interface"}
MANUAL_CODES = {
    "PLACEMENT_MODEL_MISSING",
    "PLACEMENT_BINDING_MISMATCH",
    "PLACEMENT_PAD_MISMATCH",
    "MARK_PIN_BINDING_MISMATCH",
    "MARK_BINDING_AMBIGUOUS",
    "MARK_STYLE_UNSUPPORTED",
    "MARK_ARTWORK_UNVERIFIED",
    "DESIGNATOR_ARTWORK_UNVERIFIED",
}


def xy(point):
    return [round(v, 5) for v in point]


def position(part, local):
    x, y = local
    if part["layer"] == 2:
        y = -y
    a = math.radians(part["rotation"])
    px, py = part["at"]
    return [
        px + x * math.cos(a) - y * math.sin(a),
        py + x * math.sin(a) + y * math.cos(a),
    ]


def angle_gap(a, b):
    return abs((a - b + 180) % 360 - 180)


def load_policy(path):
    spec = json.loads(path.read_text())
    if spec["version"] != 1:
        raise ValueError("不支持的装配丝印规则版本")
    return spec


def capture(opts):
    return invoke(opts, SILK["READER"], {"repair": True, "assembly": True})


def gerber(data):
    return base64.b64decode(data["zip"], validate=True)


def snapshot(data):
    return digest(
        {
            key: data[key]
            for key in ("pcb", "parts", "labels", "texts", "paths", "assembly")
        }
    )


def straight_path(source):
    if len(source) < 5 or len(source) % 2 != 1 or source[2] != "L":
        return None
    values = source[:2] + source[3:]
    if not all(
        isinstance(value, (int, float)) and math.isfinite(value) for value in values
    ):
        return None
    return [[x * MIL, y * MIL] for x, y in zip(values[::2], values[1::2], strict=True)]


def path_geometry(points, width):
    result = []
    for a, b in itertools.pairwise(points):
        if a == b:
            raise ValueError("丝印线段端点重合")
        axis = LineString([a, b])
        result.append(
            SILK["Draw"](axis.buffer(width / 2, quad_segs=64), axis, True, width)
        )
    return result


def located(mark):
    if mark["source"] == "text":
        return mark["at"]
    path = straight_path(mark["points"])
    return list(LineString(path).centroid.coords[0]) if path else None


def actual_art(art, witness):
    if not witness:
        return None, set()
    indices, _ = art.claim(witness)
    if not indices:
        return None, set()
    nominal = SILK["composite"](witness)
    associated = SILK["composite"](art.items[i] for i in sorted(indices))
    ink = associated.intersection(art.around(associated.envelope))
    common = nominal.intersection(ink).area
    if (
        len(indices) != len(witness)
        or not ink.area
        or min(common / nominal.area, common / ink.area) < SILK["INK_RATIO"]
    ):
        return None, set()
    return ink, indices


def occupied(ink, bodies):
    return [
        {
            "reference": ref,
            "overlapMm2": round(overlap.area, 5),
            "positionMm": xy(overlap.representative_point().coords[0]),
        }
        for ref, body in sorted(bodies.items())
        if (overlap := ink.intersection(body)).area > OVERLAP_TOL
    ]


def body_context(data, spec, flag):
    parts = {}
    for part in data["parts"]:
        ref = part["ref"]
        if not ref or ref in parts:
            raise ValueError("PCB 存在缺失或重复的位号")
        parts[ref] = part
    excluded = set(spec.get("excludeRefs", []))
    if (set(spec["bodies"]) | excluded) - set(parts) or excluded & set(spec["bodies"]):
        raise ValueError("实体轮廓或排除清单包含不存在或冲突的位号")
    cpl = defaultdict(list)
    raw = base64.b64decode(data["assembly"]["cpl"], validate=True)
    for row in placements(
        raw, ["Designator", "Ref X", "Ref Y", "Layer", "Rotation", "Footprint"]
    ):
        cpl[row["Designator"].strip()].append(row)
    if cpl.keys() - parts.keys():
        raise ValueError(
            f"CPL 含目标 PCB 上不存在的位号 {sorted(cpl.keys() - parts.keys())}"
        )
    faces = {3: {}, 4: {}}
    verified = {}
    for ref, part in sorted(parts.items()):
        if ref in excluded:
            continue
        side = part["layer"] + 2
        rows = cpl[ref]
        model = spec["bodies"].get(ref)
        footprint = part.get("footprint") or {}
        if len(rows) != 1 or side not in faces:
            flag("PLACEMENT_BINDING_MISMATCH", ref, part["at"], side)
            continue
        row = rows[0]
        at = [
            float(row[f"Ref {axis}"].strip().removesuffix("mm")) for axis in ("X", "Y")
        ]
        if (
            math.dist(at, part["at"]) > DIMENSION_TOL
            or row["Layer"] != {3: "T", 4: "B"}[side]
            or angle_gap(float(row["Rotation"]), part["rotation"]) > 0.01
            or footprint.get("name") != row["Footprint"]
        ):
            flag("PLACEMENT_BINDING_MISMATCH", ref, part["at"], side, cplPositionMm=at)
            continue
        if model is None:
            flag(
                "PLACEMENT_MODEL_MISSING",
                ref,
                part["at"],
                side,
                footprint=footprint.get("name"),
            )
            continue
        if (
            not model["source"]
            or model["footprint"] != row["Footprint"]
            or (
                "footprintUuid" in model
                and model["footprintUuid"] != footprint.get("uuid")
            )
        ):
            flag(
                "PLACEMENT_BINDING_MISMATCH",
                ref,
                part["at"],
                side,
                footprint=row["Footprint"],
            )
            continue
        pins = data["assembly"]["pads"][part["id"]]
        bad_pins = [
            anchor
            for anchor, local in model["padAnchorsMm"].items()
            if not any(
                p["pin"] == anchor
                and math.dist(p["at"], position(part, local)) <= DIMENSION_TOL
                for p in pins
            )
        ]
        if len(model["padAnchorsMm"]) < 2 or bad_pins:
            flag(
                "PLACEMENT_PAD_MISMATCH", ref, part["at"], side, unmatchedPads=bad_pins
            )
            continue
        body = Polygon([position(part, pt) for pt in model["outlineMm"]])
        if not body.is_valid or body.area <= 0:
            raise ValueError(f"{ref} 的装配外形不是有效多边形")
        faces[side][ref] = body
        verified[ref] = {
            "side": LAYERS[side][0],
            "positionMm": xy(at),
            "rotationDeg": part["rotation"],
            "footprint": row["Footprint"],
            "bodySource": model["source"],
        }
    return parts, excluded, faces, verified


def find_marker(rule, data, target):
    is_text = "text" in rule
    rows = data["texts" if is_text else "paths"]
    key = rule.get("nativeId")
    selected = [m for m in rows if m["id"] == key]
    if selected:
        return selected, False
    if is_text:
        same = [m for m in rows if m["ref"] == rule["text"]]
        nearby = [m for m in same if math.dist(m["at"], target) <= 0.3]
        return nearby, bool(same and not nearby)
    wanted_width = rule["widthMm"]
    nearby = [
        m
        for m in rows
        if abs(m["widthMm"] - wanted_width) < DIMENSION_TOL
        and (center := located(m)) is not None
        and math.dist(center, target) <= 0.3
    ]
    return nearby, False


def inspect(binary, data, production, policy, *, supplied=False):
    issues, matches = [], {}
    f = SILK["files"](production)
    art = {
        layer: SILK["Artwork"].parse(f.get(names[1])) for layer, names in LAYERS.items()
    }

    def flag(code, ref, at, side, **detail):
        issues.append(
            {
                "code": code,
                "reference": ref,
                "positionMm": xy(at),
                "side": LAYERS.get(side, ("unknown",))[0],
                **detail,
            }
        )

    parts, excluded, bodies, verified = body_context(data, policy, flag)
    limits = {"heightMm": 1.0, "strokeMm": 0.15, "copperClearanceMm": 0.15}
    basic = SILK["audit"](
        binary, data, production, limits, excluded, supplied, matches=matches
    )
    report_labels, records, own_marks = {}, {}, set()
    for ref, item in basic["references"].items():
        report_labels[ref] = []
        face = parts[ref]["layer"] + 2
        angles = policy.get("designatorAnglesDeg", [0, 90, 270])
        for row in item["labels"]:
            key = row["labelId"]
            actual = next(m for m in data["labels"] if m["id"] == key)
            at = actual["at"]
            layer = actual["layer"]
            ident = ref + "/designator"
            if key not in matches:
                flag(
                    "DESIGNATOR_ARTWORK_UNVERIFIED",
                    ref,
                    at,
                    layer,
                    markId=key,
                    checkId=ident,
                )
                continue
            face_layer, indices = matches[key]
            draws = SILK["composite"](art[face_layer].items[i] for i in indices)
            ink = draws.intersection(art[face_layer].around(draws.envelope))
            blockers = occupied(ink, bodies[face_layer])
            entry = {
                "labelId": key,
                "side": row["side"],
                "positionMm": xy(at),
                "occluders": blockers,
            }
            report_labels[ref].append(entry)
            if blockers:
                flag(
                    "DESIGNATOR_OCCLUDED",
                    ref,
                    blockers[0]["positionMm"],
                    layer,
                    occluders=blockers,
                    markId=key,
                    checkId=ident,
                )
            if (
                layer != face
                or bool(actual["mirror"]) != (layer == 4)
                or not any(angle_gap(actual["rotation"], a) <= 0.01 for a in angles)
            ):
                flag("DESIGNATOR_DIRECTION", ref, at, layer, markId=key, checkId=ident)

    marker_jobs = []
    texts = []
    for rule in policy.get("markers", []):
        ref, kind, name = rule["ref"], rule["kind"], rule["name"]
        key = f"{ref}/{name}"
        if key in records or kind not in KINDS or ref not in parts or ref in excluded:
            raise ValueError(f"无效或重复的方向标记 {key}")
        if ("text" in rule) == ("pathMm" in rule) or not rule["source"]:
            raise ValueError(f"{key} 应指定一种丝印图元和独立依据")
        part = parts[ref]
        face = part["layer"] + 2
        target = position(part, rule["targetMm"])
        # Pin number, net and independently documented footprint-local datum jointly bind the intent.
        matching_pad = [
            p
            for p in data["assembly"]["pads"][part["id"]]
            if p["pin"] == rule["pin"]
            and p["net"] == rule["net"]
            and math.dist(p["at"], position(part, rule["pinMm"])) <= DIMENSION_TOL
        ]
        evidence = {
            "kind": kind,
            "reference": ref,
            "pin": rule["pin"],
            "net": rule["net"],
            "source": rule["source"],
            "side": LAYERS[face][0],
            "targetPositionMm": xy(target),
        }
        records[key] = evidence
        if not matching_pad or ref not in verified:
            flag(
                "MARK_PIN_BINDING_MISMATCH",
                ref,
                target,
                face,
                checkId=key,
                pin=rule["pin"],
            )
            continue
        evidence["nativePinPositionMm"] = xy(matching_pad[0]["at"])
        opposite_numbers = set(rule.get("opposingPins", []))
        others = [
            p
            for p in data["assembly"]["pads"][part["id"]]
            if p["pin"] in opposite_numbers
        ]
        if opposite_numbers - {p["pin"] for p in others} or any(
            math.dist(p["at"], target) <= math.dist(matching_pad[0]["at"], target)
            for p in others
        ):
            flag(
                "MARK_PIN_BINDING_MISMATCH",
                ref,
                target,
                face,
                checkId=key,
                pin=rule["pin"],
            )
            continue
        prior, unbound = find_marker(rule, data, target)
        if unbound or len(prior) > 1 or (prior and prior[0]["id"] in own_marks):
            flag("MARK_BINDING_AMBIGUOUS", ref, target, face, checkId=key)
            continue
        marker = prior[0] if prior else None
        if marker:
            own_marks.add(marker["id"])
            if (
                marker["id"] in matches
                or located(marker) is None
                or marker.get("reverse")
            ):
                flag(
                    "MARK_STYLE_UNSUPPORTED",
                    ref,
                    target,
                    face,
                    checkId=key,
                    markId=marker["id"],
                )
                continue
        direction = (
            part["rotation"] + (-1 if face == 4 else 1) * rule.get("angleDeg", 0)
        ) % 360
        if "text" in rule:
            new = {
                "source": "text",
                "ref": rule["text"],
                "at": target,
                "layer": face,
                "rotation": direction,
                "font": "default",
                "fontSize": rule.get("nominalHeightMm", 1.57) / MIL,
                "lineWidth": rule.get("strokeMm", 0.16) / MIL,
                "align": 5,
                "mirror": face == 4,
            }
            if marker:
                texts.append((key, "old", marker))
            texts.append((key, "new", new))
        else:
            new = {
                "source": "path",
                "layer": face,
                "at": target,
                "widthMm": rule["widthMm"],
                "pointsMm": [position(part, p) for p in rule["pathMm"]],
            }
        marker_jobs.append((key, rule, marker, new, matching_pad[0], others))
    rendered = {
        (key, state): draw
        for (key, state, _), draw in zip(
            texts,
            SILK["render_batch"](binary, [m for _, _, m in texts]) if texts else [],
        )
    }
    jobs = {}
    for key, rule, old, new, pin, others in marker_jobs:
        ref, face = rule["ref"], new["layer"]
        target = new["at"]
        expected = (
            rendered.get((key, "new"))
            if new["source"] == "text"
            else path_geometry(new["pointsMm"], new["widthMm"])
        )
        jobs[key] = {
            "ref": ref,
            "prior": old,
            "new": new,
            "witness": expected,
            "oldIndices": set(),
        }
        if old is None:
            flag("MARK_MISSING", ref, target, face, checkId=key, kind=rule["kind"])
            continue
        at, side = located(old), old["layer"]
        records[key].update(
            {
                "labelId": old["id"],
                "positionMm": xy(at),
                "observedSide": LAYERS[side][0],
            }
        )
        old_witness = (
            rendered.get((key, "old"))
            if old["source"] == "text"
            else path_geometry(straight_path(old["points"]), old["widthMm"])
        )
        ink, indices = actual_art(art[side], old_witness)
        if ink is None:
            flag("MARK_ARTWORK_UNVERIFIED", ref, at, side, checkId=key)
            continue
        jobs[key]["oldIndices"] = indices
        blockers = occupied(ink, bodies[side])
        records[key]["occluders"] = blockers
        if blockers:
            flag(
                "MARK_OCCLUDED",
                ref,
                blockers[0]["positionMm"],
                side,
                checkId=key,
                occluders=blockers,
            )
        closer = [
            p["pin"]
            for p in others
            if math.dist(p["at"], at) <= math.dist(pin["at"], at)
        ]
        misplaced = math.dist(at, target) > rule.get("toleranceMm", 0.20) or bool(
            closer
        )
        if old["source"] == "text":
            wrong = (
                old["ref"] != new["ref"]
                or bool(old["mirror"]) != new["mirror"]
                or angle_gap(old["rotation"], new["rotation"]) > 0.01
            )
        else:
            wrong = (
                LineString(straight_path(old["points"])).hausdorff_distance(
                    LineString(new["pointsMm"])
                )
                > rule.get("toleranceMm", 0.20)
                or abs(old["widthMm"] - new["widthMm"]) > DIMENSION_TOL
            )
        if side != face or misplaced or wrong:
            flag(
                "MARK_DIRECTION",
                ref,
                at,
                side,
                checkId=key,
                kind=rule["kind"],
                expectedPositionMm=xy(target),
                expectedSide=LAYERS[face][0],
                expectedText=rule.get("text"),
                closerOpposingPins=closer,
            )
    report = {
        "status": "issues" if issues or basic["issues"] else "passed",
        "documentUuid": data["pcb"],
        "gerberSha256": hashlib.sha256(production).hexdigest(),
        "nativeCplSha256": hashlib.sha256(
            base64.b64decode(data["assembly"]["cpl"])
        ).hexdigest(),
        "placements": verified,
        "excludedReferences": sorted(excluded),
        "coverage": {
            side[0]: {
                "modeledPlacements": len(bodies[layer]),
                "checkedDesignators": sum(
                    entry["side"] == side[0]
                    for group in report_labels.values()
                    for entry in group
                ),
                "checkedMarks": sum(
                    record.get("observedSide") == side[0] and "occluders" in record
                    for record in records.values()
                ),
            }
            for layer, side in LAYERS.items()
        },
        "designators": report_labels,
        "markers": records,
        "issues": issues,
        "productionSilkscreen": basic,
    }
    return report, {
        "art": art,
        "geometry": f,
        "matches": matches,
        "bodies": bodies,
        "parts": parts,
        "jobs": jobs,
    }


def designator_jobs(binary, data, report, ctx, grouped, angles):
    used = {job["prior"]["id"] for job in ctx["jobs"].values() if job["prior"]}
    by_id = {m["id"]: m for m in data["labels"]}
    templates, titles = [], []
    for key, issues in grouped.items():
        if key in ctx["jobs"] or not key.endswith("/designator"):
            continue
        ref = issues[0]["reference"]
        labels = report["productionSilkscreen"]["references"][ref]["labels"]
        if len(labels) != 1 or labels[0]["labelId"] in used:
            continue
        old = by_id[labels[0]["labelId"]]
        if old["id"] not in ctx["matches"]:
            continue
        part = ctx["parts"][ref]
        layer = part["layer"] + 2
        templates.extend(
            {
                "source": "text",
                "ref": ref,
                "at": [0, 0],
                "layer": layer,
                "font": "default",
                "fontSize": 1.60 / MIL,
                "lineWidth": 0.16 / MIL,
                "align": 5,
                "rotation": a,
                "mirror": layer == 4,
            }
            for a in angles
        )
        titles.extend([key] * len(angles))
        ctx["jobs"][key] = {
            "ref": ref,
            "prior": old,
            "sites": [],
            "oldIndices": set(ctx["matches"][old["id"]][1]),
        }
    if templates:
        for key, title, draw in zip(
            titles, templates, SILK["render_batch"](binary, templates), strict=True
        ):
            if draw:
                ctx["jobs"][key]["sites"].append((title, SILK["composite"](draw)))


def propose(binary, data, report, ctx, policy, folder):
    references = ctx["parts"]
    art, plotted, bodies = (ctx[key] for key in ("art", "geometry", "bodies"))
    board = CAM["outline"](plotted[".gko"])
    printable = board.buffer(-BASE["EDGE_GAP"])
    exposed = {
        layer: CAM["composed"](plotted[copper]).intersection(
            CAM["composed"](plotted[mask])
        )
        for layer, (_, _, copper, mask) in LAYERS.items()
    }
    installed = {
        layer: unary_union(list(parts.values())) for layer, parts in bodies.items()
    }
    blocked_faces = {
        i["side"] for i in report["issues"] if i["code"].startswith("PLACEMENT_")
    }
    grouped = defaultdict(list)
    manual = []
    for issue in report["issues"]:
        if issue.get("checkId"):
            grouped[issue["checkId"]].append(issue)
        else:
            manual.append(issue)
    for issue in report["productionSilkscreen"]["issues"]:
        if (
            issue["code"] != "LABEL_ON_WRONG_SIDE"
            or f"{issue['reference']}/designator" not in grouped
        ):
            manual.append({**issue, "reason": "先处理常规字符丝印问题"})
    designator_jobs(
        binary,
        data,
        report,
        ctx,
        grouped,
        policy.get("designatorAnglesDeg", [0, 90, 270]),
    )
    used, placed = defaultdict(set), defaultdict(list)
    before_hint, after_hint = defaultdict(list), defaultdict(list)
    changes = []
    for key, issues in sorted(
        grouped.items(), key=lambda row: "sites" in ctx["jobs"].get(row[0], {})
    ):
        job = ctx["jobs"].get(key)
        codes = {i["code"] for i in issues}
        ref = issues[0]["reference"]
        part = references[ref]
        face = part["layer"] + 2
        old = job["prior"] if job else None
        if (
            not job
            or codes & MANUAL_CODES
            or LAYERS[face][0] in blocked_faces
            or (old and (old["locked"] or not job["oldIndices"]))
        ):
            manual.append(
                {
                    "checkId": key,
                    "reference": ref,
                    "reason": "需要独立资料或可编辑图元",
                    "issues": issues,
                }
            )
            continue
        remove_here = job["oldIndices"] if old and old["layer"] == face else set()
        remaining = SILK["composite"](
            d
            for i, d in enumerate(art[face].items)
            if i not in used[face] | remove_here
        )
        obstruction = unary_union([remaining, *placed[face]]).buffer(
            BASE["TEXT_GAP"] + 0.004
        )
        keepout = unary_union(
            [obstruction, installed[face], exposed[face].buffer(0.155)]
        )
        if "sites" in job:
            own = bodies[face][ref]
            neighbors = [
                body
                for name, body in bodies[face].items()
                if name != ref and body.distance(own) < 7
            ]
            place = BASE["choose_site"](
                job["sites"],
                part,
                own,
                neighbors,
                printable,
                keepout,
                exposed[face],
                old,
            )
        else:
            figure = SILK["composite"](job["witness"]) if job["witness"] else None
            place = (
                (job["new"], figure)
                if figure is not None
                and not figure.is_empty
                and (printable.covers(figure) and not keepout.intersects(figure))
                else None
            )
        if place is None:
            manual.append(
                {
                    "checkId": key,
                    "reference": ref,
                    "reason": "指定位置被遮挡或与现有图形冲突",
                    "issues": issues,
                }
            )
            continue
        new, ink = place
        changes.append(
            {
                "key": key,
                "ref": ref,
                "componentId": part["id"],
                "prior": old,
                "new": new,
                "beforePositionMm": xy(located(old)) if old else None,
                "afterPositionMm": xy(new["at"]),
                "issues": issues,
            }
        )
        placed[face].append(ink)
        after_hint[face].append((key, new["at"]))
        if old:
            used[old["layer"]].update(job["oldIndices"])
            before_hint[old["layer"]].append((key, located(old)))
        else:
            before_hint[face].append((key, new["at"]))
    previews = []
    for face in LAYERS:
        was = SILK["composite"](art[face].items)
        remains = SILK["composite"](
            d for i, d in enumerate(art[face].items) if i not in used[face]
        )
        previews.append(
            BASE["preview"](
                folder,
                face,
                board,
                exposed[face],
                was,
                unary_union([remains, *placed[face]]),
                [before_hint[face], after_hint[face]],
                occupied=installed[face],
            )
        )
    return changes, manual, previews


def summary(folder, plan):
    lines = [
        "# 实装丝印调整预览",
        "",
        f"确认摘要 `{plan['planSha256']}`",
        "",
        "坐标按 Gerber 毫米原点。紫灰色示意装配体的投影。",
        "",
        "| 位号和标记 | 原位置 | 建议位置 | 修改依据 |",
        "| --- | --- | --- | --- |",
    ]
    for row in plan["changes"]:
        old = row["beforePositionMm"] or "缺失"
        issues = "、".join(
            {
                "DESIGNATOR_OCCLUDED": "位号被遮挡",
                "DESIGNATOR_DIRECTION": "位号方向",
                "MARK_OCCLUDED": "标记被遮挡",
                "MARK_MISSING": "漏标",
                "MARK_DIRECTION": "标记位置、面别或方向",
            }.get(i["code"], i["code"])
            for i in row["issues"]
        )
        lines.append(f"| {row['key']} | {old} | {row['afterPositionMm']} | {issues} |")
    if plan["manual"]:
        lines.extend(["", "## 人工复核", ""])
        lines.extend(
            f"- {row.get('checkId') or row['reference']}　{row.get('reason') or row['code']}"
            for row in plan["manual"]
        )
    lines.extend(
        ["", *[f"- [装配前后对照 {name}]({name})" for name in plan["previews"]]]
    )
    (folder / "plan.md").write_text("\n".join(lines) + "\n")


def review(args):
    policy = load_policy(args.spec)
    source = BASE["project_digest"](args.project)
    with tempfile.TemporaryDirectory(prefix="jlc-assembly-silk-") as tmp:
        copied = BASE["copy_project"](args.project, Path(tmp) / "project", args.out)
        if source != BASE["project_digest"](copied):
            raise ValueError("复制期间工程已变更")
        with BASE["board_session"](args.cli, copied, args.pcb) as (opts, _):
            original = capture(opts)
    if source != BASE["project_digest"](args.project):
        raise ValueError("读取期间工程已变更")
    production = (
        args.gerber.read_bytes()
        if args.mode == "check" and args.gerber
        else gerber(original)
    )
    inspected, ctx = inspect(
        args.cli,
        original,
        production,
        policy,
        supplied=args.mode == "check" and bool(args.gerber),
    )
    write_json(args.out / "assembly-silkscreen.json", inspected)
    (args.out / "gerber.zip").write_bytes(production)
    (args.out / "native-CPL.tsv").write_bytes(
        base64.b64decode(original["assembly"]["cpl"])
    )
    if args.mode == "check":
        return {
            "status": inspected["status"],
            "coverage": inspected["coverage"],
            "issues": len(inspected["issues"]),
            "productionIssues": len(inspected["productionSilkscreen"]["issues"]),
        }
    changes, manual, previews = propose(
        args.cli, original, inspected, ctx, policy, args.out
    )
    plan = {
        "version": 1,
        "board": original["pcb"],
        "projectSha256": source,
        "snapshotSha256": snapshot(original),
        "policy": policy,
        "changes": changes,
        "manual": manual,
        "previews": previews,
    }
    plan["planSha256"] = digest(plan)
    write_json(args.out / "plan.json", plan)
    summary(args.out, plan)
    return {
        "status": "preview",
        "planSha256": plan["planSha256"],
        "changes": len(changes),
        "manual": len(manual),
        "previews": previews,
    }


def confirmed_changes(data, rows, receipts):
    objects = {m["id"]: m for key in ("texts", "paths") for m in data[key]}
    mismatches = []
    for row in rows:
        new = row["new"]
        read = objects.get(receipts[row["key"]])
        if not read or read["layer"] != new["layer"] or read["source"] != new["source"]:
            mismatches.append(row["key"])
        elif new["source"] == "text":
            fields = ("ref", "font", "align", "mirror")
            if (
                any(read[v] != new[v] for v in fields)
                or math.dist(read["at"], new["at"]) > 0.002
                or angle_gap(read["rotation"], new["rotation"]) > 0.01
                or any(abs(read[v] - new[v]) > 0.002 for v in ("fontSize", "lineWidth"))
            ):
                mismatches.append(row["key"])
        else:
            points = straight_path(read["points"])
            if (
                not points
                or abs(read["widthMm"] - new["widthMm"]) > 0.002
                or LineString(points).hausdorff_distance(LineString(new["pointsMm"]))
                > 0.002
            ):
                mismatches.append(row["key"])
    return mismatches


def apply(args):
    spec = json.loads(args.plan.read_text())
    expected = spec.pop("planSha256")
    if spec["version"] != 1 or digest(spec) != expected or args.confirm != expected:
        raise ValueError("确认值与计划的完整 SHA-256 不符")
    if (
        BASE["project_digest"](args.project) != spec["projectSha256"]
        or not spec["changes"]
    ):
        raise ValueError("工程已修改或计划没有可执行的更改")
    with tempfile.TemporaryDirectory(
        prefix=".assembly-silk-trial-", dir=args.out
    ) as tmp:
        target = Path(tmp) / "project"
        trial = BASE["copy_project"](args.project, target, args.out)
        if BASE["project_digest"](trial) != spec["projectSha256"]:
            raise ValueError("工程复制期间有更改")
        with BASE["board_session"](args.cli, trial, spec["board"]) as (opts, scope):
            before = capture(opts)
            if snapshot(before) != spec["snapshotSha256"]:
                raise ValueError("原生贴装或丝印快照变更")
            old, _ = inspect(args.cli, before, gerber(before), spec["policy"])
            initial_dfm = BASE["record_art"](
                before, gerber(before), args.out / "before"
            )
            write_json(args.out / "before" / "assembly-silkscreen.json", old)
            receipts = invoke(
                opts,
                EDIT,
                {
                    "pcb": spec["board"],
                    "project": scope["project"],
                    "changes": spec["changes"],
                },
            )
        with BASE["board_session"](args.cli, trial, spec["board"]) as (opts, _):
            after = capture(opts)
        fixed, _ = inspect(args.cli, after, gerber(after), spec["policy"])
        final_dfm = BASE["record_art"](after, gerber(after), args.out / "after")
        write_json(args.out / "after" / "assembly-silkscreen.json", fixed)
        old_drc, new_drc = [v["repair"]["drc"] for v in (before, after)]
        for checked in (old_drc, new_drc):
            if (
                checked["failedItems"]
                or checked["state"] not in ("passed", "failed")
                or checked["totalCount"] != len(checked["violations"])
            ):
                raise ValueError("原生 DRC 未完成")
        delta = BASE["issue_delta"]
        result = {
            "planSha256": expected,
            "comparison": {
                "assembly": delta(
                    old["issues"],
                    fixed["issues"],
                    lambda i: (i["reference"], i["code"], i.get("checkId")),
                ),
                "silkscreen": delta(
                    old["productionSilkscreen"]["issues"],
                    fixed["productionSilkscreen"]["issues"],
                    lambda i: (i["reference"], i["code"]),
                ),
                "drc": delta(
                    old_drc["violations"],
                    new_drc["violations"],
                    lambda row: row.get("key") or digest(row),
                ),
                "dfm": delta(initial_dfm["issues"], final_dfm["issues"], digest),
            },
        }
        changed = set(receipts)
        refs = {
            row["ref"] for row in spec["changes"] if row["key"].endswith("/designator")
        }
        unresolved = [row for row in fixed["issues"] if row.get("checkId") in changed]
        unresolved.extend(
            i for i in fixed["productionSilkscreen"]["issues"] if i["reference"] in refs
        )
        readback = confirmed_changes(after, spec["changes"], receipts)
        geometry_ok = BASE["same_manufacturing"](
            gerber(before),
            gerber(after),
            before["repair"]["ipc"],
            after["repair"]["ipc"],
        )
        touched = {row["prior"]["id"] for row in spec["changes"] if row["prior"]} | set(
            receipts.values()
        )
        unchanged = all(
            [m for m in before[key] if m["id"] not in touched]
            == [m for m in after[key] if m["id"] not in touched]
            for key in ("texts", "paths", "labels")
        )
        accepted = (
            not unresolved
            and not readback
            and geometry_ok
            and unchanged
            and before["assembly"] == after["assembly"]
            and before["parts"] == after["parts"]
            and all(not v["new"] for v in result["comparison"].values())
            and all(
                v["status"] in ("passed", "issues") and not v["limitations"]
                for v in (initial_dfm, final_dfm)
            )
            and BASE["project_digest"](args.project) == spec["projectSha256"]
        )
        result.update(
            status="verified" if accepted else "rejected",
            applied=receipts,
            unverifiedChanges=readback,
            remainingIssues=unresolved,
            unchangedOtherSilkscreen=unchanged,
            unchangedManufacturingExceptSilk=geometry_ok,
        )
        if accepted:
            shutil.move(target, args.out / "project")
            result["project"] = f"project/{trial.name}"
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("check", "plan", "apply"):
        sub = modes.add_parser(mode)
        sub.add_argument("--cli", required=True)
        sub.add_argument("--project", type=Path, required=True)
        sub.add_argument("--out", type=Path, required=True)
        if mode == "apply":
            sub.add_argument("--plan", type=Path, required=True)
            sub.add_argument("--confirm", required=True)
        else:
            sub.add_argument("--pcb")
            sub.add_argument("--spec", type=Path, required=True)
            if mode == "check":
                sub.add_argument("--gerber", type=Path)
    args = parser.parse_args()
    args.project = args.project.resolve(strict=True)
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    try:
        result = apply(args) if args.mode == "apply" else review(args)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RuntimeError,
        zipfile.BadZipFile,
    ) as error:
        result = {"status": "incomplete", "error": str(error)}
    write_json(args.out / "result.json", result)
    print(json.dumps(result, ensure_ascii=False))
    return {
        "passed": 0,
        "preview": 0,
        "verified": 0,
        "issues": 1,
        "rejected": 1,
        "incomplete": 2,
    }[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
