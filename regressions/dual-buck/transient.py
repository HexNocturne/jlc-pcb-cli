"""Fixed-frequency behavioral PWM qualification of the Rev A dual-buck board."""

import argparse
import csv
import hashlib
import json
import math
import re
from dataclasses import dataclass, replace
from pathlib import Path

FREQUENCY = 2.5e6
PERIOD = 1 / FREQUENCY
MIN_ON = 80e-9
LOAD_DELAY = 280e-6
LOAD_EDGE = 5e-6
LOAD_WIDTH = 360e-6
STOP = 920e-6
PROBE_BW = 20e6
LOW_LOAD = 0.5


@dataclass(frozen=True)
class Rail:
    ref: str
    volts: float
    inductance: float
    cin: float
    cout: float
    input_path_mm: float
    switch_path_mm: float
    input_resistance: float
    output_resistance: float
    switch_resistance: float


@dataclass(frozen=True)
class Corner:
    name: str
    cin_fraction: float
    cout_fraction: float
    inductance_fraction: float
    dcr_ohm: float
    high_side_ohm: float
    low_side_ohm: float
    output_esr_ohm: float
    edge_time_s: float
    bus_resistance_ohm: float
    outer_bandwidth_hz: float
    current_limit_a: float
    source_limit_a: float


NOMINAL = Corner(
    "nominal", 0.65, 0.65, 1.0, 0.0132, 0.09, 0.04, 0.006, 8e-9, 0.14, 25000, 4.2, 2.95
)
STRESS = Corner(
    "reduced-capacitance",
    0.45,
    0.42,
    0.80,
    0.018,
    0.13,
    0.06,
    0.012,
    12e-9,
    0.23,
    18000,
    3.6,
    2.95,
)


def hexdigest(raw):
    return hashlib.sha256(raw).hexdigest()


def units(value, symbol):
    if symbol == "F":
        match = re.match(r"^([\d.]+)\s*([unμµm])F?(?:\s|$)", value)
    else:
        match = re.search(
            rf"(?<![a-zA-Z\d])([\d.]+)\s*([kunμµm]?)\s*{symbol}(?![a-zA-Z])", value
        )
    if not match:
        raise ValueError(f"cannot read {symbol} from {value!r}")
    scale = {"": 1, "k": 1e3, "m": 1e-3, "u": 1e-6, "μ": 1e-6, "µ": 1e-6, "n": 1e-9}
    amount = float(match[1]) * scale[match[2]]
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError(f"invalid value {value!r}")
    return amount


def read_inputs(netlist, layout, copper):
    components = {}
    for component in netlist["components"].values():
        ref = component["props"]["Designator"]
        if ref in components:
            raise ValueError(f"duplicate designator {ref}")
        pins = {
            str(pin["number"]): pin["net"] for pin in component["pinInfoMap"].values()
        }
        components[ref] = (component["props"]["Value"], pins)

    def between(ref, a, b):
        if components[ref][1] != {"1": a, "2": b}:
            raise ValueError(f"{ref} expected pins 1/2 on {a}/{b}")
        return components[ref][0]

    def resistance(ref, a, b):
        value = between(ref, a, b)
        result = re.match(r"^([\d.]+)k(?:\s|$)", value)
        if not result:
            raise ValueError(f"{ref} must declare resistance in kΩ")
        return 1000 * float(result[1])

    if layout["status"] != "passed" or layout["camIssueCount"] or layout["findings"]:
        raise ValueError("layout needs a passing native copper/profile audit")
    if {r["regulator"] for r in layout["cells"]} != {"U2", "U3"}:
        raise ValueError("layout missing either buck")
    efuse, efuse_pins = components["U4"]
    if not (
        efuse == "TPS259474ARPWR"
        and efuse_pins["5"] == "VBUS"
        and efuse_pins["6"] == "VPD"
        and efuse_pins["9"] == "ILM"
    ):
        raise ValueError("U4 is not the expected VBUS to VPD eFuse")
    efuse_trip = 3334 / resistance("R36", "ILM", "GND")
    if not 0.5 <= efuse_trip <= 6.0:
        raise ValueError("eFuse ILM outside the qualified range")
    in_r = copper["inputCopper_mOhm"]
    out_r = copper["outputCopper_mOhm"]
    common_r = copper["commonVBUS_mOhm"]
    input_matrix = copper.get("matrix", {}).get("input", {}).get("transferMatrix_mOhm")
    transfer = copper.get(
        "transferCopper_mOhm", input_matrix[0][1] if input_matrix else 0.0
    )
    if len(in_r) != 2 or len(out_r) != 2:
        raise ValueError("copper resistance requires ordered U2/U3 pairs")
    if not all(math.isfinite(x) and 0 < x < 200 for x in [common_r, *in_r, *out_r]):
        raise ValueError("copper resistance entries must be positive and in milliohms")
    if not math.isfinite(transfer) or not 0 <= transfer < min(in_r):
        raise ValueError("unsupported input DC transfer resistance")
    # Recover a passive common-plus-branch model from the two-port transfer
    # matrix. A single loaded buck retains its original self resistance.
    common_r += transfer
    in_r = [value - transfer for value in in_r]

    rail_data = []
    for index, tag in enumerate(("5", "3V3"), 1):
        ref = f"U{index + 1}"
        out, sw, fb = f"VOUT{tag}", f"SW{tag}", f"FB{tag}"
        expected = {
            "1": sw,
            "2": sw,
            "3": sw,
            "4": "EN3V3" if index == 1 else "",
            "5": fb,
            "6": "GND",
            "7": "GND",
            "8": "GND",
            "9": "SS" + tag,
            "10": "VPD",
            "11": "VPD",
            "12": "VPD",
            "13": "EN" + tag,
            "14": out,
            "15": "GND",
            "16": "GND",
            "17": "GND",
        }
        model, native_pins = components[ref]
        if model != "TPS62130ARGTR" or native_pins != expected:
            raise ValueError(
                f"{ref} model or regulator pin wiring differs from fixture"
            )
        if (
            components["J3"][1][str(index + 2)] != out
            or components["J3"][1]["2"] != "GND"
        ):
            raise ValueError("J3 load connection differs from fixture")
        lref = f"L{index}"
        inductance_value = between(lref, sw, out)
        if not inductance_value.startswith("XAL5030-222MEC "):
            raise ValueError(f"{lref} part model differs from fixture")
        inductance = units(inductance_value, "H")
        cap_refs = [f"C{index}{n}" for n in (4, 5)]
        additional = [f"C{index}{n}" for n in (7, 8)]
        if any(ref in components for ref in additional):
            cap_refs += additional
        cout = sum(units(between(ref, out, "GND"), "F") for ref in cap_refs)
        # Cx3 is AVIN bypass and shares this net; ideal lump includes both 100 nF parts.
        cin = sum(units(between(f"C{index}{n}", "VPD", "GND"), "F") for n in (1, 2, 3))
        high = resistance(f"R{index}1", out, fb)
        low = resistance(f"R{index}2", fb, "GND")
        setpoint = 0.8 * (1 + high / low)
        cell = next(cell for cell in layout["cells"] if cell["regulator"] == ref)
        if [cell["inputCap"], cell["bulkCap"], cell["inductor"]] != [
            f"C{index}1",
            f"C{index}2",
            lref,
        ]:
            raise ValueError(
                f"{ref} copper evidence does not identify this rail's parts"
            )
        paths = cell["topCopperPaths"]
        arms = {
            b: max(float(p["lengthMm"]) for p in paths if p["branch"] == b)
            for b in ("PVIN", "PGND", "SW")
        }
        if not all(math.isfinite(x) and x > 0 for x in arms.values()):
            raise ValueError(f"{ref} invalid copper path length")
        # 35 um outer copper; model SW path as a finite trace of 0.60 mm effective width.
        # Native path gives length only; effective width is a stated geometry approximation.
        sw_r = 1.724e-8 * arms["SW"] * 1e-3 / (35e-6 * 0.60e-3)
        rail_data.append(
            Rail(
                ref,
                setpoint,
                inductance,
                cin,
                cout,
                arms["PVIN"] + arms["PGND"],
                arms["SW"],
                1e-3 * in_r[index - 1],
                1e-3 * out_r[index - 1],
                sw_r,
            )
        )
    return rail_data, 1e-3 * common_r, efuse_trip


def load_at(t, target, active):
    if not active or t < LOAD_DELAY:
        return LOW_LOAD
    frac = min(1.0, max(0.0, (t - LOAD_DELAY) / LOAD_EDGE)) - min(
        1.0, max(0.0, (t - LOAD_DELAY - LOAD_WIDTH) / LOAD_EDGE)
    )
    return LOW_LOAD + (target - LOW_LOAD) * frac


def pwm_case(rail, board_r, pd, target, step, phase, c, subdivisions=16, csv_path=None):
    effective_l = [r.inductance * c.inductance_fraction for r in rail]
    effective_cin = [r.cin * c.cin_fraction for r in rail]
    effective_cout = [r.cout * c.cout_fraction for r in rail]
    # 12 mΩ approximates finite input-cap ESR and spreading beyond the DC copper fit.
    input_branch = [max(r.input_resistance + 0.012, 0.015) for r in rail]
    output_branch = [r.output_resistance for r in rail]
    source_r = c.bus_resistance_ohm + board_r + 0.028
    pwm_phase = (0.0, phase)
    tau = 1 / (2 * math.pi * PROBE_BW)
    state = [pd, pd, LOW_LOAD, LOW_LOAD, rail[0].volts, rail[1].volts]
    probe = [rail[0].volts, rail[1].volts]
    command = [LOW_LOAD, LOW_LOAD]
    switch = [False, False]
    enabled = [True, True]
    uvlo_entries = [0, 0]
    loaded_time_s = 0.0
    loaded_source_A_s = 0.0
    tick = [p * PERIOD for p in pwm_phase]
    off = [math.inf, math.inf]
    current_limited_s = 0.0
    peak_inductors = [0.0, 0.0]
    min_on_fraction = [0, 0]
    hot_arms = tuple(r.input_path_mm for r in rail)
    modes = {"both": (True, True), "5V": (True, False), "3V3": (False, True)}[step]

    # All observations are sampled from actual switched states with nodes updated at switch edges.
    station = {"pre": [], "loaded": [], "down": [], "up": []}
    limits = {
        "pre": (LOAD_DELAY - 25 * PERIOD, LOAD_DELAY - 3 * PERIOD),
        "up": (LOAD_DELAY, LOAD_DELAY + 110e-6),
        "down": (LOAD_DELAY + LOAD_WIDTH, LOAD_DELAY + LOAD_WIDTH + 110e-6),
        "loaded": (
            LOAD_DELAY + LOAD_WIDTH - 25 * PERIOD,
            LOAD_DELAY + LOAD_WIDTH - 3 * PERIOD,
        ),
    }
    writer_file = csv_path.open("w", newline="") if csv_path is not None else None
    writer = csv.writer(writer_file) if writer_file is not None else None
    if writer:
        writer.writerow(
            (
                "time_us",
                "vpd_V",
                "pvin5_V",
                "pvin3V3_V",
                "j3_5V_V",
                "j3_3V3_V",
                "raw_5V_V",
                "raw_3V3_V",
                "iL5_A",
                "iL3V3_A",
                "source_A",
                "load5_A",
                "load3V3_A",
            )
        )

    def rhs(t, s):
        vin0, vin1 = s[:2]
        rin0, rin1 = input_branch
        # Solve the common-node KCL through the protected source in closed form.
        # Above the assumed ceiling, the behavioral eFuse/PDO acts as a current clamp.
        a = 1 / rin0 + 1 / rin1
        b = vin0 / rin0 + vin1 / rin1
        current = (a * pd - b) / (1 + a * source_r)
        shared = pd - current * source_r
        limited = current > c.source_limit_a
        if limited or current < 0:
            current = min(max(current, 0.0), c.source_limit_a)
            shared = (current + b) / a
        d = [(shared - vin0) / rin0, (shared - vin1) / rin1, 0.0, 0.0, 0.0, 0.0]
        terminal = []
        loads = []
        for i in range(2):
            reg = rail[i]
            vin, il, vc = s[i], s[2 + i], s[4 + i]
            # A constant-current load folds back below 85% of the nominal rail.
            # This defines the electronics during severe source droop without
            # allowing an ideal current sink to pull a dead rail negative.
            load = load_at(t, target[i], modes[i]) * min(
                1.0, max(0.0, vc / (0.85 * reg.volts))
            )
            vc_sense = vc + c.output_esr_ohm * (il - load)
            rds = c.high_side_ohm if switch[i] else c.low_side_ohm
            rloop = c.dcr_ohm + rds + reg.switch_resistance
            vsw = vin if switch[i] else 0.0
            di = (vsw - vc_sense - il * rloop) / effective_l[i]
            if il <= 0 and di < 0:
                di = 0.0
            # Equivalent VIN sink for time-overlap switching loss plus fixed drive/control.
            extra = (0.07 + 0.5 * vin * max(il, 0) * c.edge_time_s * FREQUENCY) / max(
                vin, 1.0
            )
            d[i] = (d[i] - (il if switch[i] else 0.0) - extra) / effective_cin[i]
            d[i + 2] = di
            d[i + 4] = (il - load) / effective_cout[i]
            terminal.append(vc_sense - load * output_branch[i])
            loads.append(load)
        return d, shared, current, limited, terminal, loads

    try:
        t = 0.0
        next_sample = 0.0
        while t < STOP - 1e-14:
            for i in range(2):
                if t + 1e-14 >= off[i]:
                    switch[i] = False
                    off[i] = math.inf
                if t + 1e-14 >= tick[i]:
                    if enabled[i] and state[i] < 2.7:
                        enabled[i] = False
                        uvlo_entries[i] += 1
                        command[i] = 0.0
                    elif not enabled[i] and state[i] > 2.9:
                        enabled[i] = True
                    if not enabled[i]:
                        switch[i] = False
                        tick[i] += PERIOD
                        continue
                    _, _, _, _, sensed, loads = rhs(t, state)
                    sensed_i = sensed[i] + loads[i] * output_branch[i]
                    error = rail[i].volts - sensed_i
                    omega = 2 * math.pi * c.outer_bandwidth_hz
                    kp = 1.6 * omega * effective_cout[i]
                    ki = omega * omega * effective_cout[i]
                    command[i] = min(
                        max(command[i] + ki * error * PERIOD, 0.0), c.current_limit_a
                    )
                    peak_ceiling = 1.6 if sensed_i < 0.5 else c.current_limit_a
                    ref = min(max(command[i] + kp * error, 0.0), peak_ceiling - 0.06)
                    vin, il = state[i], state[i + 2]
                    dff = (
                        sensed_i
                        + (c.dcr_ohm + c.low_side_ohm + rail[i].switch_resistance) * il
                    ) / max(vin, 1.0)
                    duty = min(
                        0.96,
                        max(
                            0.0,
                            dff
                            + 0.60
                            * effective_l[i]
                            * (ref - il)
                            / (PERIOD * max(vin, 1.0)),
                        ),
                    )
                    # A bounded PWM surrogate, with skip permitted if feedback requests no pulse.
                    if 0 < duty * PERIOD < MIN_ON:
                        min_on_fraction[i] += 1
                    switch[i] = duty > 0.0
                    off[i] = t + max(MIN_ON, duty * PERIOD) if switch[i] else math.inf
                    tick[i] += PERIOD
            dt = min(
                PERIOD / subdivisions,
                *[e - t for e in tick + off if e - t > 1e-14],
                STOP - t,
            )
            rhs0, _, _, _, _, _ = rhs(t, state)
            mid = [v + 0.5 * dt * k for v, k in zip(state, rhs0)]
            derivative, _, cur_mid, _, _, _ = rhs(t + 0.5 * dt, mid)
            state = [v + dt * k for v, k in zip(state, derivative)]
            t += dt
            for i in range(2):
                state[2 + i] = max(0.0, state[2 + i])
                peak_ceiling = 1.6 if state[4 + i] < 0.5 else c.current_limit_a
                if switch[i] and state[2 + i] >= peak_ceiling:
                    switch[i] = False
                    off[i] = math.inf
                peak_inductors[i] = max(peak_inductors[i], state[2 + i])
            _, shared, cur, limited, terminal, loads = rhs(t, state)
            if limited:
                current_limited_s += dt
            alpha = -math.expm1(-dt / tau)
            for i in range(2):
                probe[i] += alpha * (terminal[i] - probe[i])
            row = (t, shared, *state[:2], *probe, *terminal, *state[2:4], cur, *loads)
            loaded_duration = max(
                0.0, min(t, limits["loaded"][1]) - max(t - dt, limits["loaded"][0])
            )
            loaded_time_s += loaded_duration
            loaded_source_A_s += loaded_duration * cur_mid
            for name, (start, end) in limits.items():
                if start <= t <= end:
                    station[name].append(row)
            if writer and t >= next_sample:
                writer.writerow([f"{row[0] * 1e6:.5f}", *(f"{x:.7g}" for x in row[1:])])
                # Entire load step at 0.2 us, all loaded ripple cycles at about 25 ns.
                next_sample = t + (
                    25e-9 if limits["loaded"][0] <= t <= limits["loaded"][1] else 0.2e-6
                )
    finally:
        if writer_file:
            writer_file.close()

    def span(rows, i):
        values = [r[i] for r in rows]
        return min(values), max(values)

    result = {
        "pdo_V": pd,
        "loadStep": step,
        "phaseFraction": phase,
        "corner": c.name,
        "requestedTarget_A": target,
        "lowLoad_A": LOW_LOAD,
        "sourceCeiling_A": c.source_limit_a,
        "sourceLimitDuration_us": current_limited_s * 1e6,
        "meanSourceCurrentDuringLoad_A": loaded_source_A_s / loaded_time_s,
        "lowBusDisableEvents": uvlo_entries,
        "minimumPvinDuringStep_V": [
            min(row[i] for row in station["up"]) for i in (2, 3)
        ],
        "loadedInputRipple_mVpp": [
            1000
            * (
                max(r[i] for r in station["loaded"])
                - min(r[i] for r in station["loaded"])
            )
            for i in (1, 2, 3)
        ],
        "rails": [],
    }
    for i in range(2):
        lo, hi = span(station["loaded"], 4 + i)
        rlo, rhi = span(station["loaded"], 6 + i)
        dlo, dhi = span(station["up"], 4 + i)
        ulo, uhi = span(station["down"], 4 + i)
        prelo, prehi = span(station["pre"], 4 + i)
        il_lo, il_hi = span(station["loaded"], 8 + i)
        v = rail[i].volts
        settled = lo >= 0.90 * v and hi - lo <= 0.015 * v
        result["rails"].append(
            {
                "ref": rail[i].ref,
                "voltage_V": v,
                "loadedLoad_A": target[i] if modes[i] else LOW_LOAD,
                "loadedProbeRange_V": [lo, hi],
                "loadedRippleAt20MHz_mVpp": 1000 * (hi - lo) if settled else None,
                "loadedUnfilteredRipple_mVpp": 1000 * (rhi - rlo) if settled else None,
                "loadedInductorRipple_App": il_hi - il_lo if settled else None,
                "preStepRange_V": [prelo, prehi],
                "loadRiseMin_V": dlo,
                "loadRiseMax_V": dhi,
                "loadReleaseMin_V": ulo,
                "loadReleaseMax_V": uhi,
                "worstTerminalDeviation_mV": 1000
                * max(v - dlo, dhi - v, v - ulo, uhi - v),
                "quietRailStepDisturbance_mV": (
                    1000 * max(prelo - dlo, dhi - prehi, prelo - ulo, uhi - prehi, 0.0)
                    if not modes[i]
                    else None
                ),
                "peakInductor_A": peak_inductors[i],
                "minimumOnTimeRequests": min_on_fraction[i],
                "inputPathLengthMm": hot_arms[i],
            }
        )
    # Current limiting and the 5% band are actual result criteria. Design screenings
    # never treat solver completion as a circuit pass.
    result["belowSourceLimit"] = current_limited_s < 0.5e-6
    result["terminalWithin5Percent"] = all(
        r["worstTerminalDeviation_mV"] <= 0.05 * r["voltage_V"] * 1000
        for r in result["rails"]
    )
    result["noInputUvLO"] = not any(uvlo_entries)
    result["loadedTerminalWithin3Percent"] = all(
        max(abs(x - r["voltage_V"]) for x in r["loadedProbeRange_V"])
        <= 0.03 * r["voltage_V"]
        for r in result["rails"]
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("netlist", "layout", "copper", "out"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument(
        "--limits", type=Path, help="JSON equal-rail Iout map keyed 9, 12, 15"
    )
    args = parser.parse_args()
    raw = {k: getattr(args, k).read_bytes() for k in ("netlist", "layout", "copper")}
    if args.limits:
        raw["limits"] = args.limits.read_bytes()
    rails, board_r, efuse_trip = read_inputs(
        *(json.loads(raw[k]) for k in ("netlist", "layout", "copper"))
    )
    nominal = replace(NOMINAL, source_limit_a=efuse_trip)
    stress = replace(STRESS, source_limit_a=efuse_trip)
    limits = (
        json.loads(raw["limits"]) if args.limits else {"9": 2.6, "12": 3.0, "15": 3.0}
    )
    if set(limits) != {"9", "12", "15"} or not all(
        math.isfinite(v) and LOW_LOAD <= v <= 3 for v in limits.values()
    ):
        parser.error("invalid rail current limits")
    if limits["9"] >= 3:
        parser.error("9 V simultaneous load must be below 3 A/rail")
    args.out.mkdir(parents=True, exist_ok=False)
    results = []
    for pd in (9, 12, 15):
        for step in ("both", "5V", "3V3"):
            for phase in (0.0, 0.5):
                a = limits[str(pd)] if step == "both" else 3.0
                trace = (
                    args.out / f"pd{pd}-both-nominal.csv"
                    if step == "both" and phase == 0.5
                    else None
                )
                results.append(
                    pwm_case(
                        rails, board_r, pd, (a, a), step, phase, nominal, csv_path=trace
                    )
                )
        a = limits[str(pd)]
        results.append(pwm_case(rails, board_r, pd, (a, a), "both", 0.0, stress))
    comparison = []
    stress_comparison = []
    for pd in (9, 12, 15):
        a = limits[str(pd)]
        sampled = next(
            x
            for x in results
            if x["pdo_V"] == pd
            and x["phaseFraction"] == 0.5
            and x["loadStep"] == "both"
        )
        refined = pwm_case(
            rails, board_r, pd, (a, a), "both", 0.5, nominal, subdivisions=32
        )
        deviation = max(
            abs(r["worstTerminalDeviation_mV"] - s["worstTerminalDeviation_mV"])
            for r, s in zip(sampled["rails"], refined["rails"])
        )
        ripples = [
            (r["loadedRippleAt20MHz_mVpp"], s["loadedRippleAt20MHz_mVpp"])
            for r, s in zip(sampled["rails"], refined["rails"])
        ]
        classification = all((a is None) == (b is None) for a, b in ripples)
        ripple = max(
            (abs(a - b) for a, b in ripples if a is not None and b is not None),
            default=None,
        )
        comparison.append(
            {
                "pdo_V": pd,
                "terminalExtremaDelta_mV": deviation,
                "rippleDelta_mV": ripple,
                "passed": classification
                and deviation < 12
                and (ripple is None or ripple < 3),
            }
        )
        coarse_stress = next(
            x for x in results if x["pdo_V"] == pd and x["corner"] == stress.name
        )
        fine_stress = pwm_case(
            rails, board_r, pd, (a, a), "both", 0.0, stress, subdivisions=32
        )
        stress_viable = (
            coarse_stress["loadedTerminalWithin3Percent"]
            and coarse_stress["noInputUvLO"]
        )
        stress_classification = all(
            coarse_stress[key] == fine_stress[key]
            for key in (
                "noInputUvLO",
                "belowSourceLimit",
                "loadedTerminalWithin3Percent",
            )
        )
        stress_delta = (
            max(
                abs(r["worstTerminalDeviation_mV"] - s["worstTerminalDeviation_mV"])
                for r, s in zip(coarse_stress["rails"], fine_stress["rails"])
            )
            if stress_viable
            else None
        )
        stress_comparison.append(
            {
                "pdo_V": pd,
                "classificationAgrees": stress_classification,
                "terminalExtremaDelta_mV": stress_delta,
                "lowBusDisableEventsByResolution": [
                    coarse_stress["lowBusDisableEvents"],
                    fine_stress["lowBusDisableEvents"],
                ],
                "passed": stress_classification
                and (stress_delta is None or stress_delta < 12),
            }
        )
    valid = all(x["passed"] for x in comparison + stress_comparison)
    report = {
        "regressionStatus": "passed" if valid else "failed",
        "issues": [
            {
                "pdo_V": r["pdo_V"],
                "step": r["loadStep"],
                "phase": r["phaseFraction"],
                "corner": r["corner"],
                "flags": [
                    k
                    for k in (
                        "belowSourceLimit",
                        "terminalWithin5Percent",
                        "loadedTerminalWithin3Percent",
                        "noInputUvLO",
                    )
                    if not r[k]
                ],
            }
            for r in results
            if not (
                r["belowSourceLimit"]
                and r["terminalWithin5Percent"]
                and r["loadedTerminalWithin3Percent"]
                and r["noInputUvLO"]
            )
        ],
        "model": "fixed-frequency behavioral sampled-control synchronous buck, RK2 aligned at PWM edges",
        "inputSha256": {k: hexdigest(v) for k, v in raw.items()},
        "sourceVoltages_V": [9, 12, 15],
        "sourcePdoVoltsAssumedAtCableEntry": True,
        "fsw_Hz": FREQUENCY,
        "probeBandwidth_Hz": PROBE_BW,
        "loadEdge_s": LOAD_EDGE,
        "railModels": [r.__dict__ for r in rails],
        "deviceCornerParameters": [c.__dict__ for c in (nominal, stress)],
        "boardCommonInputResistanceOhm": board_r,
        "jointLoadTargets_A": limits,
        "defaultJointLoadTargets": args.limits is None,
        "explicitUnsupported": [
            {
                "pdo_V": 9,
                "requested_A": [3, 3],
                "reason": "power/eFuse current budget; use corresponding budget report",
            }
        ],
        "cases": results,
        "resolutionCheck": comparison,
        "stressResolutionCheck": stress_comparison,
    }
    (args.out / "results.json").write_text(
        json.dumps(report, indent=2, allow_nan=False) + "\n"
    )
    print(
        f"{len(results)} PWM cases; {len(report['issues'])} screening findings; resolution={'passed' if valid else 'failed'}"
    )
    return not valid


if __name__ == "__main__":
    raise SystemExit(main())
