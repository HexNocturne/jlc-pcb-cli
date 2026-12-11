"""Plan, preview and verify LCEDA designator silkscreen fixes in an independent project copy."""

import argparse
import base64
import html
import io
import json
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import shapely
from shapely.affinity import rotate, translate
from shapely.geometry import MultiPoint, Point
from shapely.ops import unary_union
from simulation_native import OPEN, cli, sha, write_json

HERE = Path(__file__).resolve().parent
silk = runpy.run_path(str(HERE / "check-silkscreen.py"))
repair = runpy.run_path(str(HERE / "repair-pcb.py"))
invoke, digest = repair["invoke"], repair["digest"]
cam, layers = silk["cam"], silk["LAYERS"]
EDIT = (HERE / "edit-silkscreen.js").read_text()
FIXABLE = {
    "MISSING_DESIGNATOR",
    "DUPLICATE_DESIGNATOR",
    "DUPLICATE_GERBER_DRAW",
    "HEIGHT_BELOW_LIMIT",
    "STROKE_BELOW_LIMIT",
    "EXPOSED_COPPER_CLEARANCE",
    "LABEL_ON_WRONG_SIDE",
}
MIL = 0.0254
TEXT_GAP = 0.15
EDGE_GAP = 0.20


def project_digest(marker):
    # Folder-format designs keep native documents next to the manifest.
    paths = [marker]
    if marker.suffix.lower() == ".eprj3":
        for subdirectory in ("pcb", "sch", "panel", "blockSymbol", "simulation"):
            root = marker.parent / subdirectory
            paths.extend(
                p for p in root.rglob("*") if p.is_file() and not p.name.startswith(".")
            )
    return digest(
        {p.relative_to(marker.parent).as_posix(): sha(p) for p in sorted(paths)}
    )


def copy_project(marker, target, skip):
    def ignore(folder, names):
        return [
            name
            for name in names
            if name in (".git", ".DS_Store", "__pycache__")
            or (Path(folder) / name).resolve() == skip
        ]

    if marker.suffix.lower() == ".eprj3":
        shutil.copytree(marker.parent, target, ignore=ignore)
    else:
        target.mkdir()
        shutil.copy2(marker, target / marker.name)
    return target / marker.name


@contextmanager
def board_session(binary, marker, selector):
    sid = cli(binary, "open", "--headless", "--path", str(marker))["sessionId"]
    opts = SimpleNamespace(cli=binary, session=sid)
    try:
        for _ in range(75):
            boards = invoke(opts, "return (await eda.dmt_Pcb.getAllPcbsInfo()) || [];")
            if boards:
                break
            time.sleep(0.4)
        else:
            raise RuntimeError("未发现原生 PCB 文档")
        candidates = [
            board
            for board in boards
            if selector in (None, board["uuid"], board["name"])
        ]
        if len(candidates) != 1:
            raise ValueError("请用 --pcb 指定唯一的 PCB 名称或 UUID")
        board = candidates[0]
        scope = {
            "uuid": board["uuid"],
            "project": board["parentProjectUuid"],
            "documentType": 3,
        }
        if not invoke(opts, OPEN, scope):
            raise RuntimeError("无法激活目标 PCB")
        yield opts, scope
    finally:
        cli(binary, "session", "close", "--session", sid)


def capture(opts):
    data = invoke(opts, silk["READER"], {"repair": True})
    production = base64.b64decode(data.pop("zip"), validate=True)
    return data, production


def capture_digest(data):
    return digest({name: data[name] for name in ("pcb", "parts", "labels")})


def record_art(data, production, folder):
    folder.mkdir()
    archive, ipc = folder / "gerber.zip", folder / "board.356"
    archive.write_bytes(production)
    ipc.write_text(data["repair"]["ipc"])
    write_json(folder / "drc.json", data["repair"]["drc"])
    # Reuse the production CLI so parser limitations and layer coverage are checked consistently.
    subprocess.run(
        [
            sys.executable,
            str(HERE / "production-dfm.py"),
            "--gerber",
            str(archive),
            "--ipc",
            str(ipc),
            "--out",
            str(folder / "dfm.json"),
        ],
        check=False,
    )
    return json.loads((folder / "dfm.json").read_text())


def bodies(data):
    return {
        part["id"]: MultiPoint(
            data["repair"]["pads"][part["id"]] or [part["at"]]
        ).convex_hull.buffer(0.38)
        for part in data["parts"]
    }


def preview(folder, layer, board, exposed, old, new, hints, occupied=None):
    side = layers[layer][0]
    a, b, c, d = board.bounds
    w, h = c - a + 2, d - b + 2

    def panel(ink, at, caption):
        shapes = [(board, "#16453e"), (exposed, "#d6a858"), (ink, "#f1efdc")]
        if occupied is not None:
            shapes.append((occupied, "#8b687c"))
        colored = [
            shape.simplify(0.025).svg(scale_factor=0.02, fill_color=color)
            for shape, color in shapes
            if not shape.is_empty
        ]
        for ref, xy in hints[at]:
            x, y = xy
            colored.append(
                f'<circle cx="{x}" cy="{y}" r="0.75" fill="none" '
                f'stroke="#69d3ff" stroke-width=".075"><title>{html.escape(ref)}</title></circle>'
            )
        return (
            f'<g transform="translate({at * w - a + 1},{d + 2})">'
            f'<g transform="scale(1,-1)">{"".join(colored)}</g>'
            f'<text x="{a + 0.15}" y="{-d - 0.55}" font-size=".65" fill="#f1efdc">{caption}</text></g>'
        )

    path = folder / f"{side}-before-after.svg"
    path.write_text(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {2 * w} {h + 1}">'
        f"<title>{side} silkscreen repair preview</title>"
        f'<rect width="{2 * w}" height="{h + 1}" fill="#142228"/>'
        + panel(old, 0, "Before")
        + panel(new, 1, "Proposed")
        + "</svg>"
    )
    return path.name


def raw_art(production):
    """Ignore wrapping and timestamps when verifying unaffected manufacturing records."""
    with zipfile.ZipFile(io.BytesIO(production)) as archive:
        return {
            Path(n).name: archive.read(n).decode("utf-8-sig")
            for n in archive.namelist()
            if not n.endswith("/") and Path(n).suffix.lower() not in (".gto", ".gbo")
        }


def same_manufacturing(old, new, prior_ipc, final_ipc):
    a, b = raw_art(old), raw_art(new)
    if a.keys() != b.keys():
        return False
    for name in a:
        left, right = a[name], b[name]
        ext = Path(name).suffix.lower()
        if ext.startswith(".g"):
            parse = cam["outline"] if ext == ".gko" else cam["composed"]
            if not silk["contours_equal"](left, right, parse):
                return False
        else:
            lines = lambda text: [
                line for line in text.splitlines() if not line.startswith(";")
            ]
            if lines(left) != lines(right):
                return False
    ipc_records = lambda text: sorted(
        line.rstrip() for line in text.splitlines() if line and not line.startswith("C")
    )
    return ipc_records(prior_ipc) == ipc_records(final_ipc)


def choose_site(glyphs, part, footprint, others, board, keepout, exposed, before):
    cx, cy = part["at"]
    # Prefer the current anchor for a small type change if it still fits near its component.
    preferred = (
        before["at"]
        if before and footprint.distance(Point(before["at"])) < 4
        else part["at"]
    )
    step = np.arange(-6.0, 6.01, 0.20)
    x, y = np.meshgrid(cx + step, cy + step)
    xs = np.r_[preferred[0], x.ravel()]
    ys = np.r_[preferred[1], y.ravel()]
    contenders = []
    for title, glyph in glyphs:
        a, b, c, d = glyph.bounds
        boxes = shapely.box(xs + a, ys + b, xs + c, ys + d)
        good = shapely.covers(board, boxes) & ~shapely.intersects(keepout, boxes)
        valid = np.flatnonzero(good)
        if not len(valid):
            continue
        own = shapely.distance(boxes[valid], footprint)
        near = np.full(len(valid), 6.0)
        for other in others:
            near = np.minimum(near, shapely.distance(boxes[valid], other))
        costs = (
            own
            + 0.50 * np.hypot(xs[valid] - preferred[0], ys[valid] - preferred[1])
            + 1.8 * np.maximum(0, own - near + 0.1)
            + (0.30 if title["rotation"] else 0)
        )
        i = int(np.argmin(costs))
        j = valid[i]
        at = [round(float(xs[j]), 5), round(float(ys[j]), 5)]
        contenders.append((float(costs[i]), {**title, "at": at}, translate(glyph, *at)))
    if not contenders:
        return None
    _, title, ink = min(contenders, key=lambda site: site[0])
    g = rotate(ink, -title["rotation"], origin=title["at"])
    title["predictedPrintedHeightMm"] = round(g.bounds[3] - g.bounds[1], 5)
    title["predictedClearanceMm"] = (
        round(ink.distance(exposed), 5) if not exposed.is_empty else None
    )
    return title, ink


def proposals(binary, data, production, limits, initial, matches, folder):
    f = silk["files"](production)
    board = cam["outline"](f[".gko"])
    geometry = bodies(data)
    grouped, marks, components = defaultdict(list), defaultdict(list), defaultdict(list)
    for item in initial["issues"]:
        grouped[item["reference"]].append(item)
    for m in data["labels"]:
        marks[m["ref"]].append(m)
    for p in data["parts"]:
        components[p["ref"]].append(p)

    art = {
        layer: silk["Artwork"].parse(f.get(names[1])) for layer, names in layers.items()
    }
    old_ink = {layer: silk["composite"](a.items) for layer, a in art.items()}
    choices, manual = [], []
    for ref, issues in sorted(grouped.items(), key=lambda row: row[0] or ""):
        codes = {i["code"] for i in issues}
        if len(components[ref]) != 1 or codes - FIXABLE:
            manual.append(
                {
                    "reference": ref,
                    "reason": "issue-or-ownership-needs-review",
                    "issues": issues,
                }
            )
            continue
        part = components[ref][0]
        layer = part["layer"] + 2
        measured = {m["labelId"]: m for m in initial["references"][ref]["labels"]}
        near = geometry[part["id"]]
        possible = [
            m
            for m in marks[ref]
            if m["layer"] == layer
            and m["id"] in matches
            and measured[m["id"]]["printedHeightMm"] >= limits["heightMm"]
            and measured[m["id"]].get("strokeWidthMm", 0) >= limits["strokeMm"]
            and (measured[m["id"]].get("exposedCopperClearanceMm") or 0)
            >= limits["copperClearanceMm"]
            and near.distance(Point(m["at"])) <= 4
        ]
        keeper = (
            min(
                possible,
                key=lambda m: (not m["locked"], near.distance(Point(m["at"])), m["id"]),
            )
            if possible
            else None
        )
        displaced = [m for m in marks[ref] if not keeper or m["id"] != keeper["id"]]
        if any(m["locked"] or m["id"] not in matches for m in displaced) or (
            keeper and not displaced
        ):
            manual.append(
                {
                    "reference": ref,
                    "reason": "locked-or-unattributed-artwork",
                    "issues": issues,
                }
            )
            continue
        original = next(
            (m for m in displaced if m["source"] == "text" and m["layer"] == layer),
            None,
        )
        choices.append((part, keeper, displaced, original, issues, measured))

    atlas = []
    style = {
        "font": "default",
        "fontSize": round((limits["heightMm"] + 0.06) / 0.66 / MIL, 5),
        "lineWidth": round((limits["strokeMm"] + 0.01) / MIL, 5),
        "align": 5,
        "at": [0, 0],
    }
    for part, keeper, *_ in choices:
        if keeper is None:
            atlas.extend(
                {
                    **style,
                    "ref": part["ref"],
                    "layer": part["layer"] + 2,
                    "rotation": angle,
                    "mirror": part["layer"] == 2,
                }
                for angle in (0, 90)
            )
    glyphs = defaultdict(list)
    for title, draw in zip(atlas, silk["render_batch"](binary, atlas) if atlas else []):
        if draw:
            glyph = silk["composite"](draw)
            local = rotate(glyph, -title["rotation"], origin=(0, 0))
            strokes = [d.aperture for d in draw if d.dark]
            if (
                not local.is_empty
                and local.bounds[3] - local.bounds[1] >= limits["heightMm"]
                and strokes
                and all(s is not None and s >= limits["strokeMm"] for s in strokes)
            ):
                glyphs[title["ref"]].append((title, glyph))

    exposure, static = {}, {}
    for layer, (_, _, copper, mask) in layers.items():
        if not any(p["layer"] + 2 == layer for p, *_ in choices):
            continue
        if copper not in f or mask not in f:
            raise ValueError("修复面缺少铜层或阻焊 Gerber")
        exposure[layer] = cam["composed"](f[copper]).intersection(
            cam["composed"](f[mask])
        )
        static[layer] = unary_union(
            [
                exposure[layer].buffer(limits["copperClearanceMm"] + 0.02),
                *[geometry[p["id"]] for p in data["parts"] if p["layer"] + 2 == layer],
            ]
        )
    changes, used, added = [], defaultdict(set), defaultdict(list)
    before_hints, after_hints = defaultdict(list), defaultdict(list)
    for part, keeper, displaced, original, issues, measured in choices:
        ref, layer = part["ref"], part["layer"] + 2
        take = defaultdict(set)
        for m in displaced:
            face, indices = matches[m["id"]]
            take[face].update(indices)
        if keeper:
            kept_layer, kept_indices = matches[keeper["id"]]
            take[kept_layer].difference_update(kept_indices)
        write, final_ink = None, None
        if not keeper:
            remaining = silk["composite"](
                d
                for i, d in enumerate(art[layer].items)
                if i not in (used[layer] | take[layer])
            )
            other_ink = unary_union([remaining, *added[layer]])
            blockers = unary_union([static[layer], other_ink.buffer(TEXT_GAP + 0.01)])
            neighbors = [
                geometry[p["id"]]
                for p in data["parts"]
                if p["id"] != part["id"]
                and p["layer"] + 2 == layer
                and geometry[p["id"]].distance(geometry[part["id"]]) < 7
            ]
            site = choose_site(
                glyphs[ref],
                part,
                geometry[part["id"]],
                neighbors,
                board.buffer(-EDGE_GAP),
                blockers,
                exposure[layer],
                original,
            )
            if site is None:
                manual.append(
                    {
                        "reference": ref,
                        "reason": "no-safe-local-placement",
                        "issues": issues,
                    }
                )
                continue
            write, final_ink = site
            write["original"] = original
            added[layer].append(final_ink)
        for face, ids in take.items():
            used[face].update(ids)
        before = [
            {"label": m, "measurement": measured.get(m["id"])} for m in marks[ref]
        ]
        for m in marks[ref]:
            before_hints[m["layer"]].append((ref, m["at"]))
        if not before:
            before_hints[layer].append((ref, part["at"]))
        after_hints[layer].append((ref, keeper["at"] if keeper else write["at"]))
        changes.append(
            {
                "ref": ref,
                "componentId": part["id"],
                "layer": layer,
                "issues": issues,
                "before": before,
                "keepId": keeper["id"] if keeper else None,
                "write": write,
                "remove": [m for m in displaced if m != original or not write],
            }
        )
    previews = []
    for layer in sorted(set(before_hints) | set(after_hints)):
        proposed = silk["composite"](
            d for i, d in enumerate(art[layer].items) if i not in used[layer]
        )
        exposed = exposure.get(layer)
        if exposed is None:
            _, _, copper, mask = layers[layer]
            exposed = cam["composed"](f[copper]).intersection(cam["composed"](f[mask]))
        previews.append(
            preview(
                folder,
                layer,
                board,
                exposed,
                old_ink[layer],
                unary_union([proposed, *added[layer]]),
                [before_hints[layer], after_hints[layer]],
            )
        )
    return changes, manual, previews


def plan(args):
    source = project_digest(args.project)
    with tempfile.TemporaryDirectory(prefix="jlc-silk-plan-") as tmp:
        copied = copy_project(args.project, Path(tmp) / "project", args.out)
        if source != project_digest(copied):
            raise RuntimeError("读取期间工程已改变")
        with board_session(args.cli, copied, args.pcb) as (opts, _):
            data, production = capture(opts)
    if source != project_digest(args.project):
        raise RuntimeError("生成预览期间工程有更改")
    height, width = silk["PROFILES"][args.profile]
    limits = {
        "profile": args.profile,
        "heightMm": height,
        "strokeMm": width,
        "copperClearanceMm": 0.15,
    }
    matches = {}
    initial = silk["audit"](
        args.cli,
        data,
        production,
        limits,
        set(args.exclude_ref),
        False,
        matches=matches,
    )
    write_json(args.out / "before-silkscreen.json", initial)
    changes, manual, previews = proposals(
        args.cli, data, production, limits, initial, matches, args.out
    )
    report = {
        "version": 1,
        "projectSha256": source,
        "pcb": data["pcb"],
        "labelSnapshotSha256": capture_digest(data),
        "limits": limits,
        "excludedReferences": initial["excludedReferences"],
        "changes": changes,
        "manual": manual,
        "previews": previews,
    }
    report["planSha256"] = digest(report)
    write_json(args.out / "plan.json", report)
    write_summary(args.out, report)
    return {
        "status": "preview",
        "planSha256": report["planSha256"],
        "changes": len(changes),
        "manual": len(manual),
        "previews": previews,
    }


def write_summary(folder, plan_data):
    def xy(pos):
        return f"({pos[0]:.3f}, {pos[1]:.3f})"

    def dimensions(height, width, gap):
        return " / ".join(
            "—" if v is None else f"{v:.3f}" for v in (height, width, gap)
        )

    lines = [
        "# 丝印修复预览",
        "",
        f"确认摘要 `{plan_data['planSha256']}`",
        "",
        "坐标和尺寸均为 mm。尺寸按实际字高、笔画、露铜净距排列。",
        "",
        "| 位号 | 原位置与尺寸 | 调整与预计尺寸 |",
        "| --- | --- | --- |",
    ]
    for change in plan_data["changes"]:
        old = []
        for row in change["before"]:
            item = row["measurement"] or {}
            old.append(
                xy(row["label"]["at"])
                + " "
                + dimensions(
                    item.get("printedHeightMm"),
                    item.get("strokeWidthMm"),
                    item.get("exposedCopperClearanceMm"),
                )
            )
        title = change["write"]
        if title:
            kind = "调整" if title["original"] else "新增"
            new = f"{kind} {xy(title['at'])}，旋转 {title['rotation']}°，" + dimensions(
                title["predictedPrintedHeightMm"],
                title["lineWidth"] * MIL,
                title["predictedClearanceMm"],
            )
        else:
            kept = next(
                m["label"]
                for m in change["before"]
                if m["label"]["id"] == change["keepId"]
            )
            new = "保留 " + xy(kept["at"])
        if change["remove"]:
            new += "。移除 " + "、".join(xy(m["at"]) for m in change["remove"])
        lines.append(f"| {change['ref']} | {'<br>'.join(old) or '漏标'} | {new} |")
    if plan_data["manual"]:
        lines.extend(["", "## 人工复核", ""])
        for item in plan_data["manual"]:
            lines.append(f"- {item['reference'] or '未归属'}　`{item['reason']}`")
    lines.extend(["", *[f"- [对照预览 {p}]({p})" for p in plan_data["previews"]]])
    (folder / "plan.md").write_text("\n".join(lines) + "\n")


def issue_delta(before, after, key):
    def indexed(items):
        return Counter(key(row) for row in items)

    a, b = indexed(before), indexed(after)
    return {
        "before": len(before),
        "after": len(after),
        "resolved": sum((a - b).values()),
        "new": sum((b - a).values()),
    }


def site_mismatches(final, changes, receipts):
    labels = defaultdict(list)
    for mark in final["labels"]:
        labels[mark["ref"]].append(mark)
    mismatches = []
    for change, receipt in zip(changes, receipts, strict=True):
        ref = change["ref"]
        saved = labels[ref]
        if (
            len(saved) != 1
            or saved[0]["id"] != receipt["labelId"]
            or saved[0]["layer"] != change["layer"]
        ):
            mismatches.append(ref)
            continue
        proposed = change["write"]
        label = saved[0]
        if proposed and (
            any(
                abs(a - b) > 0.001
                for a, b in zip(proposed["at"], label["at"], strict=True)
            )
            or any(
                label[k] != proposed[k] for k in ("font", "rotation", "align", "mirror")
            )
            or any(
                abs(label[k] - proposed[k]) > 0.001 for k in ("fontSize", "lineWidth")
            )
        ):
            mismatches.append(ref)
    return mismatches


def apply(args):
    spec = json.loads(args.plan.read_text())
    claimed = spec.pop("planSha256")
    if spec["version"] != 1 or digest(spec) != claimed or claimed != args.confirm:
        raise ValueError("确认值必须匹配当前计划的完整 SHA-256")
    if not spec["changes"]:
        raise ValueError("本计划没有可执行的修改")
    if spec["projectSha256"] != project_digest(args.project):
        raise ValueError("原生工程已变更，请重新预览")
    excluded = set(spec["excludedReferences"])
    limits = spec["limits"]
    with tempfile.TemporaryDirectory(prefix=".silk-trial-", dir=args.out) as tmp:
        target = Path(tmp) / "project"
        copied = copy_project(args.project, target, args.out)
        if project_digest(copied) != spec["projectSha256"]:
            raise ValueError("工程复制期间有更改")
        with board_session(args.cli, copied, spec["pcb"]) as (opts, scope):
            initial, production = capture(opts)
            if capture_digest(initial) != spec["labelSnapshotSha256"]:
                raise ValueError("原生丝印快照与已确认的计划不一致")
            before = silk["audit"](
                args.cli, initial, production, limits, excluded, False
            )
            before_dfm = record_art(initial, production, args.out / "before")
            write_json(args.out / "before" / "silkscreen.json", before)
            receipts = invoke(
                opts,
                EDIT,
                {
                    "pcb": spec["pcb"],
                    "project": scope["project"],
                    "changes": spec["changes"],
                },
            )
        with board_session(args.cli, copied, spec["pcb"]) as (opts, _):
            final, gerber = capture(opts)
        after = silk["audit"](args.cli, final, gerber, limits, excluded, False)
        after_dfm = record_art(final, gerber, args.out / "after")
        write_json(args.out / "after" / "silkscreen.json", after)
        comparison = {
            "silkscreen": issue_delta(
                before["issues"], after["issues"], lambda r: (r["reference"], r["code"])
            ),
            "dfm": issue_delta(before_dfm["issues"], after_dfm["issues"], digest),
        }
        for d in (initial["repair"]["drc"], final["repair"]["drc"]):
            if (
                d["state"] not in ("passed", "failed")
                or d["failedItems"]
                or d["totalCount"] != len(d["violations"])
            ):
                raise RuntimeError("原生 DRC 未完成全部检查")
        comparison["drc"] = issue_delta(
            initial["repair"]["drc"]["violations"],
            final["repair"]["drc"]["violations"],
            lambda r: r.get("key") or digest(r),
        )
        manufacturing_equal = same_manufacturing(
            production, gerber, initial["repair"]["ipc"], final["repair"]["ipc"]
        )
        edited = {m["ref"] for m in spec["changes"]}
        remaining = [r for r in after["issues"] if r["reference"] in edited]
        site_errors = site_mismatches(final, spec["changes"], receipts)
        other_labels_unchanged = [
            m for m in initial["labels"] if m["ref"] not in edited
        ] == [m for m in final["labels"] if m["ref"] not in edited]
        accepted = (
            not remaining
            and not site_errors
            and all(not c["new"] for c in comparison.values())
            and all(
                d["status"] in ("passed", "issues") and not d["limitations"]
                for d in (before_dfm, after_dfm)
            )
            and manufacturing_equal
            and other_labels_unchanged
            and initial["parts"] == final["parts"]
            and project_digest(args.project) == spec["projectSha256"]
        )
        result = {
            "status": "verified" if accepted else "rejected",
            "planSha256": claimed,
            "comparison": comparison,
            "unchangedManufacturingExceptSilk": manufacturing_equal,
            "unchangedOtherLabels": other_labels_unchanged,
            "planPositionOrStyleMismatches": site_errors,
            "remainingEditedReferences": remaining,
            "applied": receipts,
        }
        if accepted:
            shutil.move(target, args.out / "project")
            result["project"] = f"project/{copied.name}"
        return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    modes = p.add_subparsers(dest="mode", required=True)
    for mode in ("plan", "apply"):
        a = modes.add_parser(mode)
        for key in ("project", "out"):
            a.add_argument("--" + key, required=True, type=Path)
        a.add_argument("--cli", required=True)
        if mode == "plan":
            a.add_argument(
                "--pcb", help="Unique PCB name or UUID in a multi-board project"
            )
            a.add_argument("--profile", choices=silk["PROFILES"], default="standard")
            a.add_argument("--exclude-ref", action="append", default=[])
        else:
            a.add_argument("--plan", required=True, type=Path)
            a.add_argument(
                "--confirm", required=True, help="Full SHA-256 of the approved plan"
            )
    args = p.parse_args()
    args.project = args.project.resolve(strict=True)
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    try:
        result = plan(args) if args.mode == "plan" else apply(args)
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as error:
        result = {"status": "rejected", "error": str(error)}
    write_json(args.out / "result.json", result)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in ("preview", "verified") else 1


if __name__ == "__main__":
    raise SystemExit(main())
