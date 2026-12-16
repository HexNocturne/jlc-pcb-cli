"""Run a native one-to-two-page migration and reject electrical and membership drift."""

import argparse
import copy
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile

from multi_fixture import generate

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from schematic_pages import audit, check_plan, source_evidence

PLAN = {
    "targetBoard": {"pcbUuid": "6adea4339ea31380"},
    "pages": {
        "Power": "C1 C2 D1 J1 J2 Q1 R1 R2 R3 R4 U1".split(),
        "Load": "C3 C4 C5 C6 C7 D2 Q2 R10 R5 R6 R7 R8 R9 U2 U3".split(),
    },
}


def faults(before, after):
    def rejected(expected, mutate):
        broken = copy.deepcopy(after)
        mutate(broken)
        codes = {item["code"] for item in audit(PLAN, before, broken)["issues"]}
        assert expected in codes, (expected, codes)

    def part(data, side="schematic"):
        return data[side]["components"]["breather_U2"]

    def move(data):
        data["pages"]["Load"].remove("U2")
        data["pages"]["Power"].append("U2")

    def incorrect_pin(data):
        pins = part(data)["pinInfoMap"]
        next(iter(pins.values()))["net"] = "BROKEN"

    def duplicate_channels(data):
        for side in ("schematic", "pcb"):
            attrs = data[side]["components"]["breather_U1"]["props"]
            part(data, side)["props"]["Channel ID"] = attrs["Channel ID"]

    rejected("PAGE_MEMBERSHIP", move)
    rejected("NATIVE_PAGE_COVERAGE", lambda d: d["pages"]["Power"].append("U2"))
    rejected("PIN_MAP", incorrect_pin)
    rejected("PART_CHANGED", lambda d: part(d)["props"].update(Value="changed"))
    rejected("CHANNEL", lambda d: part(d, "pcb")["props"].update({"Channel ID": "$99I9"}))
    rejected("CHANNEL", duplicate_channels)
    rejected("IDENTITY", lambda d: part(d)["props"].update({"Unique ID": "changed"}))
    # Grouping the same warnings into another batch must not hide a changed primitive.
    existing = copy.deepcopy(before)
    moved = copy.deepcopy(after)
    existing["erc"] = [dict(type="warn", rule="ATTRMATCHCODE", primitives=[
        {"primitiveId": "a"}, {"primitiveId": "b"}
    ])]
    moved["erc"] = [dict(type="warn", rule="ATTRMATCHCODE", primitives=[
        {"primitiveId": pid}
    ]) for pid in ("a", "b")]
    assert audit(PLAN, existing, moved)["status"] == "passed"
    moved["erc"][1]["primitives"][0]["primitiveId"] = "c"
    assert audit(PLAN, existing, moved)["issues"][0]["code"] == "ERC"
    rejected("SOURCE_CHANGED", lambda d: d["source"]["noConnect"].append(["missing", "yes"]))
    rejected("ERC", lambda d: d["erc"].append(dict(
        type="warn", rule="NETOBJECTONGRID", primitives=[{"primitiveId": "new"}]
    )))
    rejected("PCB_DRC", lambda d: d["drc"].update(totalCount=1))
    rejected("TARGET_CHANGED", lambda d: d["target"].update(boardUuid="wrong"))
    bad = copy.deepcopy(PLAN)
    bad["pages"]["Load"].append("U1")
    try:
        check_plan(bad)
    except ValueError:
        pass
    else:
        raise AssertionError("Accepted a reference assigned to both pages")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--cli", required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True)
    plan = out / "plan.json"
    plan.write_text(json.dumps(PLAN))
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with ZipFile(HERE / "battery-board.zip") as z:
            z.extractall(root / "original")
        project = generate(root / "candidate")
        result = out / "audit"
        subprocess.run([
            sys.executable, str(SCRIPTS / "check-schematic-pages.py"), "--cli", args.cli,
            "--before", str(root / "original/hardware/Breather.eprj3"),
            "--after", str(project), "--plan", str(plan), "--out", str(result),
        ], check=True)
        before, after, report = [
            json.loads((result / (name + ".json")).read_text()) for name in ("before", "after", "report")
        ]
        assert report["pinCount"] == 71 and len(report["refPages"]) == 26
        assert report["netPages"]["VSYS"] == ["Load", "Power"]
        faults(before, after)
        # Detect an old copy left in the working schematic directory.
        page = project.parent / "sch/Control/Power.esch2"
        stale = page.with_name("old.esch2")
        stale.write_bytes(page.read_bytes())
        try:
            source_evidence(project, after["target"])
        except ValueError as exc:
            assert "stale sheet" in str(exc)
        else:
            raise AssertionError("Accepted duplicate sheet")
        stale.rename(stale.with_suffix(".backup"))
        pcb = project.parent / "pcb/Breather.epcb2"
        pcb.write_text(pcb.read_text().replace('"x":385.8268', '"x":387.8268', 1))
        altered = source_evidence(project, after["target"])
        assert altered["pcbExceptChannels"] != after["source"]["pcbExceptChannels"]
        after["source"] = altered
        assert audit(PLAN, before, after)["issues"][0]["field"] == "pcbExceptChannels"
    print("Functional sheet migration and negative cases passed")


if __name__ == "__main__":
    main()
