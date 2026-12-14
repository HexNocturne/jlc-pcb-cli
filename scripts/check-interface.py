"""Screen configured interface models against an isolated native EDA acquisition."""

import argparse
import json
import math
import runpy
from pathlib import Path

from gerbonara.ipc356 import Netlist
from gerbonara.utils import MM
from interface_models import IPC_MM, adc, differential, require, returns, timing
from simulation_copper import read_capture
from simulation_native import acquire, captured_target, sha, write_json

HERE = Path(__file__).resolve().parent
MODELS = {
    "timing": "Unique XY paths and through vias, independent early/late common-clock extremes. No packages or asynchronous edges.",
    "differential": "Two quasi-static cuts at fixed pitch and isolated traces. No 3D launch, bends or full-length reference certification.",
    "returns": "Nearest equal-bore plated return contacting both references. Direct copper ray, external inductance and lossless symmetric T, no spreading or parallel path model.",
    "adc": "Ratiometric divider and RC, two-capacitor tracking with recurring full-scale mismatch. White SNR proxy excludes coherent averaging gain. Do not add quantization and kT/C to the SNR proxy.",
}


def unique(items):
    result = dict(items)
    require(len(result) == len(items), "Duplicate JSON key")
    return result


def read(path):
    return json.loads(path.read_text(), object_pairs_hook=unique)


def bind(spec, folder):
    parts = spec["parts"]
    require(parts, "Missing part models")
    if "adc" in spec:
        adc_config = spec["adc"]
        # Bind every signal node of the unbuffered divider to exactly its modeled loads.
        for pins in (
            [adc_config["divider"][1], adc_config["series"][0]],
            [adc_config["series"][1], adc_config["shunt"][0], adc_config["input"]],
        ):
            name, num = pins[0].rsplit(".", 1)
            net = parts[name]["pins"][num]
            require(
                sorted(spec["routes"]["nets"][net]["pins"]) == sorted(pins),
                f"ADC topology or extra load on {net}",
            )
    for file in ("schematic-netlist.json", "pcb-netlist.json"):
        native = read(folder / file)
        items = unique(
            [
                (x["props"]["Designator"], x)
                for x in native["components"].values()
                if x["props"].get("Designator") in parts
            ]
        )
        for name, part in parts.items():
            require(name in items, f"{file} missing {name}")
            item = items[name]
            props = item["props"]
            require(
                part["mpn"]
                and props["Manufacturer Part"] == part["mpn"]
                and props.get("Value") == part.get("value"),
                f"{file} {name} MPN or value mismatch",
            )
            require(part["pins"], f"No pins for {name}")
            for pin, net in part["pins"].items():
                require(
                    net and item["pinInfoMap"].get(pin, {}).get("net") == net,
                    f"{file} {name}.{pin} expected {net}",
                )
    for net, rule in spec["routes"]["nets"].items():
        for label in rule["pins"]:
            name, pin = label.rsplit(".", 1)
            require(
                parts[name]["pins"][pin] == net, f"Unbound route pin {label} on {net}"
            )


def copper(folder, snap, layers):
    islands, barrels = {}, set()

    def barrel(shape, circle, contacts, labels):
        if circle and len(labels) == 1:
            # Combined PTH and via-only drill files can repeat the same physical hit.
            barrels.add((labels[0], circle, frozenset(contacts)))

    dfm = runpy.run_path(str(HERE / "production-dfm.py"))["run"](
        folder / "board.zip",
        folder / "board.356",
        expected_layers=len(layers),
        inspect_copper=islands.__setitem__,
        inspect_barrel=barrel,
    )
    require(
        dfm["status"] == "passed",
        f"Production DFM {dfm['status']} {str(dfm.get('issues', []))[:500]}",
    )
    mapping = dict(zip(layers, islands, strict=True))

    def plane(layer, net):
        polys = [poly for poly, names in islands[mapping[layer]] if names == (net,)]
        require(polys, f"No connected {net} copper on {layer}")
        return max(polys, key=lambda poly: poly.area)

    pads, drills = {}, []
    for t in Netlist.open(folder / "board.356").test_records:
        if t.x is None or t.y is None:
            continue
        p = (MM(t.x, t.unit), MM(t.y, t.unit))
        if t.is_via and t.is_plated:
            d = MM(t.hole_dia, t.unit)
            hits = [
                ct
                for net, pt, ct in barrels
                if net == t.net_name
                and math.dist(pt[:2], p) < IPC_MM
                and abs(pt[2] - d) < IPC_MM
            ]
            require(len(hits) == 1, f"Unresolved plated drill {t.net_name} {p}")
            drills.append(
                (t.net_name, p, d, {k for k, ext in mapping.items() if ext in hits[0]})
            )
        elif t.ref_des and t.pin:
            label = f"{t.ref_des}.{t.pin}"
            hits = [
                x
                for x in snap["pads"]
                if x["ref"] == t.ref_des
                and str(x["pin"]) == str(t.pin)
                and x["net"] == t.net_name
                and math.dist((x["x"], x["y"]), p) < IPC_MM
            ]
            if len(hits) == 1:
                pads[label] = (p, hits[0]["layer"])
    require(
        len(drills) == dfm["coverage"]["viaDrills"]["verifiedVias"],
        "IPC via count mismatch",
    )
    for v in snap["vias"]:
        point = (v["x"], v["y"])
        require(
            v["viaType"] == 0
            and sum(
                n == v["net"]
                and math.dist(pt, point) < IPC_MM
                and abs(v["holeMm"] - dia) < IPC_MM
                for n, pt, dia, _ in drills
            )
            == 1,
            f"Unverified through via {v['id']}",
        )
    return mapping, plane, pads, drills, dfm


def analyze(spec, folder):
    enabled = set(spec) & MODELS.keys()
    require(
        enabled and not set(spec) - MODELS.keys() - {"targetBoard", "parts", "routes"},
        "Unknown or absent analysis",
    )
    evidence, snap = read_capture(folder)
    target = captured_target(evidence, spec["targetBoard"])
    require(target and evidence["drcCount"] == 0, "Missing target or DRC errors")
    bind(spec, folder)
    check = runpy.run_path(str(HERE / "check-route-groups.py"))["check"]
    routes = check(dict(pcbUuid=target["pcbUuid"], **spec["routes"]), snap)
    nets = routes["nets"]
    for issue in routes["issues"]:
        require(
            not set(issue["errors"])
            & {"missing route", "endpoints", "unmeasured geometry"},
            str(issue),
        )
    layers = runpy.run_path(str(HERE / "integrity-power.py"))["copper_layers"](
        snap["stack"], True
    )
    mapping, plane, pads, drills, dfm = copper(folder, snap, layers)
    issues = [dict(analysis="routes", **issue) for issue in routes["issues"]]
    warnings = []
    report = {
        "target": target,
        "inputs": evidence["sha256"],
        "drcCount": evidence["drcCount"],
        "ercCount": evidence["ercCount"],
        "procurementWarnings": [
            item["rule"] for item in evidence["procurementErcWarnings"]
        ],
        "routeSummary": {
            n: {k: row[k] for k in ("pins", "layers", "lengthMm", "vias")}
            for n, row in nets.items()
        },
        "groups": routes["groups"],
        "dfm": dfm["status"],
        "verifiedVias": len(drills),
        "assumptions": {k: v for k, v in MODELS.items() if k in enabled},
        "config": spec,
        "issues": issues,
        "diagnostics": warnings,
    }
    if "timing" in enabled:
        t = report["timing"] = timing(nets, pads, spec["timing"])
        for name, rows in t["margin"].items():
            for net, row in rows.items():
                if not row["passed"]:
                    (issues if row["required"] else warnings).append(
                        dict(
                            analysis="timing",
                            scenario=name,
                            net=net,
                            **t["paths"][net],
                            **row,
                        )
                    )
    if "differential" in enabled:
        c = spec["differential"]
        d = report["differential"] = differential(
            nets, snap["stack"], c, plane(c["referenceLayer"], c["referenceNet"])
        )
        for pair in d["pairs"]:
            for case in pair["cases"]:
                for cut in ("closestParallel", "uncoupled"):
                    if not case[cut]["inside"]:
                        (issues if case["required"] else warnings).append(
                            dict(
                                analysis="differential",
                                pair=pair["pair"],
                                xyMm=pair["xyMm"],
                                corner=case["corner"],
                                cut=cut,
                                **case[cut],
                            )
                        )
    if "returns" in enabled:
        c = spec["returns"]
        planes = {mapping[k]: plane(k, c["referenceNet"]) for k in c["referenceLayers"]}
        r = report["returns"] = returns(nets, drills, layers, planes, c)
        for row in r["transitions"]:
            if row["violations"]:
                issues.append(
                    {
                        "analysis": "returns",
                        "net": row["net"],
                        "xyMm": row["via"],
                        "nearestReturn": row["nearestReturn"],
                        "spacingMm": row["spacingMm"],
                        "gapOnReturnRayMm": row["gapOnReturnRayMm"],
                        "violations": row["violations"],
                    }
                )
    if "adc" in enabled:
        c = spec["adc"]
        a = report["adc"] = adc(c, spec["parts"])
        a["inputPin"] = c["input"]
        a["xyMm"] = pads[c["input"]][0]
        if a["violations"]:
            issues.append(
                {
                    "analysis": "adc",
                    "pin": c["input"],
                    "xyMm": a["xyMm"],
                    "violations": a["violations"],
                    "worst": a["worst"],
                }
            )
    require(
        all(sha(folder / name) == value for name, value in evidence["sha256"].items()),
        "Native input changed during analysis",
    )
    report["status"] = "failed" if issues else "passed"
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--cli", required=True)
    parser.add_argument("--spec", "--config", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    project = args.project.resolve()
    if out.is_relative_to(project.parent) or out.exists():
        parser.error("Use a new output directory outside the project")
    out.mkdir(parents=True)
    try:
        require(
            project.is_file() and project.suffix == ".eprj3", "Need a folder project"
        )
        digest = sha(args.spec)
        spec = read(args.spec)
        require(digest == sha(args.spec), "Configuration changed")
        names = set(spec["routes"]["nets"])
        for kind in ("returns", "differential"):
            if kind in spec:
                names.add(spec[kind]["referenceNet"])
        folder = out / "native"
        acquire(args.cli, project, folder, names, target_board=spec["targetBoard"])
        report = analyze(spec, folder)
        report["configSha256"] = digest
        write_json(out / "report.json", report)
        print(
            report["status"],
            len(report["issues"]),
            "violations,",
            len(report["diagnostics"]),
            "diagnostics",
        )
        return int(bool(report["issues"]))
    except Exception as error:  # noqa: BLE001 - always record incomplete CLI evidence
        detail = f"{type(error).__name__}: {error}"
        write_json(out / "report.json", {"status": "incomplete", "error": detail})
        print(detail)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
