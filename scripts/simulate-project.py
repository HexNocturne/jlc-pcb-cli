#!/usr/bin/env python3
"""Run a project-configured SPICE bench against a native JLCEDA capture."""

import argparse
import csv
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from subprocess import SubprocessError
from pathlib import Path
from string import Template

from simulation_native import acquire, captured_target, write_json
from simulation_spice import make_engine

IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
SPICE_NUMBER = re.compile(
    r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+|meg|[tgkmunpf])?", re.I
)
DIRECTIVES = {".model", ".subckt", ".ends", ".param", ".func", ".options"}
KINDS = {"sequence", "load-step", "thermal", "charge-switch"}


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError(f"Invalid identifier {value!r}")
    return value


def spice_number(value):
    if isinstance(value, bool) or not SPICE_NUMBER.fullmatch(str(value)):
        raise ValueError(f"Invalid SPICE scalar {value!r}")
    return str(value)


def number(value):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError(f"Expected finite JSON number, got {value!r}")
    return value


def add(mapping, name, value):
    if identifier(name) in mapping:
        raise ValueError(f"Duplicate template parameter {name}")
    mapping[name] = value


def bind(config, schematic, evidence, snapshot):
    components = {
        component["props"]["Designator"]: component
        for component in schematic["components"].values()
    }
    if len(components) != len(schematic["components"]):
        raise ValueError("Native schematic contains ambiguous designators")
    pins = {
        (ref, str(pin["number"])): pin["net"]
        for ref, component in components.items()
        for pin in component["pinInfoMap"].values()
    }
    nets = set(pins.values()) - {"", None}
    reference = config["referenceNet"]
    if reference not in nets:
        raise ValueError(
            f"Reference net {reference} is absent from the native schematic"
        )
    page_refs = evidence.get("schematicPageReferences", {})
    ref_pages = {}
    for page, references in page_refs.items():
        for ref in references:
            ref_pages.setdefault(ref, []).append(page)
    pad_index = {}
    for pad in snapshot["pads"]:
        pad_index.setdefault((pad["ref"], str(pad["pin"]), pad["net"]), []).append(pad)
    nodes, native = {}, {}
    net_nodes = {reference: "0"}
    for name, port in config["ports"].items():
        net = port["net"]
        if net not in nets:
            raise ValueError(f"{name}: missing native net {net}")
        ref = port.get("ref")
        pin = str(port["pin"]) if "pin" in port else None
        if bool(ref) != bool(pin) or (ref and pins.get((ref, pin)) != net):
            raise ValueError(f"{name}: native terminal {ref}.{pin} is not on {net}")
        pages = ref_pages.get(ref, [])
        if "pageUuid" in port and port["pageUuid"] not in pages:
            raise ValueError(
                f"{name}: {ref} is absent from schematic page {port['pageUuid']}"
            )
        pads = pad_index.get((ref, pin, net), [])
        if ref and not pads:
            raise ValueError(
                f"{name}: native PCB copper pad {ref}.{pin} is absent on {net}"
            )
        key = (ref, pin) if port.get("split") else net
        if port.get("split") and not ref:
            raise ValueError(f"{name}: a split node needs a terminal")
        node = net_nodes.setdefault(key, f"n{len(net_nodes)}")
        add(nodes, name, node)
        native[name] = dict(port, spiceNode=node)
        if ref:
            native[name].update(
                schematicPageUuids=pages,
                pcbPads=[
                    {field: p[field] for field in ("id", "layer", "x", "y")}
                    for p in pads
                ],
            )
    if not any("ref" in port for port in native.values()):
        raise ValueError("Configure at least one native pin binding")
    for name in config.get("benchNodes", []):
        add(nodes, name, f"bench_{name.lower()}")
    if len({name.lower() for name in nodes}) != len(nodes):
        raise ValueError("Case-insensitive node names collide")

    devices = {}
    for name, device in config.get("devices", {}).items():
        ref = device["ref"]
        props = components[ref]["props"]
        if not device["pins"] or not device["model"]:
            raise ValueError(f"{name}: model provenance and pin bindings are required")
        for pin, port in device["pins"].items():
            if pins.get((ref, pin)) != native[port]["net"]:
                raise ValueError(f"{name}: {ref}.{pin} no longer matches {port}")
        for key, expected in device.get("match", {}).items():
            if props.get(key) != expected:
                raise ValueError(f"{name}: {ref} property {key} changed")
        for key, prop in device.get("scalarProperties", {}).items():
            add(nodes, key, spice_number(props[prop].split()[0]))
        devices[name] = dict(
            ref=ref,
            pins=device["pins"],
            model=device["model"],
            value=props.get("Value"),
            device=props.get("Device"),
        )
    return nodes, native, devices


def extract_copper(config, native, snapshot, symbols):
    paths = config.get("copper", {})
    if not paths:
        return {}
    from simulation_copper import copper_tools, solve_matrix

    tools = copper_tools(snapshot)

    def terminal(alias):
        port = native[alias]
        return {key: port[key] for key in ("ref", "pin", "net", "radiusMm", "layer")}

    reports = {}
    for name, path in paths.items():
        identifier(name)
        p, n = (terminal(alias) for alias in path["source"])
        loads = path["loads"]
        if not loads:
            raise ValueError(f"{name}: configure at least one copper load")
        endpoints = [
            (identifier(load), *(terminal(alias) for alias in pair))
            for load, pair in loads.items()
        ]
        temperature = number(path["temperatureC"])
        plating = number(path["viaPlatingMm"])
        if temperature <= -273.15 or plating <= 0:
            raise ValueError(f"{name}: invalid copper temperature or via plating")
        report = solve_matrix(
            name,
            (p, n, endpoints),
            snapshot,
            *tools,
            temperature=temperature,
            plating=plating,
            omit_ground_slots=path.get("omitGroundSlotBarrels", False),
        )
        for load, row in zip(loads, report["transferMatrix_mOhm"]):
            for aggressor, drop in zip(loads, row):
                add(symbols, f"{name}_{load}_{aggressor}", f"{drop / 1000:.12g}")
        reports[name] = report
    return reports


def render(case, circuit, symbols):
    for name, value in circuit.get("parameters", {}).items():
        add(symbols, name, spice_number(value))
    for name, value in case.get("parameters", {}).items():
        if name not in circuit.get("parameters", {}):
            raise ValueError(f"Unknown case parameter {name}")
        symbols[name] = spice_number(value)
    lines = []
    for row in circuit["cards"]:
        line = Template(row).substitute(symbols).strip()
        if not line or "\n" in line or "\r" in line or ";" in line:
            raise ValueError(f"Invalid single SPICE card: {row!r}")
        if line.startswith(".") and line.split()[0].lower() not in DIRECTIVES:
            raise ValueError(f"Unsupported SPICE directive: {line}")
        lines.append(line)
    if not lines:
        raise ValueError("Empty SPICE circuit")
    analysis = case["analysis"]
    mode = analysis["type"]
    if mode == "op":
        lines.append(".op")
    elif mode == "tran":
        step = number(analysis["stepS"])
        stop = number(analysis["stopS"])
        max_step = number(analysis.get("maxStepS", step))
        if not 0 < max_step <= stop or not 0 < step <= stop:
            raise ValueError("Invalid transient interval")
        lines.append(f".tran {step} {stop} 0 {max_step}")
    else:
        raise ValueError(f"Unknown analysis {mode}")
    vectors = {}
    for name, expr in case["vectors"].items():
        value = Template(expr).substitute(symbols)
        if not re.fullmatch(r"[vi]\([a-zA-Z0-9_]+(?:,[a-zA-Z0-9_]+)?\)", value):
            raise ValueError(
                f"Unsupported observation {value!r}. Use a named B source for expressions."
            )
        add(vectors, name, value)
    if not vectors:
        raise ValueError("Configure at least one observed vector")
    return "\n".join(["Project-configured SPICE analysis", *lines, ".end", ""]), vectors


def window(times, values, bounds):
    begin, end = map(number, bounds)
    if not times[0] <= begin <= end <= times[-1]:
        raise ValueError(
            f"Window {bounds} outside simulated time {times[0]}–{times[-1]}"
        )
    from bisect import bisect_left, bisect_right

    def interpolate(t):
        i = bisect_left(times, t)
        if times[i] == t:
            return values[i]
        fraction = (t - times[i - 1]) / (times[i] - times[i - 1])
        return values[i - 1] + fraction * (values[i] - values[i - 1])

    if begin == end:
        return [begin], [interpolate(begin)]
    left, right = bisect_right(times, begin), bisect_left(times, end)
    return [begin, *times[left:right], end], [
        interpolate(begin),
        *values[left:right],
        interpolate(end),
    ]


def measure(rows, case, vectors):
    names = list(vectors)
    times = [row[0] for row in rows]
    transient = case["analysis"]["type"] == "tran"
    if transient and (
        any(a >= b for a, b in zip(times, times[1:]))
        or not math.isclose(times[-1], case["analysis"]["stopS"], rel_tol=1e-8)
    ):
        raise ValueError("Incomplete or nonmonotonic transient")
    results, values = {}, {}
    for item in case["checks"]:
        name = identifier(item["name"])
        if name in results:
            raise ValueError(f"Duplicate measurement {name}")
        kind = item["metric"]
        if kind == "difference":
            first, second = item["checks"]
            before, after = values[first], values[second]
            value = None if before is None or after is None else after - before
        else:
            column = names.index(item["vector"]) + 1
            observed = [row[column] for row in rows]
            ts, series = times, observed
            if transient and "windowS" in item:
                ts, series = window(times, observed, item["windowS"])
            if kind == "last":
                value = series[-1]
            elif kind == "min":
                value = min(series)
            elif kind == "max":
                value = max(series)
            elif kind == "peakToPeak":
                value = max(series) - min(series)
            elif kind in ("mean", "integral"):
                if ts[0] == ts[-1]:
                    raise ValueError(f"{name}: expected a nonzero time window")
                value = sum(
                    (b - a) * (x + y) / 2
                    for a, b, x, y in zip(ts, ts[1:], series, series[1:])
                )
                if kind == "mean":
                    value /= ts[-1] - ts[0]
            elif kind in ("firstRise", "firstFall", "timeBelow"):
                if not transient or len(ts) < 2:
                    raise ValueError(f"{name}: expected a transient time window")
                threshold = number(item["threshold"])
                value = 0.0 if kind == "timeBelow" else None
                for a, b, x, y in zip(ts, ts[1:], series, series[1:]):
                    if (x < threshold) == (y < threshold):
                        if kind == "timeBelow" and x < threshold:
                            value += b - a
                        continue
                    crossing = a + (b - a) * (threshold - x) / (y - x)
                    if kind == "timeBelow":
                        value += crossing - a if x < threshold else b - crossing
                    elif (kind == "firstRise") == (x < y):
                        value = crossing
                        break
            else:
                raise ValueError(f"Unknown measurement {kind}")
        values[name] = value
        lower = number(item["min"]) if "min" in item else None
        upper = number(item["max"]) if "max" in item else None
        if lower is not None and upper is not None and lower > upper:
            raise ValueError(f"{name}: minimum exceeds maximum")
        if value is not None:
            number(value)
        passed = (
            value is not None
            and (lower is None or value >= lower)
            and (upper is None or value <= upper)
        )
        results[name] = {
            **item,
            "value": value,
            "status": "passed" if passed else "failed",
        }
    if not results or not any(
        "min" in item or "max" in item for item in results.values()
    ):
        raise ValueError("Each case needs at least one acceptance limit")
    return results


def run(config, config_sha, capture, out, engine):
    from simulation_copper import read_capture

    evidence, snapshot = read_capture(capture)
    schematic = json.loads((capture / "schematic-netlist.json").read_text())
    target = captured_target(evidence, config.get("targetBoard"))
    symbols, ports, devices = bind(config, schematic, evidence, snapshot)
    copper = extract_copper(config, ports, snapshot, symbols)
    report = dict(
        config=config["name"],
        configSha256=config_sha,
        targetBoard=target,
        engine=engine.name,
        evidence=evidence,
        assumptions=config["assumptions"],
        ports=ports,
        devices=devices,
        copper=copper,
        cases={},
    )
    out.mkdir(parents=True, exist_ok=True)
    for case in config["cases"]:
        name = identifier(case["name"])
        if name in report["cases"] or case["kind"] not in KINDS:
            raise ValueError(f"Repeated case name or invalid kind: {name}")
        circuit = config["circuits"][case["circuit"]]
        deck, vectors = render(case, circuit, symbols.copy())
        folder = out / name
        folder.mkdir()
        (folder / "bench.cir").write_text(deck)
        cwd = Path.cwd()
        with tempfile.TemporaryDirectory(prefix="jlc-spice-") as scratch:
            try:
                os.chdir(scratch)
                rows = engine.run(deck, list(vectors.values()))
            finally:
                os.chdir(cwd)
                (folder / "ngspice.log").write_text(engine.last_log)
        with (folder / "vectors.csv").open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(
                ["timeS" if case["analysis"]["type"] == "tran" else "scale", *vectors]
            )
            writer.writerows(rows)
        checks = measure(rows, case, vectors)
        passed = all(item["status"] == "passed" for item in checks.values())
        report["cases"][name] = dict(
            kind=case["kind"],
            circuit=case["circuit"],
            analysis=case["analysis"],
            checks=checks,
            status="passed" if passed else "failed",
        )
        print(f"{name} {'passed' if passed else 'failed'}", flush=True)
    report["status"] = (
        "passed"
        if all(c["status"] == "passed" for c in report["cases"].values())
        else "failed"
    )
    write_json(out / "simulation.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--project", type=Path)
    source.add_argument("--native", type=Path)
    parser.add_argument("--cli")
    parser.add_argument("--out", type=Path, required=True)
    engine = parser.add_mutually_exclusive_group()
    engine.add_argument("--ngspice")
    engine.add_argument("--libngspice")
    args = parser.parse_args()
    if args.project and not args.cli:
        parser.error("--project requires --cli")
    try:
        config_bytes = args.config.read_bytes()
        config = json.loads(config_bytes)
        if (
            config["schemaVersion"] != 1
            or not config["assumptions"]
            or not config["cases"]
        ):
            raise ValueError("Schema version 1 requires assumptions and cases")
        args.out.mkdir(parents=True, exist_ok=False)
        native = args.native
        if args.project:
            native = args.out / "native"
            acquire(
                args.cli,
                args.project.resolve(),
                native,
                require_clean=False,
                target_board=config.get("targetBoard"),
            )
        report = run(
            config,
            hashlib.sha256(config_bytes).hexdigest(),
            native,
            args.out,
            make_engine(args.ngspice, args.libngspice),
        )
        return 0 if report["status"] == "passed" else 1
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OSError,
        RuntimeError,
        SubprocessError,
    ) as exc:
        print(f"Simulation error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
