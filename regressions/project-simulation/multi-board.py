"""Test the isolation of native cross-page netlists, target PCBs and copper."""

import argparse
import json
import shutil
import tempfile
from pathlib import Path

from multi_fixture import LOAD_PAGE, generate
from run import HERE, run

BREATHER_PCB = "6adea4339ea31380"
PDU_PCB = "9839221e0e4b2664"
POWER_PAGE = "d0715b47f8284fc8"


def config(out, name, spec):
    file = out / f"{name}.json"
    file.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n")
    return file


def report(out, name):
    return json.loads((out / name / "simulation.json").read_text())


def rejected(args, cfg, source, name, reason):
    result = run(args, cfg, source, args.out / name, expected=2)
    if reason not in result.stderr:
        raise ValueError(f"{name}: validation did not identify {reason!r}")


def alternate_board():
    """Use the known PCB power port, with an independent one-amp SPICE bench."""
    pdu = json.loads((HERE / "dual-regulator.json").read_text())
    return dict(
        schemaVersion=1,
        name="输出铜形的工作点对照",
        targetBoard=dict(pcbUuid=PDU_PCB),
        referenceNet=pdu["referenceNet"],
        assumptions=["理想源和 1 A 恒流负载，串联实测供电及回流铜阻。"],
        ports={key: pdu["ports"][key] for key in ("outA", "outAG", "loadA", "loadG")},
        copper=dict(outputA=pdu["copper"]["outputA"]),
        circuits=dict(
            dc=dict(
                cards=[
                    "VSUPPLY ${outA} 0 5",
                    "RCOPPER ${outA} ${loadA} ${outputA_load_load}",
                    "ILOAD ${loadA} 0 1",
                ]
            )
        ),
        cases=[
            dict(
                name="copper_drop",
                kind="load-step",
                circuit="dc",
                analysis={"type": "op"},
                vectors=dict(load="v(${loadA})"),
                checks=[
                    dict(
                        name="delivered",
                        vector="load",
                        metric="last",
                        min=4.97,
                        max=4.997,
                    )
                ],
            )
        ],
    )


def regress(args, project):
    source = ["--project", str(project), "--cli", args.cli]
    battery = json.loads((HERE / "battery-power-path.json").read_text())
    rejected(
        args,
        config(args.out, "unselected", battery),
        source,
        "missing_board",
        "Set targetBoard explicitly",
    )

    battery["targetBoard"] = {"pcbName": "Breather"}
    battery["ports"]["mux"]["pageUuid"] = POWER_PAGE
    battery["ports"]["load"]["pageUuid"] = LOAD_PAGE
    battery_cfg = config(args.out, "two_pages", battery)
    run(args, battery_cfg, source, args.out / "battery")
    result = report(args.out, "battery")
    evidence = result["evidence"]
    if (
        evidence["documentUuid"] != BREATHER_PCB
        or evidence["nativePinComparison"]["schematicPins"] != 71
        or evidence["ercCount"]
        or evidence["drcCount"]
        or len(evidence["nativeCopper"]["layers"]) != 2
        or {p["uuid"] for p in result["targetBoard"]["pages"]}
        != {POWER_PAGE, LOAD_PAGE}
        or len(evidence["availablePcbs"]) != 2
    ):
        raise ValueError("Did not capture both pages and the expected PCB copper")
    ports = result["ports"]
    if (
        ports["mux"]["schematicPageUuids"] != [POWER_PAGE]
        or ports["load"]["schematicPageUuids"] != [LOAD_PAGE]
        or not (ports["mux"]["pcbPads"] and ports["load"]["pcbPads"])
        or ports["mux"]["net"] != ports["load"]["net"]
    ):
        raise ValueError(
            "Power-page and load-page ports did not resolve on the same PCB net"
        )
    transfer = result["copper"]["system"]["transferMatrix_mOhm"][0][0]
    if not 60 < transfer < 85:
        raise ValueError(
            f"Unexpected cross-page supply/return resistance: {transfer:.3f} mΩ"
        )

    pdu_cfg = config(args.out, "other_pcb", alternate_board())
    run(args, pdu_cfg, source, args.out / "pdu")
    pdu = report(args.out, "pdu")
    other_transfer = pdu["copper"]["outputA"]["transferMatrix_mOhm"][0][0]
    if (
        pdu["targetBoard"]["pcbUuid"] != PDU_PCB
        or pdu["evidence"]["nativePinComparison"]["schematicPins"] != 242
        or pdu["evidence"]["ercCount"]
        or pdu["evidence"]["drcCount"]
        or len(pdu["evidence"]["nativeCopper"]["layers"]) != 4
        or not 10 < other_transfer < 25
    ):
        raise ValueError("Second selected PCB did not yield its own netlist and copper")

    native = args.out / "battery" / "native"
    replay = ["--native", str(native)]
    run(args, battery_cfg, replay, args.out / "replay")
    if report(args.out, "replay")["cases"] != result["cases"]:
        raise ValueError("Target PCB replay changed the simulated results")
    rejected(args, pdu_cfg, replay, "wrong_pcb_replay", "does not match targetBoard")
    battery["ports"]["load"]["pageUuid"] = POWER_PAGE
    rejected(
        args,
        config(args.out, "incorrect_page", battery),
        replay,
        "wrong_page",
        "U2 is absent from schematic page",
    )

    mixed = args.out / "mixed_capture"
    shutil.copytree(native, mixed)
    shutil.copy2(args.out / "pdu" / "native" / "board.zip", mixed / "board.zip")
    rejected(
        args,
        battery_cfg,
        ["--native", str(mixed)],
        "mixed_board_copper",
        "Native input changed: board.zip",
    )

    # Introduce a real schematic-only connectivity change on the load page.
    page = project.parent / "sch/Control/Load.esch2"
    raw = page.read_text()
    changed = raw.replace('"value":"VSYS"', '"value":"VSYS_MISMATCH"')
    if changed == raw:
        raise ValueError("Fixture is missing the load-page supply label")
    page.write_text(changed)
    rejected(
        args,
        battery_cfg,
        source,
        "cross_page_net_drift",
        "schematic and PCB netlists differ",
    )

    return dict(
        status="passed",
        cases=len(result["cases"]) + len(pdu["cases"]),
        nativeBoardPins=[71, 242],
        pageNames=[p["name"] for p in result["targetBoard"]["pages"]],
        crossPageSupplyMilliohms=transfer,
        otherBoardSupplyMilliohms=other_transfer,
        rejected=[
            "missing target",
            "wrong PCB replay",
            "wrong schematic page",
            "mixed copper files",
            "cross-page net drift",
        ],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", required=True)
    parser.add_argument("--out", type=Path, required=True)
    engine = parser.add_mutually_exclusive_group()
    engine.add_argument("--ngspice")
    engine.add_argument("--libngspice")
    args = parser.parse_args()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="jlc-multi-board-fixture-") as tmp:
        summary = regress(args, generate(Path(tmp)))
    config(args.out, "results", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
