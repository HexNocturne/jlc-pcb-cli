"""Measure component designators in production Gerber using native EDA-rendered glyphs."""

import argparse
import base64
import hashlib
import io
import json
import runpy
import tempfile
import time
import uuid
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from functools import partial
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace

from gerbonara import GerberFile
from gerbonara import graphic_primitives as gp
from gerbonara.utils import MM
from shapely.affinity import rotate, translate
from shapely.geometry import GeometryCollection, box
from shapely.ops import nearest_points, unary_union
from shapely.strtree import STRtree
from simulation_native import OPEN, cli, write_json

HERE = Path(__file__).resolve().parent
invoke = runpy.run_path(str(HERE / "repair-pcb.py"))["invoke"]
cam = runpy.run_path(str(HERE / "production-dfm.py"))
READER = (HERE / "read-silkscreen.js").read_text()
PROFILES = {
    "standard": (1.00, 0.15),
    "high-precision": (0.80, 0.10),
    "hollow": (1.50, 0.20),
}
LAYERS = {3: ("top", ".gto", ".gtl", ".gts"), 4: ("bottom", ".gbo", ".gbl", ".gbs")}
TOL = 0.002  # mm. Atlas translations and CAM rounding are compared geometrically.
LIMIT_EPS = 0.00002  # mm. Production limits only allow for CAM coordinate resolution.
INK_RATIO = 0.985


def files(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        layers = {}
        for name in archive.namelist():
            ext = Path(name).suffix.lower()
            if ext in {".gko", *(ext for row in LAYERS.values() for ext in row[1:])}:
                if ext in layers:
                    raise ValueError(f"Gerber contains several {ext} layers")
                layers[ext] = archive.read(name).decode("utf-8-sig")
        return layers


def create_atlas(path):
    project, pcb, board = [uuid.uuid4().hex[:16] for _ in range(3)]
    marker = path / "SilkAtlas.eprj3"
    write_json(
        marker,
        {
            "name": "SilkAtlas",
            "uuid": project,
            "format": "folder",
            "boards": [],
            "config": {},
            "profile": {
                "boards": {board: {"uuid": board, "title": "SilkAtlas", "zIndex": 1}},
                "pcbs": {pcb: {"uuid": pcb, "title": "SilkAtlas", "board": board}},
                "schematics": {},
                "sheets": {},
                "panels": {},
                "owner": {},
            },
        },
    )
    head = {
        "docType": "PCB",
        "uuid": pcb,
        "editVersion": "4.1.126",
        "version": "1",
        "updateTime": 1,
        "user": {},
    }
    meta = {"title": "SilkAtlas", "source": "", "board": board}
    pcb_path = path / "pcb" / "SilkAtlas.epcb2"
    pcb_path.parent.mkdir()
    pcb_path.write_text(
        '{"type":"DOCHEAD","ticket":1}||'
        + json.dumps(head)
        + "|\n"
        + '{"type":"META","ticket":2,"id":"META"}||'
        + json.dumps(meta)
        + "|\n"
    )
    return marker, pcb


def render_batch(binary, marks):
    # Use generously spaced cells. Guard boundaries so uncertain template association fails closed.
    radius = max(
        4, max(0.0254 * (len(m["ref"]) + 2) * m["fontSize"] * 2 for m in marks)
    )
    step = 2 * radius + 1
    cells = [
        {**m, "at": [step * (1 + i % 10), step * (1 + i // 10)]}
        for i, m in enumerate(marks)
    ]
    with tempfile.TemporaryDirectory(prefix="jlc-silkscreen-") as temp:
        marker, pcb = create_atlas(Path(temp))
        session = cli(binary, "open", "--headless", "--path", str(marker))["sessionId"]
        opts = SimpleNamespace(cli=binary, session=session)
        try:
            for _ in range(75):
                boards = invoke(
                    opts, "return (await eda.dmt_Pcb.getAllPcbsInfo()) || []"
                )
                found = next((p for p in boards if p["uuid"] == pcb), None)
                if found:
                    break
                time.sleep(0.4)
            else:
                raise RuntimeError("Silkscreen atlas did not become ready")
            project = found["parentProjectUuid"]
            if not invoke(
                opts, OPEN, {"uuid": pcb, "project": project, "documentType": 3}
            ):
                raise RuntimeError("Silkscreen atlas PCB did not open")
            encoded = invoke(
                opts,
                READER,
                {"atlas": {"uuid": pcb, "project": project, "marks": cells}},
            )
        finally:
            cli(binary, "session", "close", "--session", session)
    atlas = files(base64.b64decode(encoded, validate=True))
    layers = {
        layer: Artwork.parse(atlas.get(ext)) for layer, (_, ext, _, _) in LAYERS.items()
    }
    for mark, cell in zip(marks, cells):
        x, y = cell["at"]
        roi = box(x - radius, y - radius, x + radius, y + radius)
        artwork = layers[mark["layer"]]
        indices = artwork.ink_tree.query(roi, predicate="intersects")
        if not len(indices) or not all(
            roi.contains(artwork.items[i].ink) for i in indices
        ):
            yield None
            continue
        yield [
            artwork.items[i].shift(mark["at"][0] - x, mark["at"][1] - y)
            for i in sorted(indices)
        ]


@dataclass(frozen=True)
class Draw:
    ink: object
    axis: object
    dark: bool
    aperture: float | None

    def shift(self, x, y):
        return Draw(
            translate(self.ink, x, y),
            translate(self.axis, x, y),
            self.dark,
            self.aperture,
        )

    @classmethod
    def from_primitive(cls, p):
        ink = cam["image"](p)
        stroked = isinstance(p, (gp.Line, gp.Arc))
        return cls(
            ink,
            cam["centerline"](p) if stroked else ink,
            p.polarity_dark,
            p.width if stroked else None,
        )


def composite(draws):
    """Compose Gerber polarity in original draw order, including holes in outline fonts."""
    ink = GeometryCollection()
    for dark, group in groupby(draws, key=lambda d: d.dark):
        region = unary_union([draw.ink for draw in group])
        ink = ink.union(region) if dark else ink.difference(region)
    return ink


class Artwork:
    def __init__(self, items):
        self.items = items
        self.ink_tree = STRtree([d.ink for d in self.items])
        self.axes = STRtree([d.axis for d in self.items])

    @classmethod
    def parse(cls, source):
        return cls(
            [
                Draw.from_primitive(p)
                for obj in GerberFile.from_string(source).objects
                for p in obj.to_primitives(unit=MM)
            ]
            if source
            else []
        )

    def around(self, region):
        indices = sorted(self.ink_tree.query(region, predicate="intersects"))
        return composite(self.items[i] for i in indices)

    def claim(self, expected, used=(), same_aperture=False):
        matched = set()
        duplicates = True
        for draw in expected:
            candidates = [
                int(i)
                for i in self.axes.query(draw.axis, predicate="dwithin", distance=TOL)
                if i not in matched
                and i not in used
                and self.items[i].dark == draw.dark
                and (self.items[i].aperture is None) == (draw.aperture is None)
                and (not same_aperture or self.items[i].aperture == draw.aperture)
                and draw.axis.hausdorff_distance(self.items[i].axis) <= TOL
            ]
            if not candidates:
                duplicates = False
                continue
            duplicates &= len(candidates) > 1
            matched.add(
                min(
                    candidates,
                    key=lambda i: draw.axis.hausdorff_distance(self.items[i].axis),
                )
            )
        return matched, duplicates


def additional_copies(native, final, templates):
    """Attribute extra complete translated draws in a supplied CAM ZIP."""
    existing, _ = final.claim(native.items, same_aperture=True)
    extra = Artwork([d for i, d in enumerate(final.items) if i not in existing])
    claimed = set()
    copies = []
    for mark, template in sorted(templates, key=lambda pair: -len(pair[1])):
        seed = max(template, key=lambda draw: draw.axis.length)
        x, y, right, top = seed.axis.bounds
        for i, item in enumerate(extra.items):
            if i in claimed or item.dark != seed.dark or item.aperture != seed.aperture:
                continue
            a, b, c, d = item.axis.bounds
            if abs((right - x) - (c - a)) > TOL or abs((top - y) - (d - b)) > TOL:
                continue
            dx, dy = (a + c - x - right) / 2, (b + d - y - top) / 2
            if seed.shift(dx, dy).axis.hausdorff_distance(item.axis) > TOL:
                continue
            shifted = [draw.shift(dx, dy) for draw in template]
            matched, _ = extra.claim(shifted, used=claimed, same_aperture=True)
            if len(matched) == len(template):
                claimed.update(matched)
                copies.append(
                    (
                        mark["ref"],
                        [round(mark["at"][0] + dx, 5), round(mark["at"][1] + dy, 5)],
                    )
                )
    residual = [
        draw.ink for i, draw in enumerate(extra.items) if i not in claimed and draw.dark
    ]
    return copies, unary_union(residual)


def outline_width(ink):
    """Estimate sustained width per connected outline, ignoring isolated cusps."""
    measurements = []
    for glyph in cam["parts"](ink):
        # A rolling disc eliminates narrow strokes. A small area allowance ignores
        # corner rounding while retaining thin stems and crossbars in the result.
        lo, hi = (
            0.0,
            min(glyph.bounds[2] - glyph.bounds[0], glyph.bounds[3] - glyph.bounds[1]),
        )
        for _ in range(12):
            width = (lo + hi) / 2
            opened = glyph.buffer(-width / 2, quad_segs=16).buffer(
                width / 2, quad_segs=16
            )
            if opened.area >= glyph.area * 0.94:
                lo = width
            else:
                hi = width
        measurements.append((lo, glyph.representative_point()))
    return min(measurements, key=lambda m: m[0]) if measurements else (None, None)


def point(p):
    return [round(p.x, 5), round(p.y, 5)]


def contours_equal(layer_a, layer_b, geometry):
    # Identical photoplotter data apart from comments is the common path.
    strip = lambda txt: [
        line.strip()
        for line in txt.splitlines()
        if line.strip() and not line.lstrip().startswith("G04")
    ]
    if strip(layer_a) == strip(layer_b):
        return True
    a, b = geometry(layer_a), geometry(layer_b)
    return a.symmetric_difference(b).area <= TOL**2


def audit(binary, captured, production, limits, excluded, supplied, *, matches=None):
    final = files(production)
    if supplied:
        native = files(base64.b64decode(captured["zip"], validate=True))
        for ext, geometry in [
            (".gko", cam["outline"]),
            *[(ext, cam["composed"]) for row in LAYERS.values() for ext in row[2:]],
        ]:
            if (
                ext not in native
                or ext not in final
                or not contours_equal(native[ext], final[ext], geometry)
            ):
                raise ValueError(f"Gerber {ext} differs from active PCB or is absent")
    required = {p["ref"] for p in captured["parts"] if p["ref"]}
    if excluded - required:
        raise ValueError(f"Unknown excluded designators: {sorted(excluded - required)}")
    rows = defaultdict(list)
    findings = []
    reference_labels = defaultdict(list)

    def report(code, ref, position, **extra):
        findings.append(dict(code=code, reference=ref, positionMm=position, **extra))

    by_ref = defaultdict(list)
    for item in captured["parts"]:
        by_ref[item["ref"]].append(item)
        if not item["ref"]:
            report("UNNAMED_COMPONENT", None, item["at"], componentId=item["id"])
    marks = []
    for m in captured["labels"]:
        ref = m["ref"]
        if ref in excluded or ref not in required:
            continue
        if m["layer"] not in LAYERS:
            report(
                "LABEL_ON_NON_SILK_LAYER",
                ref,
                m["at"],
                layer=m["layer"],
                labelId=m["id"],
            )
            continue
        if m.get("keyVisible") or m.get("reverse"):
            report(
                "UNSUPPORTED_LABEL_STYLE",
                ref,
                m["at"],
                layer=m["layer"],
                labelId=m["id"],
            )
            continue
        reference_labels[ref].append(m)
        marks.append(m)
    art = {layer: Artwork.parse(final.get(row[1])) for layer, row in LAYERS.items()}
    exposure = {}
    for layer, (side, _, copper, mask) in LAYERS.items():
        if any(m["layer"] == layer for m in marks):
            if copper not in final or mask not in final:
                raise ValueError(f"Missing {side} copper or solder-mask Gerber")
            exposure[layer] = cam["composed"](final[copper]).intersection(
                cam["composed"](final[mask])
            )

    usable_templates = defaultdict(list)
    templates = render_batch(binary, marks) if marks else []
    for mark, expected in zip(marks, templates):
        ref, at, layer = mark["ref"], mark["at"], mark["layer"]
        target = art[layer]
        record = {
            "labelId": mark["id"],
            "source": mark["source"],
            "side": LAYERS[layer][0],
            "positionMm": at,
            "status": "unverified",
        }
        rows[ref].append(record)

        label_issue = partial(
            report, ref=ref, position=at, side=record["side"], labelId=mark["id"]
        )

        if expected is None:
            label_issue("GLYPH_TEMPLATE_UNAVAILABLE")
            continue
        template = composite(expected)
        indices, repeated = target.claim(expected)
        matched = [target.items[i] for i in sorted(indices)]
        if not matched or template.is_empty:
            label_issue("LABEL_ABSENT_FROM_GERBER")
            continue
        ink = composite(matched)
        # Respect any subsequent clear drawing that clipped a matched graphic.
        ink = ink.intersection(target.around(ink.envelope))
        wanted = template.area
        common = ink.intersection(template).area
        full = len(matched) == len(expected)
        if (
            not full
            or not wanted
            or min(common / wanted, common / ink.area if ink.area else 0) < INK_RATIO
        ):
            label_issue(
                "LABEL_ARTWORK_DIFFERS",
                matchedPrimitives=len(matched),
                expectedPrimitives=len(expected),
                matchingInkFraction=round(common / wanted, 5),
            )
            if not full or ink.is_empty:
                continue
        record["status"] = "measured"
        if full and ink.area and min(common / wanted, common / ink.area) >= INK_RATIO:
            usable_templates[layer].append((mark, expected))
            if matches is not None:
                matches[mark["id"]] = (layer, tuple(sorted(indices)))
        if repeated:
            label_issue("DUPLICATE_GERBER_DRAW")
        _, bottom, _, top = rotate(ink, -mark["rotation"], origin=at).bounds
        height = top - bottom
        record["printedHeightMm"] = round(height, 5)
        record["inkBoundsMm"] = [round(n, 5) for n in ink.bounds]
        if height + LIMIT_EPS < limits["heightMm"]:
            label_issue(
                "HEIGHT_BELOW_LIMIT",
                actualMm=round(height, 5),
                limitMm=limits["heightMm"],
            )

        lines = [draw for draw in matched if draw.dark and draw.aperture is not None]
        outlines = [draw for draw in matched if draw.aperture is None]
        if lines:
            narrowest = min(lines, key=lambda draw: draw.aperture)
            width, where = narrowest.aperture, narrowest.axis.centroid
            record["strokeMethod"] = "gerber-stroke-aperture"
        else:
            width, where = None, None
        if outlines:
            estimated, outline_at = outline_width(composite(outlines))
            if estimated is not None and (width is None or estimated <= width):
                width, where = estimated, outline_at
                record["strokeMethod"] = "outline-rolling-disc-estimate"
        if width is None:
            label_issue("UNMEASURED_STROKE")
        else:
            record["strokeWidthMm"] = round(width, 5)
            if width + LIMIT_EPS < limits["strokeMm"]:
                label_issue(
                    "STROKE_BELOW_LIMIT",
                    position=point(where),
                    actualMm=round(width, 5),
                    limitMm=limits["strokeMm"],
                )
        exposed = exposure[layer]
        if not exposed.is_empty:
            gap = ink.distance(exposed)
            record["exposedCopperClearanceMm"] = round(gap, 5)
            if gap + LIMIT_EPS < limits["copperClearanceMm"]:
                silk_at, pad_at = nearest_points(ink, exposed)
                label_issue(
                    "EXPOSED_COPPER_CLEARANCE",
                    position=point(silk_at),
                    copperPositionMm=point(pad_at),
                    actualMm=round(gap, 5),
                    limitMm=limits["copperClearanceMm"],
                )

    if supplied:
        for layer, (side, ext, _, _) in LAYERS.items():
            source, dest = native.get(ext), final.get(ext)
            if source is None and dest is None:
                continue
            if source and dest and contours_equal(source, dest, cam["composed"]):
                continue
            original = Artwork.parse(source)
            copies, leftover = additional_copies(
                original, art[layer], usable_templates[layer]
            )
            for ref, pos in copies:
                report("DUPLICATE_DESIGNATOR_IN_GERBER", ref, pos, side=side)
            if not leftover.is_empty:
                before = original.around(leftover.envelope)
                extra = (
                    art[layer]
                    .around(leftover.envelope)
                    .intersection(leftover)
                    .difference(before.buffer(TOL))
                )
                for region in cam["parts"](extra):
                    if region.area > TOL**2:
                        report(
                            "UNATTRIBUTED_GERBER_SILK",
                            None,
                            point(region.representative_point()),
                            side=side,
                        )

    for ref in sorted(required - excluded):
        parts = by_ref[ref]
        loc = parts[0]["at"]
        expected = {p["layer"] + 2 for p in parts if p["layer"] in (1, 2)}
        if len(parts) > 1:
            report(
                "DUPLICATE_COMPONENT_DESIGNATOR",
                ref,
                loc,
                locationsMm=[p["at"] for p in parts],
            )
        if not expected:
            report("UNKNOWN_COMPONENT_SIDE", ref, loc)
        authored = reference_labels[ref]
        if not authored:
            report(
                "MISSING_DESIGNATOR", ref, loc, componentIds=[p["id"] for p in parts]
            )
        if len(authored) > 1:
            report(
                "DUPLICATE_DESIGNATOR",
                ref,
                authored[0]["at"],
                labels=[
                    {
                        "labelId": m["id"],
                        "positionMm": m["at"],
                        "side": LAYERS[m["layer"]][0],
                    }
                    for m in authored
                ],
            )
        for m in authored:
            if m["layer"] not in expected:
                report(
                    "LABEL_ON_WRONG_SIDE",
                    ref,
                    m["at"],
                    side=LAYERS[m["layer"]][0],
                    expectedSides=[LAYERS[layer][0] for layer in sorted(expected)],
                    labelId=m["id"],
                )

    return {
        "status": "issues" if findings else "passed",
        "documentUuid": captured["pcb"],
        "gerberSha256": hashlib.sha256(production).hexdigest(),
        "limits": limits,
        "requiredReferences": len(required - excluded),
        "excludedReferences": sorted(excluded),
        "measuredReferences": sum(
            any(m["status"] == "measured" for m in row) for row in rows.values()
        ),
        "references": {
            ref: {
                "componentPositionsMm": [p["at"] for p in by_ref[ref]],
                "labels": rows[ref],
            }
            for ref in sorted(required - excluded)
        },
        "issues": sorted(
            findings, key=lambda r: (r["reference"] or "", r["code"], r["positionMm"])
        ),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cli", required=True)
    p.add_argument(
        "--session", required=True, help="Session with the target PCB active"
    )
    p.add_argument(
        "--gerber",
        type=Path,
        help="Audit an existing production ZIP instead of the fresh native export",
    )
    p.add_argument("--out", type=Path, required=True, help="New report directory")
    p.add_argument("--profile", choices=PROFILES, default="standard")
    p.add_argument(
        "--exclude-ref",
        action="append",
        default=[],
        help="Intentional DNP or board-only exception",
    )
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    try:
        captured = invoke(args, READER)
        production = (
            args.gerber.read_bytes()
            if args.gerber
            else base64.b64decode(captured["zip"], validate=True)
        )
        height, width = PROFILES[args.profile]
        result = audit(
            args.cli,
            captured,
            production,
            {
                "profile": args.profile,
                "heightMm": height,
                "strokeMm": width,
                "copperClearanceMm": 0.15,
            },
            set(args.exclude_ref),
            args.gerber is not None,
        )
        (args.out / "gerber.zip").write_bytes(production)
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as error:
        result = {"status": "incomplete", "error": str(error)}
    write_json(args.out / "silkscreen.json", result)
    summary = {
        key: value
        for key, value in result.items()
        if key not in ("references", "issues")
    }
    if "issues" in result:
        summary["issueCount"] = len(result["issues"])
    print(json.dumps(summary, ensure_ascii=False))
    return {"passed": 0, "issues": 1, "incomplete": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
