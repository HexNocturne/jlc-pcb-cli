"""Compare Rev A and Rev B from two native acquisitions or the maintained EDA fixtures."""

import argparse
import itertools
import json
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import asdict, replace
from pathlib import Path

import budget
import sequence
import transient
import trial
from acquire import SCRIPTS, acquire, sha, write_json
from run import native_inputs

HERE = Path(__file__).resolve().parent
PDOS = (9, 12, 15)
REFERENCE_LOADS = {9: 2.589290670873597, 12: 3.0, 15: 3.0}
ROOM_LOADS = {9: 2.35, 12: 3.0, 15: 3.0}
HOT_LOADS = {9: 1.80, 12: 1.90, 15: 1.90}
BANDS = ((4.75, 5.25), (3.135, 3.465))
ROOM_THERMAL_TARGET = replace(
    budget.NOMINAL, thetaSelf_K_W=(35, 35, 65, 27, 27), thetaMutual_K_W=4
)
HOT_THERMAL_TARGET = replace(
    budget.HOT, thetaSelf_K_W=(45, 45, 75, 38, 38), thetaMutual_K_W=8
)


def acquire_fixture(cli, rev, target, project=None):
    if project:
        acquire(cli, project.resolve(), target)
        return
    with tempfile.TemporaryDirectory(prefix=f"jlc-pdu-{rev}-") as folder:
        with zipfile.ZipFile(HERE / f"{rev}.zip") as fixture:
            fixture.extractall(folder)
        acquire(cli, Path(folder) / "hardware/PDU.eprj3", target)


def dfm(native, dest):
    subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "production-dfm.py"),
            "--gerber",
            str(native / "board.zip"),
            "--ipc",
            str(native / "board.356"),
            "--layers",
            "4",
            "--out",
            str(dest),
        ],
        check=True,
    )


def sequence_cases(a, b):
    cases = [
        sequence.Case(f"{old}-to-{new}-{mode}", old, new, f"switch-{mode}")
        for old, new in itertools.permutations(PDOS, 2)
        for mode in ("hold", "release")
    ]
    cases.extend(sequence.Case(f"cold-{v}", 5, v, "cold") for v in PDOS)
    cases.extend(c for c in sequence.cases() if c.kind in ("ovlo-reset", "breaker"))
    a_results = {c.name: sequence.simulate(a, c)[0] for c in cases}
    b_results = {c.name: sequence.simulate(b, c)[0] for c in cases}
    envelope = []
    for window, pulse in itertools.product((5.0, 20.0, 50.0), (15.0, 22.0)):
        case = sequence.Case(
            f"15-to-9-pg-{window:g}-hold-{pulse:g}",
            15,
            9,
            "switch-release",
            pd_window_ms=window,
            bleed_hold_ms=pulse,
            k_cap_in=1.2,
            k_cap_out=0.45,
        )
        result, _ = sequence.simulate(replace(b, bleed_ohm=b.bleed_ohm * 1.05), case)
        envelope.append({"pgWindowMs": window, "holdMs": pulse, **result})
    return {
        "revA": a_results,
        "revB": b_results,
        "dischargeTolerance": envelope,
        "netlistParameters": {"revA": asdict(a), "revB": asdict(b)},
    }


def pwm_cases(ra, rb, a_board, b_board, a_trip, b_trip):
    results = []
    nominal_a = replace(transient.NOMINAL, source_limit_a=a_trip)
    nominal_b = replace(transient.NOMINAL, source_limit_a=b_trip)
    fractions = [120e-6 / r.cout for r in rb]
    conservative = replace(
        transient.STRESS,
        cout_fraction=max(fractions),
        output_esr_ohm=0.006,
        outer_bandwidth_hz=12000,
        source_limit_a=b_trip * 0.85 / 1.01,
    )

    def test(label, rails, board, pd, load, corner, bias, step, phase, divisions=16):
        biased = [replace(r, volts=r.volts * (1 + bias)) for r in rails]
        observed = transient.pwm_case(
            biased,
            board,
            pd * (0.95 if corner is conservative else 1),
            (load, load),
            step,
            phase,
            corner,
            subdivisions=divisions,
        )
        return {
            "group": label,
            "pdoNominal_V": pd,
            "outputSetpointOffset": bias,
            "withinFixedOutputBand": all(
                lo <= min(r["loadRiseMin_V"], r["loadReleaseMin_V"])
                and max(r["loadRiseMax_V"], r["loadReleaseMax_V"]) <= hi
                for r, (lo, hi) in zip(observed["rails"], BANDS)
            ),
            **observed,
        }

    for pd, phase in itertools.product(PDOS, (0.0, 0.5)):
        load = REFERENCE_LOADS[pd]
        results.append(
            test("revA-reference", ra, a_board, pd, load, nominal_a, 0, "both", phase)
        )
        results.append(
            test("revB-reference", rb, b_board, pd, load, nominal_b, 0, "both", phase)
        )
        for bias in (-0.018, 0.018):
            results.append(
                test(
                    "revB-room",
                    rb,
                    b_board,
                    pd,
                    ROOM_LOADS[pd],
                    nominal_b,
                    bias,
                    "both",
                    phase,
                    32,
                )
            )
            results.append(
                test(
                    "revB-hot",
                    rb,
                    b_board,
                    pd,
                    HOT_LOADS[pd],
                    conservative,
                    bias,
                    "both",
                    phase,
                )
            )
        for step in ("5V", "3V3"):
            results.append(
                test("revB-single", rb, b_board, pd, 3.0, nominal_b, 0, step, phase)
            )
    for pd in PDOS:
        reduced = [replace(r, cout=r.cout * 110 / 120) for r in rb]
        results.append(
            test(
                "revB-110uF-sensitivity",
                reduced,
                b_board,
                pd,
                HOT_LOADS[pd],
                conservative,
                -0.018,
                "both",
                0.5,
            )
        )
        results.append(
            test(
                "revB-hot-overload",
                rb,
                b_board,
                pd,
                REFERENCE_LOADS[pd],
                conservative,
                -0.018,
                "both",
                0.5,
            )
        )
    return results


def operating_points(copper, corner, loads):
    data = budget.prepared(copper)
    return {
        pd: budget.solve(data, corner, pd, (current, current))
        for pd, current in loads.items()
    }


def compare(a_native, b_native, out, a_copper=None, b_copper=None, material_trial=None):
    inhibit_value = (
        trial.verify_parts(b_native, material_trial) if material_trial else "2N7002K"
    )
    inputs = []
    for name, native, cache in (
        ("rev-a", a_native, a_copper),
        ("rev-b", b_native, b_copper),
    ):
        dest = out / name
        dest.mkdir()
        dfm(native, dest / "production-dfm.json")
        evidence, layout, copper = native_inputs(native, dest, cache)
        netlist = json.loads((native / "schematic-netlist.json").read_text())
        inputs.append((evidence, layout, copper, netlist))
    (a_ev, a_layout, a_cu, a_net), (b_ev, b_layout, b_cu, b_net) = inputs

    a_seq = sequence.extract(a_net, a_cu)
    b_seq = sequence.extract(b_net, b_cu, inhibit_value=inhibit_value)
    if (
        a_seq.bleed_ohm
        or not 446.5 <= b_seq.bleed_ohm <= 493.5
        or not 15 <= b_seq.bleed_hold_ms <= 22
    ):
        raise ValueError("Rev A/B active-discharge fixture identity mismatch")
    if b_seq.cout_uF != (188.0, 188.0) or min(b_seq.tss_ms) < 3.3:
        raise ValueError(
            "Rev B output capacitors or soft-start differ from the fixture"
        )
    sequence_report = sequence_cases(a_seq, b_seq)
    write_json(out / "sequence.json", sequence_report)

    ra, a_board, a_trip = transient.read_inputs(a_net, a_layout, a_cu)
    rb, b_board, b_trip = transient.read_inputs(b_net, b_layout, b_cu)
    steps = pwm_cases(ra, rb, a_board, b_board, a_trip, b_trip)
    write_json(out / "transient.json", steps)
    hot_loads = operating_points(b_cu, HOT_THERMAL_TARGET, HOT_LOADS)
    thermal = {
        "revA": budget.evaluate(a_cu),
        "revBMeasuredCopperRevAThermal": budget.evaluate(b_cu),
        "revBThermalTarget": budget.evaluate(
            b_cu, ROOM_THERMAL_TARGET, HOT_THERMAL_TARGET
        ),
        "revBHotDerating": hot_loads,
        "roomSameLoadComparison": {
            "revA": operating_points(a_cu, budget.NOMINAL, REFERENCE_LOADS),
            "revBCopperOnly": operating_points(b_cu, budget.NOMINAL, REFERENCE_LOADS),
            "revBThermalTarget": operating_points(
                b_cu, ROOM_THERMAL_TARGET, REFERENCE_LOADS
            ),
        },
    }
    write_json(out / "thermal.json", thermal)

    b_seq_cases = sequence_report["revB"]
    b_nominal = [x for x in steps if x["group"] in ("revB-room", "revB-hot")]
    a_to9 = sequence_report["revA"]["15-to-9-release"][
        "under_95_pct_ms_after_transition"
    ]
    b_to9 = b_seq_cases["15-to-9-release"]["under_95_pct_ms_after_transition"]
    accepted = {
        "revA220msDownshiftBaseline": 215 <= max(a_to9) <= 225,
        "revB45msNominalDownshift": 0 < max(b_to9) <= 45,
        "revBShortGapHold": all(
            x["under_95_pct_ms_after_transition"][1] <= 45
            and not x["source_fallback"]
            and not x["efuse_trips"]
            for x in sequence_report["dischargeTolerance"]
            if x["pgWindowMs"] <= 20
        ),
        "revBHoldPGKeepsOutputs": all(
            max(r["under_95_pct_ms_after_transition"]) == 0
            for n, r in b_seq_cases.items()
            if n.endswith("-hold")
        ),
        "revBColdStartSequence": all(
            all(key in times for key in ("U4_PG", "U2_PG", "U3_PG_MODEL"))
            and times["U4_PG"] < times["U2_PG"] < times["U3_PG_MODEL"]
            for x in (b_seq_cases[f"cold-{v}"] for v in PDOS)
            for times in (
                {e["signal"]: e["ms"] for e in x["events"] if e["value"] is True},
            )
        ),
        "revBEFuseOverloadStillTrips": b_seq_cases["9v-dual-3a-efuse-breaker"][
            "efuse_trips"
        ]
        > 0,
        "revBJointSteps": all(
            x["withinFixedOutputBand"]
            and x["noInputUvLO"]
            and x["sourceLimitDuration_us"] < 0.5
            and all(r["loadedRippleAt20MHz_mVpp"] is not None for r in x["rails"])
            for x in b_nominal
        ),
        "revBCapacitanceGuardBand": all(
            x["withinFixedOutputBand"] and x["noInputUvLO"]
            for x in steps
            if x["group"] == "revB-110uF-sensitivity"
        ),
        "revBNineVoltOverloadStillDetected": any(
            not x["noInputUvLO"] or x["sourceLimitDuration_us"] >= 0.5
            for x in steps
            if x["group"] == "revB-hot-overload" and x["pdoNominal_V"] == 9
        ),
        "revBHotDeratingUnderThermalTarget": all(
            max(x["temperature_C"].values()) <= 110 for x in hot_loads.values()
        ),
    }
    results = ["sequence.json", "transient.json", "thermal.json"]
    if material_trial:
        trial_report = trial.evaluate(
            material_trial, b_seq, rb, b_board, b_trip, ROOM_LOADS, HOT_LOADS, BANDS
        )
        accepted.update(trial_report["checks"])
        write_json(out / "material-trial.json", trial_report)
        results.append("material-trial.json")
    report = {
        "status": "passed" if all(accepted.values()) else "issues",
        "checks": accepted,
        "nominalDownshiftOutage_ms": {"revA": a_to9, "revB": b_to9},
        "nativeA": a_ev,
        "nativeB": b_ev,
        "resultsSha256": {name: sha(out / name) for name in results},
        "modelNotes": [
            "A/B netlists, copper resistance and connectivity are tied to each CLI capture.",
            "The CH224A PD waveform, hold time coefficient, reference errors and switching control loop are modeled.",
            "Rev B thermal targets are assumed board-level thermal resistances, pending measurement.",
            "The 5% acceptance band is measured at J3. The raw PD terminal is unloaded.",
        ],
    }
    write_json(out / "comparison.json", report)
    print(
        json.dumps({"status": report["status"], "checks": accepted}, indent=2),
        flush=True,
    )
    return int(not all(accepted.values()))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cli")
    p.add_argument(
        "--project", type=Path, help="use this Rev B project instead of the fixture"
    )
    p.add_argument("--out", type=Path, required=True)
    p.add_argument(
        "--material-trial", type=Path, help="Board-owned material trial profile"
    )
    for rev in ("a", "b"):
        p.add_argument(f"--{rev}-native", type=Path)
        p.add_argument(f"--{rev}-copper", type=Path)
    o = p.parse_args()
    if not o.cli and not (o.a_native and o.b_native):
        p.error("provide --cli or both native captures")
    if o.project and (o.b_native or not o.cli):
        p.error("--project requires --cli and replaces --b-native")
    o.out = o.out.resolve()
    o.out.mkdir(parents=True, exist_ok=False)
    a_native, b_native = (
        o.a_native or o.out / "a-native",
        o.b_native or o.out / "b-native",
    )
    if not o.a_native:
        acquire_fixture(o.cli, "rev-a", a_native)
    if not o.b_native:
        acquire_fixture(o.cli, "rev-b", b_native, o.project)
    profile = json.loads(o.material_trial.read_text()) if o.material_trial else None
    return compare(a_native, b_native, o.out, o.a_copper, o.b_copper, profile)


if __name__ == "__main__":
    sys.exit(main())
