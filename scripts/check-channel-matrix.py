"""Audit every route, launch end, pad factor and edge of a channel model CSV."""

import argparse
import csv
import itertools
import json
import math
import sys
from pathlib import Path


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique_keys(pairs):
    result = {}
    for k, v in pairs:
        require(k not in result, f"duplicate JSON key {k}")
        result[k] = v
    return result


def number(value):
    require(not isinstance(value, bool), "boolean in numeric field")
    x = float(value)
    require(math.isfinite(x), f"non-finite value {value}")
    return x


def axis(values, convert):
    require(isinstance(values, list) and values, "empty sweep axis")
    data = [convert(x) for x in values]
    require(len(data) == len(set(data)), f"duplicate axis values {data}")
    return data


def label(value):
    require(isinstance(value, str) and value.strip(), "missing label")
    return value.strip()


def read_table(path, spec):
    routes = spec["routes"]
    require(isinstance(routes, dict) and routes, "missing route definitions")
    ends = axis(spec["ends"], label)
    factors = axis(spec["padFactors"], number)
    edges = axis(spec["edgesPs"], number)
    require(min(edges) > 0 and min(factors) >= 0, "invalid sweep axes")
    expected = set(itertools.product(routes, ends, factors, edges))
    columns = spec.get("columns", {})
    keys = ("path", "segments", "end", "padFactor", "edgePs", "minOhm", "maxOhm")
    fields = [columns.get(k, k) for k in keys]
    require(len(set(fields)) == len(fields), "ambiguous column mapping")
    data = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        header = reader.fieldnames or []
        require(
            len(header) == len(set(header)) and set(fields) <= set(header),
            f"{path}: missing or duplicate columns",
        )
        for row in reader:
            where = f"{path.name}:{reader.line_num}"
            require(
                None not in row and None not in row.values(), where + " malformed row"
            )
            route, segments, end, factor, edge, low, high = [
                row[k].strip() for k in fields
            ]
            key = (route, end, number(factor), number(edge))
            require(key in expected, f"{where} unexpected {key}")
            require(key not in data, f"{where} duplicate {key}")
            rule = routes[route]
            require(
                segments.split() == label(rule["segments"]).split(),
                f"{where} wrong segments for {route}: {segments}",
            )
            z, lo, hi = map(number, (rule["targetOhm"], low, high))
            require(z > 0 and 0 < lo <= hi, f"{where} invalid impedance")
            value = 100 * max(abs(lo - z), abs(hi - z)) / z
            require(math.isfinite(value), f"{where} deviation overflow")
            data[key] = {
                "line": reader.line_num,
                "lowOhm": lo,
                "highOhm": hi,
                "deviationPct": value,
            }
    missing = sorted(expected - data.keys())
    require(not missing, f"{path.name} missing {len(missing)} cases: {missing[:10]}")
    return data


def audit(spec, path, baseline=None):
    current = read_table(path, spec)
    previous = read_table(baseline, spec) if baseline else {}
    tolerance = number(spec.get("deltaTolerancePp", 0))
    require(tolerance >= 0, "invalid comparison tolerance")
    worst, prior_worst, violations, regressions = {}, {}, [], []
    limited = 0
    for key, result in sorted(current.items()):
        route, end, factor, edge = key
        row = dict(path=route, end=end, padFactor=factor, edgePs=edge, **result)
        limit = spec["routes"][route].get("maxDeviationPct")
        if limit is not None:
            limit = number(limit)
            require(limit >= 0, "invalid design limit")
            limited += 1
            row["limitPct"] = limit
            if result["deviationPct"] > limit:
                violations.append(row)
        if previous:
            old = previous[key]["deviationPct"]
            row.update(baselinePct=old, deltaPp=result["deviationPct"] - old)
            if row["deltaPp"] > tolerance:
                regressions.append(row)
        group = (route, factor, edge)
        if previous and (group not in prior_worst or old > prior_worst[group][0]):
            prior_worst[group] = old, end
        if group not in worst or result["deviationPct"] > worst[group]["deviationPct"]:
            worst[group] = row
    for group, (old, old_end) in prior_worst.items():
        worst[group] = dict(
            worst[group],
            previousWorstEnd=old_end,
            previousWorstPct=old,
            worstDeltaPp=worst[group]["deviationPct"] - old,
        )
    return {
        "cases": len(current),
        "limitedCases": limited,
        "comparedCases": len(previous),
        "worstByLaunchEnd": list(worst.values()),
        "violations": violations,
        "regressions": regressions,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec", type=Path)
    parser.add_argument("current", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--fail-on-regression", action="store_true")
    args = parser.parse_args()
    if args.fail_on_regression and not args.baseline:
        parser.error("--fail-on-regression requires --baseline")
    try:
        report = audit(
            json.loads(
                args.spec.read_text(encoding="utf-8"), object_pairs_hook=unique_keys
            ),
            args.current,
            args.baseline,
        )
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        OSError,
        csv.Error,
    ) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return int(
        bool(
            report["violations"] or (args.fail_on_regression and report["regressions"])
        )
    )


if __name__ == "__main__":
    sys.exit(main())
