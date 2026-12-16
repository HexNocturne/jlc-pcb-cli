"""Compare a complete sweep to both the original reference and the previous design."""

import argparse
import csv
import json
import runpy
import sys
from decimal import DecimalException
from pathlib import Path

from audit_tables import check_hashes, config, decimal, hashes, labels, require, table


def axis(values):
    require(isinstance(values, list) and values, "empty axis")
    if isinstance(values[0], str):
        return set(labels(values)), str
    parsed = set(map(decimal, values))
    require(len(parsed) == len(values), "duplicate numeric axis value")
    return parsed, decimal


def sweep(spec, previous, candidate, baseline):
    axes = spec["axes"]
    require(isinstance(axes, dict), "axes must be an object")
    names = labels(list(axes))
    allowed = {name: axis(axes[name]) for name in names}
    count = 1
    for values, _ in allowed.values():
        count *= len(values)
    columns = spec["percentColumns"]
    require(set(columns) == {"baseline", "previous", "candidate"}, "expected three columns")

    def read(path, versions):
        fields = [columns[k] for k in versions]
        result = {k: {} for k in versions}
        for where, row in table(path, names + fields):
            key = tuple(allowed[n][1](row[n]) for n in names)
            require(all(v in allowed[n][0] for n, v in zip(names, key)), f"{where} unexpected {key}")
            for k in versions:
                require(key not in result[k], f"{where} duplicate {key}")
                x = decimal(row[columns[k]])
                require(x >= 0, f"{where} expected nonnegative magnitude")
                result[k][key] = x
        require(len(result[versions[0]]) == count, f"{path.name} incomplete, expected {count} cases")
        return result

    if baseline:
        data = {}
        for version, path in (("baseline", baseline), ("previous", previous), ("candidate", candidate)):
            data.update(read(path, [version]))
    else:
        data = read(previous, ["baseline", "previous"])
        current = read(candidate, ["baseline", "candidate"])
        require(current["baseline"] == data["baseline"], "baseline values changed")
        data["candidate"] = current["candidate"]
    return names, data


def tdr(spec, previous, candidate, baseline):
    require(baseline, "TDR mode needs --baseline")
    read = runpy.run_path(str(Path(__file__).with_name("check-channel-matrix.py")))["read_table"]
    data = {}
    for version, path in (("baseline", baseline), ("previous", previous), ("candidate", candidate)):
        values = {}
        for key, item in read(path, spec).items():
            target = decimal(spec["routes"][key[0]]["targetOhm"])
            low, high = decimal(item["lowOhm"]), decimal(item["highOhm"])
            values[key] = 100 * max(abs(low - target), abs(high - target)) / target
        data[version] = values
    return ["path", "end", "padFactor", "edgePs"], data


def summarize(names, data, tolerance, details):
    cases = []
    counts = dict(original=0, remaining=0, recovered=0, new=0)
    for key in sorted(data["candidate"]):
        a, b, c = (data[k][key] for k in ("baseline", "previous", "candidate"))
        old = b - a > tolerance
        now = c - a > tolerance
        status = ("remaining" if now else "recovered") if old else ("new" if now else "within")
        counts["original"] += int(old)
        if status != "within":
            counts[status] += 1
        cases.append(dict(
            case=dict(zip(names, key)), status=status, baselinePct=a, previousPct=b,
            candidatePct=c, fromBaselinePp=c - a, fromPreviousPp=c - b,
        ))
    result = dict(count=len(cases), **counts)
    for key in ("Baseline", "Previous"):
        field = "from" + key + "Pp"
        largest = max(cases, key=lambda row: row[field])
        result["vs" + key] = dict(
            rawIncreases=sum(row[field] > 0 for row in cases),
            regressions=sum(row[field] > tolerance for row in cases),
            maxDeltaPp=largest[field], worst=largest,
        )
    if details:
        result["rows"] = cases
    return result


def compare(spec, previous, candidate, baseline=None, details=False):
    tolerance = decimal(spec.get("deltaTolerancePp", 0))
    require(tolerance >= 0, "negative tolerance")
    mode = spec["mode"]
    require(mode in ("percent", "tdr"), "expected percent or tdr mode")
    names, data = (tdr if mode == "tdr" else sweep)(spec, previous, candidate, baseline)
    group = labels(spec["envelopeBy"])
    require(set(group) <= set(names), "unknown envelope axis")
    indices = [names.index(n) for n in group]
    maxima = {}
    peaks = {}
    for revision, values in data.items():
        best = {}
        for case in sorted(values):
            key = tuple(case[i] for i in indices)
            if key not in best or values[case] > values[best[key]]:
                best[key] = case
        maxima[revision] = {k: values[v] for k, v in best.items()}
        peaks[revision] = best
    envelopes = summarize(group, maxima, tolerance, True)
    for k, row in zip(sorted(maxima["candidate"]), envelopes["rows"]):
        row["peakCases"] = {r: dict(zip(names, best[k])) for r, best in peaks.items()}
    return dict(
        mode=mode, deltaTolerancePp=tolerance,
        cases=summarize(names, data, tolerance, details), envelopes=envelopes,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("spec", "previous", "candidate"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--details", action="store_true")
    parser.add_argument("--fail-on-regression", choices=("baseline", "previous", "either"))
    a = parser.parse_args()
    try:
        paths = dict(spec=a.spec, previous=a.previous, candidate=a.candidate, baseline=a.baseline)
        initial = hashes(**paths)
        settings = config(a.spec)
        check_hashes(settings, initial)
        result = compare(settings, a.previous, a.candidate, a.baseline, a.details)
        require(initial == hashes(**paths), "input changed during comparison")
        result["inputsSha256"] = initial
        print(json.dumps(result, ensure_ascii=False, default=float, allow_nan=False, indent=2))
    except (ValueError, OSError, TypeError, KeyError, AttributeError, DecimalException,
            OverflowError, csv.Error) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return int(any(
        a.fail_on_regression in (ref, "either") and result["cases"]["vs" + ref.title()]["regressions"]
        for ref in ("previous", "baseline")
    ))


if __name__ == "__main__":
    sys.exit(main())
