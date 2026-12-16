"""Audit old physical cuts separately from a new sampling grid and mesh refinements."""

import argparse
import csv
import json
import math
import sys
from collections import Counter
from decimal import DecimalException
from pathlib import Path

from audit_tables import check_hashes, config, decimal, hashes, labels, require, table


FIELDS = "id kind net layer xMm yMm normalDeg model targetOhm status ohm".split()
UNSOLVED = {"drill", "noCopper", "unsolved"}


def samples(path, limits):
    result = {}
    for where, row in table(path, FIELDS):
        key = row["id"]
        require(key and key not in result, f"{where} empty or duplicate probe {key}")
        require(row["net"] and row["layer"] and row["kind"] in limits, f"{where} invalid identity")
        for k in ("xMm", "yMm", "normalDeg", "targetOhm"):
            row[k] = decimal(row[k])
        target = row["targetOhm"]
        require(target > 0, f"{where} invalid target")
        if row["status"] == "solved":
            require(row["model"] in ("differential", "oneArm", "single"), f"{where} invalid model")
            ohm = decimal(row["ohm"])
            require(ohm > 0, f"{where} invalid impedance")
            if row["model"] == "oneArm":
                ohm *= 2
            row["deviationPct"] = 100 * (ohm - target) / target
        else:
            require(row["status"] in UNSOLVED and not row["ohm"], f"{where} invalid unresolved sample")
            row["deviationPct"] = None
        result[key] = row
    return result


def align(original, followup, required, tolerance, angle, *, dense=False):
    missing = required - followup.keys()
    extra = followup.keys() - original.keys()
    require(not missing and not extra, f"missing {sorted(missing)[:8]}, unexpected {sorted(extra)[:8]}")
    for key, b in followup.items():
        a = original[key]
        for field in ("net", "layer", "kind", "targetOhm"):
            require(a[field] == b[field], f"{key} changed {field}")
        dist = math.hypot(b["xMm"] - a["xMm"], b["yMm"] - a["yMm"])
        require(dist <= float(tolerance), f"{key} moved by {dist} mm")
        rotation = abs(b["normalDeg"] - a["normalDeg"]) % 180
        require(min(rotation, 180 - rotation) <= angle, f"{key} changed cut direction")
        require(a["status"] == "solved", f"{key} missing initial value")
        if a["status"] == b["status"] == "solved" and a["model"] != b["model"]:
            require(not dense and "single" not in (a["model"], b["model"]), f"{key} changed model")


def outside(row, limit):
    x = row["deviationPct"]
    return x is not None and abs(x) > limit


def describe(data, name, limit):
    rows = [q for q in data.values() if q["kind"] == name]
    unverified = Counter(q["status"] for q in rows if q["status"] != "solved")
    return dict(
        total=len(rows), solved=len(rows) - sum(unverified.values()),
        unresolved=dict(unverified), outside=sum(outside(q, limit) for q in rows),
    )


def audit(spec, previous, replay, current, dense=None):
    limits = spec["limitsPct"]
    labels(list(limits))
    parsed = {}
    for kind, values in limits.items():
        require(isinstance(values, list) and values, f"{kind} needs limits")
        thresholds = list(map(decimal, values))
        require(min(thresholds) > 0 and thresholds == sorted(set(thresholds)),
                f"{kind} limits must be positive and strictly increasing")
        parsed[kind] = thresholds
    tol = decimal(spec.get("positionToleranceMm", 0))
    angle = decimal(spec.get("angleToleranceDeg", 0))
    require(tol >= 0 and 0 <= angle < 90, "invalid alignment tolerance")
    old, fixed, new = (samples(p, parsed) for p in (previous, replay, current))
    for data in (old, new):
        require({v["kind"] for v in data.values()} == set(parsed), "missing sample kind")
    required = {k for k, v in old.items() if outside(v, parsed[v["kind"]][0])}
    align(old, fixed, required, tol, angle)
    fine = {}
    trigger = spec.get("meshTriggerPct")
    require((trigger is None) == (dense is None), "meshTriggerPct and --dense must be used together")
    if dense:
        trigger = decimal(trigger)
        require(0 <= trigger <= min(values[-1] for values in parsed.values()), "invalid mesh trigger")
        fine = samples(dense, parsed)
        keys = {key for key, q in new.items()
                if q["status"] == "solved" and abs(q["deviationPct"]) >= trigger}
        align(new, fine, keys, tol, angle, dense=True)
    groups = []
    details = []
    for role, expected in spec.get("expectedCounts", {}).items():
        datasets = {"previous": old, "current": new}
        require(role in datasets and set(expected) == set(parsed), "incomplete expectedCounts")
        actual = Counter(v["kind"] for v in datasets[role].values())
        for kind, count in expected.items():
            require(type(count) is int and actual[kind] == count, f"wrong {role} {kind} count")
    for kind, thresholds in parsed.items():
        for limit in thresholds:
            fixed_counts = Counter()
            for key, a in old.items():
                if a["kind"] != kind or not outside(a, limit):
                    continue
                b = fixed[key]
                if b["status"] != "solved":
                    status = b["status"]
                else:
                    status = "stillOutside" if outside(b, limit) else "within"
                    if a["model"] != b["model"]:
                        fixed_counts["modelChanged"] += 1
                fixed_counts[status] += 1
                details.append(dict(test="fixed", limitPct=limit, result=status, before=a, after=b))
            record = dict(kind=kind, limitPct=limit, previous=describe(old, kind, limit),
                          replayOfOutliers=dict(fixed_counts), current=describe(new, kind, limit))
            if dense:
                changes = Counter()
                for key, b in fine.items():
                    a = new[key]
                    if b["kind"] != kind or b["status"] != "solved":
                        continue
                    if outside(a, limit) != outside(b, limit):
                        status = "newOutside" if outside(b, limit) else "nowWithin"
                        changes[status] += 1
                        details.append(dict(test="mesh", limitPct=limit, result=status, before=a, after=b))
                record["refinedSubset"] = dict(**describe(fine, kind, limit), flips=dict(changes))
            groups.append(record)
    incomplete = any(q["status"] != "solved" for data in (old, fixed, new, fine) for q in data.values())
    violations = any(outside(q, parsed[q["kind"]][0]) for data in (fixed, new, fine) for q in data.values())
    return dict(groups=groups, checks=details, hasUnresolved=incomplete, hasViolations=violations)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("spec", "previous", "replay", "current"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--dense", type=Path)
    args = parser.parse_args()
    try:
        initial = hashes(**vars(args))
        settings = config(args.spec)
        check_hashes(settings, initial)
        report = audit(settings, args.previous, args.replay, args.current, args.dense)
        require(initial == hashes(**vars(args)), "input changed during comparison")
        report["inputsSha256"] = initial
        print(json.dumps(report, ensure_ascii=False, default=float, allow_nan=False, indent=2))
    except (ValueError, OSError, TypeError, KeyError, AttributeError, DecimalException,
            OverflowError, csv.Error) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 2 if report["hasUnresolved"] else int(report["hasViolations"])


if __name__ == "__main__":
    sys.exit(main())
