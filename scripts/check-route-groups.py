"""Audit total native trace lengths, including branches, without inferring flight times."""

import argparse
import json
import math
import runpy
from pathlib import Path

HERE = Path(__file__).resolve().parent


def limit(number):
    if type(number) not in (float, int) or not math.isfinite(number) or number < 0:
        raise ValueError("Expected finite nonnegative limit")
    return number


def check(spec, board):
    if not spec["pcbUuid"] or board["documentUuid"] != spec["pcbUuid"]:
        raise ValueError("Wrong PCB")
    if (
        not spec["nets"]
        or len(
            {x["layerId"] for x in board["stack"]["layers"] if x["kind"] == "copper"}
        )
        != spec["layers"]
    ):
        raise ValueError("Empty selection or wrong stack")
    rows, issues, groups = {}, [], []
    for net, rule in spec["nets"].items():

        def select(key, net=net):
            return [x for x in board[key] if x["net"] == net]

        lines, vias = select("lines"), select("vias")
        length = sum(math.dist(x["a"], x["b"]) for x in lines)
        pins = sorted(f"{x['ref']}.{x['pin']}" for x in select("pads"))
        if len(set(rule["pins"])) < 2:
            raise ValueError("Need two distinct pins")
        row = rows[net] = {
            "lengthMm": round(length, 6),
            "pins": pins,
            "vias": [[x["x"], x["y"]] for x in vias],
            "layers": sorted({x["layer"] for x in lines}),
            "segments": lines,
        }
        errors = []
        if not lines or not length or not math.isfinite(length):
            errors.append("missing route")
        if pins != sorted(rule["pins"]):
            errors.append("endpoints")
        if len(vias) > limit(rule["maxVias"]):
            errors.append("via budget")
        if length > limit(rule["maxMm"]):
            errors.append("length budget")
        if set(row["layers"]) - set(rule["layers"]):
            errors.append("unexpected layer")
        # Through pads are endpoints. We do not model their barrels as traces.
        unknown = [x for x in select("unsupported") if x["reason"] != "跨层或带孔焊盘"]
        if unknown:
            errors.append("unmeasured geometry")
        if errors:
            issues.append({"net": net, "errors": errors, "unsupported": unknown})
    for group in spec.get("groups", []):
        members = group["nets"]
        if len(set(members)) < 2 or len(members) != len(set(members)):
            raise ValueError("Expected distinct group members")
        lengths = [rows[n]["lengthMm"] for n in members]
        spread = round(max(lengths) - min(lengths), 6)
        groups.append(dict(**group, spreadMm=spread))
        if spread > limit(group["maxSpreadMm"]):
            issues.append({"group": group["name"], "errors": ["length spread"]})
    return {
        "status": "failed" if issues else "passed",
        "issues": issues,
        "nets": rows,
        "groups": groups,
        "pcbUuid": spec["pcbUuid"],
        "metric": "Total routed XY centerline including branches, excluding barrels and packages",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ["cli", "session", "spec", "out"]:
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    invoke = runpy.run_path(str(HERE / "repair-pcb.py"))["invoke"]
    nets = list(spec["nets"])
    snapshot = invoke(
        args,
        (HERE / "read-integrity.js").read_text(encoding="utf-8"),
        {"nets": nets, "powerNets": nets, "needCam": False},
    )
    result = check(spec, snapshot)
    Path(args.out).write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    raise SystemExit(int(bool(result["issues"])))
