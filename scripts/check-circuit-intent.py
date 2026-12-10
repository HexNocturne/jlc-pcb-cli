"""Check functional pin and component requirements against native JLCEDA netlists."""

import argparse
import json
import runpy
from pathlib import Path

read_pins = runpy.run_path(str(Path(__file__).with_name("export-production.py")))[
    "pins"
]


def check(spec, netlist):
    expected = spec["components"]
    if not isinstance(expected, dict) or not expected:
        raise ValueError("components must map designators to pin requirements")
    pins, errors = read_pins(netlist)
    properties = {
        c["props"]["Designator"]: c["props"]
        for c in netlist["components"].values()
        if c.get("props", {}).get("Designator")
    }
    issues = []
    endpoints = {}
    for ref, requirement in expected.items():
        if not isinstance(requirement.get("pins"), dict) or not requirement["pins"]:
            raise ValueError(f"missing pin requirements for {ref}")
        for number, net in requirement["pins"].items():
            if net is not None and (not isinstance(net, str) or not net):
                raise ValueError(f"expected named net or null for {ref}.{number}")
            endpoints.setdefault(net, set()).add((ref, number))
            if number not in pins.get(ref, {}):
                issues.append(dict(rule="missing-pin", ref=ref, pin=number))
            elif pins[ref][number] != (net or ""):
                issues.append(
                    dict(
                        rule="pin-net",
                        ref=ref,
                        pin=number,
                        expected=net,
                        actual=pins[ref][number],
                    )
                )
        for key, value in requirement.get("properties", {}).items():
            actual = properties.get(ref, {}).get(key)
            if not isinstance(value, str) or not value:
                raise ValueError(f"expected nonempty property {ref}.{key}")
            if actual != value:
                issues.append(
                    dict(
                        rule="property",
                        ref=ref,
                        property=key,
                        expected=value,
                        actual=actual,
                    )
                )
    for net in spec.get("exclusiveNets", []):
        if not net or net not in endpoints:
            raise ValueError(f"exclusive net lacks named endpoints: {net!r}")
        unexpected = sorted(
            (ref, p)
            for ref, numbers in pins.items()
            for p, name in numbers.items()
            if name == net and (ref, p) not in endpoints[net]
        )
        for ref, pin in unexpected:
            issues.append(dict(rule="unexpected-endpoint", ref=ref, pin=pin, net=net))
    return dict(
        status="incomplete" if errors or not pins else "issues" if issues else "passed",
        requiredComponents=len(expected),
        requiredPins=sum(map(len, endpoints.values())),
        exclusiveNets=spec.get("exclusiveNets", []),
        errors=errors,
        issues=issues,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--intent", type=Path, required=True)
    parser.add_argument("--netlist", action="append", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    spec = json.loads(args.intent.read_text(encoding="utf-8"))
    reports = []
    for path in args.netlist:
        data = json.loads(path.read_text(encoding="utf-8"))
        reports.append(dict(netlist=path.name, **check(spec, data)))
    args.out.write_text(
        json.dumps(reports, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return int(any(r["status"] != "passed" for r in reports))


if __name__ == "__main__":
    raise SystemExit(main())
