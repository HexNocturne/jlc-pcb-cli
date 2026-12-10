"""A USB-C sink with two independent Rd resistors and an intentionally open pin."""

import copy
import runpy
from pathlib import Path

check = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/check-circuit-intent.py")
)["check"]
spec = {
    "components": {
        "J1": {"pins": {"A5": "CC1", "B5": "CC2"}},
        "R1": {"pins": {"1": "CC1", "2": "GND"}, "properties": {"Value": "5.1k"}},
        "R2": {"pins": {"1": "CC2", "2": "GND"}, "properties": {"Value": "5.1k"}},
        "U1": {"pins": {"1": None}},
    },
    "exclusiveNets": ["CC1", "CC2"],
}
board = {"components": {}}
for ref, item in spec["components"].items():
    board["components"][ref] = {
        "props": {"Designator": ref, **item.get("properties", {})},
        "pinInfoMap": {
            p: {"number": p, "net": net or ""} for p, net in item["pins"].items()
        },
    }
assert check(spec, board)["status"] == "passed"


def fault(ref, pin, value, expected):
    data = copy.deepcopy(board)
    data["components"][ref]["pinInfoMap"][pin] = {"number": pin, "net": value}
    result = check(spec, data)
    assert result["status"] == "issues"
    assert expected == {i["rule"] for i in result["issues"]}


fault("J1", "B5", "CC1", {"pin-net", "unexpected-endpoint"})
fault("U1", "1", "GND", {"pin-net"})
fault("U1", "3", "CC2", {"unexpected-endpoint"})
wrong = copy.deepcopy(board)
wrong["components"]["R1"]["props"]["Value"] = "51k"
assert check(spec, wrong)["issues"][0]["rule"] == "property"
del wrong["components"]["U1"]["pinInfoMap"]["1"]
assert any(i["rule"] == "missing-pin" for i in check(spec, wrong)["issues"])
missing = copy.deepcopy(board)
del missing["components"]["U1"]["pinInfoMap"]["1"]["net"]
assert check(spec, missing)["status"] == "incomplete"
print("7 circuit intent cases passed")
