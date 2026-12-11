"""Evaluate a board-owned material substitution profile with the Rev B models."""

import itertools
import json
import math
from dataclasses import replace

import sequence
import transient


def verify_parts(native, profile):
    fields = ("Supplier Part", "Manufacturer Part", "Value", "FootprintName")
    expected = {}
    for row in profile["parts"]:
        for ref in row["references"]:
            if ref in expected:
                raise ValueError(f"Repeated trial part {ref}")
            expected[ref] = tuple(
                row[key] for key in ("code", "mpn", "value", "footprint")
            )
    for name in ("schematic-netlist.json", "pcb-netlist.json"):
        netlist = json.loads((native / name).read_text())
        actual = {
            p["props"]["Designator"]: p["props"] for p in netlist["components"].values()
        }
        for ref, wanted in expected.items():
            if tuple(actual.get(ref, {}).get(field) for field in fields) != wanted:
                raise ValueError(f"{name}: trial selection readback differs at {ref}")
    if profile["inhibitRef"] not in expected:
        raise ValueError("Trial inhibit reference must identify a verified part")
    return expected[profile["inhibitRef"]][2]


def evaluate(profile, seq, rails, board, trip, room_loads, hot_loads, bands):
    esr = profile["equivalentEsrMilliOhm"] / 1000
    if not math.isfinite(esr) or esr <= 0:
        raise ValueError("Trial output ESR must be finite and positive")
    report = []
    for corner in profile["capacitanceCorners"]:
        caps = tuple(corner["effectiveMicrofarads"])
        if len(caps) != len(rails) or not all(math.isfinite(x) and x > 0 for x in caps):
            raise ValueError(
                "Trial requires a positive effective capacitance for each rail"
            )
        condition = corner["operatingCondition"]
        if condition not in {"room", "hot"}:
            raise ValueError(f"Unknown trial operating condition {condition}")
        hot = condition == "hot"
        loads = hot_loads if hot else room_loads
        base = transient.STRESS if hot else transient.NOMINAL
        model = replace(
            base,
            cout_fraction=1,
            output_esr_ohm=esr,
            outer_bandwidth_hz=12000 if hot else base.outer_bandwidth_hz,
            source_limit_a=trip * 0.85 / 1.01 if hot else trip,
        )
        for pd, offset, phase in itertools.product(loads, (-0.018, 0.018), (0, 0.5)):
            adjusted = [
                replace(r, cout=c * 1e-6, volts=r.volts * (1 + offset))
                for r, c in zip(rails, caps)
            ]
            observed = transient.pwm_case(
                adjusted,
                board,
                pd * 0.95 if hot else pd,
                (loads[pd],) * len(rails),
                "both",
                phase,
                model,
                subdivisions=16 if hot else 32,
            )
            in_band = all(
                lo <= min(r["loadRiseMin_V"], r["loadReleaseMin_V"])
                and max(r["loadRiseMax_V"], r["loadReleaseMax_V"]) <= hi
                for r, (lo, hi) in zip(observed["rails"], bands)
            )
            report.append(
                dict(
                    trialCorner=corner["name"],
                    effectiveMicrofarads=caps,
                    pdoNominal_V=pd,
                    outputSetpointOffset=offset,
                    phase=phase,
                    withinFixedOutputBand=in_band,
                    **observed,
                )
            )
    timings = []
    for caps, scales in itertools.product(
        profile["sequenceEffectiveMicrofarads"], profile["timingPartScales"]
    ):
        if (
            len(caps) != len(rails)
            or not all(math.isfinite(x) and x > 0 for x in caps)
            or not math.isfinite(scales)
            or scales <= 0
        ):
            raise ValueError("Invalid trial timing or capacitance bound")
        revised = replace(
            seq, cout_uF=tuple(caps), bleed_hold_ms=seq.bleed_hold_ms * scales
        )
        case = sequence.Case(
            "material-trial-15-to-9", 15, 9, "switch-release", k_cap_out=1
        )
        observed, _ = sequence.simulate(revised, case)
        timings.append(
            dict(
                effectiveMicrofarads=caps,
                holdMs=revised.bleed_hold_ms,
                outageMs=observed["under_95_pct_ms_after_transition"],
                sourceFallback=observed["source_fallback"],
                efuseTrips=observed["efuse_trips"],
            )
        )
    checks = dict(
        trialSteps=bool(report)
        and all(
            x["withinFixedOutputBand"]
            and x["noInputUvLO"]
            and x["sourceLimitDuration_us"] < 0.5
            for x in report
        ),
        trialDownshift=bool(timings)
        and all(
            0 < max(x["outageMs"]) <= 45
            and not x["sourceFallback"]
            and not x["efuseTrips"]
            for x in timings
        ),
    )
    return dict(
        checks=checks,
        stepCases=report,
        timingCases=timings,
        bench=profile["bench"],
        benchStatus="pending",
        modelNotes=(
            "Output ESR and per-rail capacitance are input assumptions. "
            "The eFuse inhibit remains a behavioral switch; the MOSFET's analog "
            "gate transient and hot leakage are bench checks."
        ),
    )
