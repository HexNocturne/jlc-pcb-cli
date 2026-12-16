"""Check a rectangular stencil correction against the native CAM archive and a window list."""

import argparse
import hashlib
import json
import runpy
import sys
import warnings
import zipfile
from pathlib import Path

from shapely.geometry import box
from shapely.ops import unary_union

from audit_tables import decimal, hashes, require, table


FIELDS = "id xMm yMm padWidthMm padHeightMm dxMm dyMm widthMm heightMm".split()
# Guard only against floating point geometry noise in mm², not process tolerance.
EPS = 1e-9


def windows(path, expected):
    pads = {}
    for where, row in table(path, FIELDS):
        key = row["id"]
        require(key and key not in pads, f"{where} empty or duplicate id")
        x, y, pw, ph, dx, dy, w, h = [decimal(row[k]) for k in FIELDS[1:]]
        require(min(pw, ph, w, h) > 0, f"{where} nonpositive size")
        require(2 * abs(dx) + w <= pw and 2 * abs(dy) + h <= ph, f"{where} outside pad")
        pad = box(x - pw / 2, y - ph / 2, x + pw / 2, y + ph / 2)
        target = box(x + dx - w / 2, y + dy - h / 2, x + dx + w / 2, y + dy + h / 2)
        require(pad.area > EPS and target.area > EPS, f"{where} degenerate window")
        pads[key] = pad, target
    require(len(pads) == expected > 0, f"expected {expected} pads, found {len(pads)}")
    union = unary_union([p for p, _ in pads.values()])
    require(abs(union.area - sum(p.area for p, _ in pads.values())) <= EPS, "overlapping pads")
    return pads, union


def read(path, suffix):
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        require(len(names) == len(set(names)), "duplicate CAM member")
        matches = [name for name in names if name.lower().endswith(suffix)]
        require(len(matches) == 1, f"expected one {suffix} member")
        member = matches[0]
        digests = {name: hashlib.sha256(z.read(name)).hexdigest() for name in names}
        return member, digests, z.read(member).decode("utf-8-sig")


def audit(a):
    files = dict(native=a.native, final=a.final, windows=a.windows)
    initial = hashes(**files)
    pads, union = windows(a.windows, a.expect)
    suffix = ".gtp" if a.side == "top" else ".gbp"
    name, before, original = read(a.native, suffix)
    other, after, revised = read(a.final, suffix)
    require(name == other and before.keys() == after.keys(), "CAM member list changed")
    changed = sorted(k for k in before if before[k] != after[k])
    issues = [dict(code="OTHER_MEMBER_CHANGED", member=k) for k in changed if k != name]
    composed = runpy.run_path(str(Path(__file__).with_name("production-dfm.py")))["composed"]
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        warnings.filterwarnings("ignore", category=DeprecationWarning)
        src, dst = composed(original), composed(revised)
    outside = src.symmetric_difference(dst).difference(union)
    if outside.area > EPS:
        issues.append(dict(code="OUTSIDE_PAD_CHANGE", boundsMm=list(outside.bounds)))
    full = 0
    for key, (pad, wanted) in pads.items():
        actual = dst.intersection(pad)
        if pad.difference(src).area <= EPS:
            full += 1
        if actual.symmetric_difference(wanted).area > EPS:
            issues.append(dict(
                code="WINDOW_MISMATCH", id=key, padBoundsMm=list(pad.bounds),
                missingMm2=wanted.difference(actual).area,
                excessMm2=actual.difference(wanted).area,
            ))
    require(initial == hashes(**files), "input changed during comparison")
    return dict(
        inputsSha256=initial, layer=name, nativeLayerSha256=before[name],
        finalLayerSha256=after[name], changedMembers=changed,
        unchangedMembers=len(before) - len(changed), checked=len(pads),
        nativeFullPads=full, outsideChangeMm2=outside.area, issues=issues,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("native", "final", "windows"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--side", choices=("top", "bottom"), required=True)
    parser.add_argument("--expect", type=int, required=True)
    args = parser.parse_args()
    try:
        result = audit(args)
        print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return int(bool(result["issues"]))


if __name__ == "__main__":
    sys.exit(main())
