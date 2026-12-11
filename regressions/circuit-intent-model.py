"""A USB-C sink with two independent Rd resistors and an intentionally open pin."""

import copy
import runpy
from pathlib import Path

scripts = Path(__file__).resolve().parents[1] / "scripts"
check = runpy.run_path(str(scripts / "check-circuit-intent.py"))["check"]
compare = runpy.run_path(str(scripts / "export-production.py"))["compare"]
spec = {
    "components": {
        "J1": {"pins": {"A5": "CC1", "B5": "CC2"}, "absentPins": ["KEY"]},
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
fault("J1", "KEY", "", {"unexpected-pin"})
wrong = copy.deepcopy(board)
wrong["components"]["R1"]["props"]["Value"] = "51k"
assert check(spec, wrong)["issues"][0]["rule"] == "property"
del wrong["components"]["U1"]["pinInfoMap"]["1"]
assert any(i["rule"] == "missing-pin" for i in check(spec, wrong)["issues"])
missing = copy.deepcopy(board)
del missing["components"]["U1"]["pinInfoMap"]["1"]["net"]
assert check(spec, missing)["status"] == "incomplete"
missing_component = copy.deepcopy(board)
del missing_component["components"]["J1"]
assert check({"components": {"J1": {"absentPins": ["KEY"]}}}, missing_component)[
    "issues"
] == [{"rule": "missing-component", "ref": "J1"}]
mechanical = copy.deepcopy(board)
mechanical["components"]["J1"]["pinInfoMap"][""] = {"number": "", "net": ""}
report = compare(board, mechanical)
assert report["status"] == "passed"
assert report["unnumberedNetlessEntries"] == {"schematic": [], "pcb": ["J1"]}
mechanical["components"]["J1"]["pinInfoMap"][""]["net"] = "GND"
assert compare(board, mechanical)["status"] == "incomplete"
print("11 circuit intent and netlist cases passed")
