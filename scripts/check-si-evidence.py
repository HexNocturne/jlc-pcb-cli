"""Reconcile supplemental section samples with native differential-pair results."""

import argparse
import csv
import hashlib
import json
import math
import sys
from pathlib import Path


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def value(v):
    x = float(v)
    require(not isinstance(v, bool) and math.isfinite(x), f"invalid number {v}")
    return x


def distance(point, row):
    if "holeMm" in row:
        return math.dist(point, (value(row["x"]), value(row["y"])))
    x, y = map(value, row["a"])
    u, v = map(value, row["b"])
    dx, dy = u - x, v - y
    length2 = dx * dx + dy * dy
    require(length2 > 0, "degenerate section")
    t = ((point[0] - x) * dx + (point[1] - y) * dy) / length2
    t = max(0, min(t, 1))
    return math.dist(point, (x + dx * t, y + dy * t))


def reconcile(report, spec, evidence):
    native = report.read_bytes()
    require(
        hashlib.sha256(native).hexdigest() == spec["reportSha256"], "wrong SI revision"
    )
    doc = json.loads(native)
    require(doc["coordinateUnit"] == "mm", "expected mm")
    tol = value(spec["positionToleranceMm"])
    require(tol >= 0, "negative position tolerance")
    layers = {c["id"]: i for i, c in enumerate(doc["copperLayers"], 1)}
    pairs = {}
    for p in doc["nativePairs"]:
        nets = (p["positiveNet"], p["negativeNet"])
        require(nets not in pairs and nets[0] != nets[1], f"ambiguous pair {nets}")
        pairs[nets] = p["name"]
    requested = [
        r["nativePair"] for r in doc["inputSpec"]["impedance"] if "nativePair" in r
    ]
    require(
        requested and len(set(requested)) == len(requested),
        "missing or duplicate pair request",
    )
    groups, pending = {}, {}
    for g in doc["impedance"]:
        if len(g["nets"]) == 1:
            continue
        name = pairs[tuple(g["nets"])]
        require(
            name not in groups and g["sections"], f"{name}: ambiguous or empty group"
        )
        counts = {"passed": 0, "issues": 0, "incomplete": 0}
        for i, section in enumerate(g["sections"], 1):
            status = section["status"]
            counts[status] += 1
            if status == "incomplete":
                pending[name, i] = section, g
        groups[name] = {"nativeStatus": g["status"], "sections": counts}
    require(set(groups) == set(requested), "missing or unexpected pair report")
    keys = (
        "pair",
        "index",
        "net",
        "reason",
        "xMm",
        "yMm",
        "kind",
        "targetOhm",
        "estimatedOhm",
        "viaPf",
    )
    fields = {k: spec.get("columns", {}).get(k, k) for k in keys}
    layer_field = spec.get("columns", {}).get("layer")
    if layer_field:
        fields["layer"] = layer_field
    outliers = []
    vias = sections = 0
    with evidence.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        header = reader.fieldnames or []
        require(
            len(header) == len(set(header))
            and len(set(fields.values())) == len(fields)
            and set(fields.values()) <= set(header),
            "missing or ambiguous columns",
        )
        for raw in reader:
            require(
                None not in raw and None not in raw.values(),
                f"malformed row {reader.line_num}",
            )
            row = {k: raw[col].strip() for k, col in fields.items()}
            key = (row["pair"], int(row["index"]))
            where = f"line {reader.line_num}, {key}"
            require(key in pending, f"{where}: duplicate or unexpected evidence")
            s, group = pending.pop(key)
            require(
                s["net"] == row["net"] and s["reason"] == row["reason"],
                where + " net or reason mismatch",
            )
            xy = value(row["xMm"]), value(row["yMm"])
            require(distance(xy, s) <= tol, where + " position mismatch")
            if "holeMm" in s:
                require(
                    row["kind"] == spec["viaKind"] and value(row["viaPf"]) > 0,
                    where + " via evidence missing",
                )
                vias += 1
                continue
            require(
                row["kind"] in spec["sectionKinds"], where + " section kind mismatch"
            )
            if layer_field:
                require(
                    row["layer"] == "L" + str(layers[s["layer"]]),
                    where + " layer mismatch",
                )
            sections += 1
            z, sample = value(group["targetOhm"]), value(row["estimatedOhm"])
            limit = value(group["tolerancePercent"])
            require(
                z == value(row["targetOhm"]) and min(z, sample) > 0 and limit >= 0,
                where + " impedance or tolerance mismatch",
            )
            pct = abs(sample - z) * 100 / z
            if pct > limit:
                outliers.append(
                    {
                        "pair": key[0],
                        "index": key[1],
                        "net": s["net"],
                        "positionMm": xy,
                        "line": reader.line_num,
                        "deviationPct": pct,
                        "limitPct": limit,
                    }
                )
    require(not pending, f"missing {len(pending)} evidence rows: {list(pending)[:12]}")
    return {
        "documentUuid": doc["documentUuid"],
        "nativeStatus": doc["status"],
        "pairs": groups,
        "matchedSections": sections,
        "matchedVias": vias,
        "supplementalOutliers": outliers,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    try:
        spec = json.loads(args.spec.read_text(encoding="utf-8"))
        result = reconcile(args.report, spec, args.evidence)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        AttributeError,
        OverflowError,
        csv.Error,
    ) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    if result["nativeStatus"] == "incomplete" or any(
        g["nativeStatus"] == "incomplete" or g["sections"]["incomplete"]
        for g in result["pairs"].values()
    ):
        return 2
    clean = all(
        g["nativeStatus"] == "passed" and not g["sections"]["issues"]
        for g in result["pairs"].values()
    )
    return (
        0
        if clean
        and result["nativeStatus"] == "passed"
        and not result["supplementalOutliers"]
        else 1
    )


if __name__ == "__main__":
    sys.exit(main())
