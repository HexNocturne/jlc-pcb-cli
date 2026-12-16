"""Strict project input readers shared by the offline SI and CAM comparisons."""

import csv
import hashlib
import json
import math
from decimal import Decimal, InvalidOperation


def require(test, reason):
    if not test:
        raise ValueError(reason)


def decimal(raw):
    try:
        x = Decimal(str(raw))
    except InvalidOperation as exc:
        raise ValueError(f"invalid decimal {raw!r}") from exc
    require(x.is_finite() and math.isfinite(float(x)), f"non-finite number {raw}")
    require(not x or float(x) != 0, f"numeric underflow {raw}")
    return x


def labels(values):
    require(isinstance(values, list) and values, "expected a nonempty list")
    require(all(isinstance(s, str) and s.strip() == s and s for s in values), "bad label")
    require(len(values) == len(set(values)), "duplicate label")
    return values


def config(path):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate JSON key")
        return result

    return json.loads(
        path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique,
        parse_float=decimal, parse_constant=decimal,
    )


def table(path, fields):
    labels(fields)
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, strict=True)
        header = labels(reader.fieldnames)
        missing = set(fields) - set(header)
        require(not missing, f"{path.name}: missing columns {sorted(missing)}")
        for row in reader:
            where = f"{path.name}:{reader.line_num}"
            require(None not in row and None not in row.values(), where + " malformed row")
            yield where, {k: row[k].strip() for k in fields}


def hashes(**paths):
    return {k: hashlib.sha256(p.read_bytes()).hexdigest() for k, p in paths.items() if p}


def check_hashes(spec, actual):
    for k, expected in spec.get("expectedSha256", {}).items():
        require(k != "spec" and k in actual and actual[k] == expected, f"wrong {k} revision")
