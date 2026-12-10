"""Check charge completion on the Breather board using its EDA netlist and simulated LED current."""

import argparse
import bisect
import copy
import csv
import hashlib
import json
import math
import re
import sys
from pathlib import Path

SOURCE = "https://www.microchip.com/content/dam/mchp/documents/APID/ProductDocuments/DataSheets/MCP73831-Family-Data-Sheet-DS20001984H.pdf"
MODEL = {
    "capacityAh": 0.100,
    "initialSoc": 0.40,
    "ocvAtZeroV": 3.0,
    "ocvAtFullV": 4.20,
    "ohmicOhm": 0.25,
    "polarizationOhm": 2.5,
    "polarizationTauS": 540,
    "initialPolarizationV": 0.0,
    "temperatureC": 25,
    "usbV": 5.0,
    "systemV": 4.7,
    "assumedOtherSystemA": 0.00045,
    "usbGatePulldownOhm": 10000,
    "regulationV": 4.20,
    "terminationRatio": 0.075,
    "rechargeRatio": 0.965,
    "terminationDwellS": 0.0013,
    "rechargeDwellS": 0.0013,
    "dtS": 0.05,
}
PINS = {
    "J1": {
        "A9": "VBUS",
        "B9": "VBUS",
        "A12": "GND",
        "B12": "GND",
        "SH": "GND",
        "A5": "CC1",
        "B5": "CC2",
    },
    "R1": {"1": "CC1", "2": "GND"},
    "R2": {"1": "CC2", "2": "GND"},
    "U1": {"1": "", "2": "GND", "3": "VBAT", "4": "VBUS", "5": "PROG"},
    "R3": {"1": "PROG", "2": "GND"},
    "D1": {"2": "VBUS", "1": "VSYS"},
    "Q1": {"1": "VBUS", "2": "VSYS", "3": "VBAT"},
    "R4": {"1": "VBUS", "2": "GND"},
    "J2": {"1": "VBAT", "2": "GND"},
    "U2": {"4": "VSYS", "8": "VSYS"},
    "U3": {"5": "VSYS"},
    "R10": {"1": "VSYS", "2": "LED_A"},
    "D2": {"1": "LED_K", "2": "LED_A"},
    "Q2": {"3": "LED_K", "2": "SENSE"},
    "R9": {"1": "SENSE", "2": "GND"},
    "C1": {"1": "VBUS", "2": "GND"},
    "C2": {"1": "VBAT", "2": "GND"},
}
PARTS = {
    "U1": "MCP73831T-2ACI/OT",
    "D1": "MBR0530T1G",
    "Q1": "AO3401A",
    "U2": "TLC555CDR",
    "U3": "TLV9001IDBVR",
    "D2": "LTST-C190KRKT",
    "Q2": "MMBT3904LT1G",
    "J1": "USB4125-GF-A",
}


def ohms(value):
    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([kKmMRrΩ]?)", value.strip())
    if not m:
        raise ValueError(f"unrecognized resistor {value!r}")
    return float(m[1]) * {"k": 1000, "K": 1000, "M": 1e6, "m": 0.001}.get(m[2], 1)


def read_board(netlist):
    cs = {}
    for c in netlist["components"].values():
        props = c["props"]
        ref = props["Designator"]
        if ref in cs:
            raise ValueError("duplicate ref " + ref)
        cs[ref] = {
            "value": props["Value"],
            "pins": {k: p["net"] for k, p in c["pinInfoMap"].items()},
        }
    return cs


def topology(cs):
    problems = []
    for r, pins in PINS.items():
        c = cs.get(r, {})
        for pin, wanted in pins.items():
            got = c.get("pins", {}).get(pin)
            if got != wanted:
                problems.append(
                    {"where": f"{r}.{pin}", "expected": wanted, "actual": got}
                )
    for r, wanted in PARTS.items():
        got = cs.get(r, {}).get("value")
        if got != wanted:
            problems.append({"where": r, "expected": wanted, "actual": got})
    for r, wanted in {
        "R1": 5100,
        "R2": 5100,
        "R3": 20000,
        "R4": 10000,
        "R9": 100,
        "R10": 33,
    }.items():
        try:
            got = ohms(cs[r]["value"])
        except (KeyError, ValueError):
            got = None
        if got != wanted:
            problems.append({"where": r, "expectedOhm": wanted, "actualOhm": got})
    for net in ("VBAT", "PROG", "CC1", "CC2"):
        connections = {
            f"{r}.{p}" for r, c in cs.items() for p, n in c["pins"].items() if n == net
        }
        expected = {
            f"{r}.{p}" for r, pins in PINS.items() for p, n in pins.items() if n == net
        }
        if connections != expected:
            problems.append(
                {
                    "where": net,
                    "extra": sorted(connections - expected),
                    "missing": sorted(expected - connections),
                }
            )
    return problems


def negative_topologies(cs):
    tests = {}
    for name, changes in {
        "lamp-on-battery": [("R10", "1", "VBAT")],
        "pmos-reversed": [("Q1", "2", "VBAT"), ("Q1", "3", "VSYS")],
        "charger-sees-system": [("U1", "3", "VSYS")],
        "missing-second-cc": [("R2", "1", "")],
        "open-prog": [("R3", "1", "")],
        "unaccounted-battery-load": [("R7", "1", "VBAT")],
    }.items():
        fault = copy.deepcopy(cs)
        for r, p, n in changes:
            fault[r]["pins"][p] = n
        got = topology(fault)
        tests[name] = {"detected": bool(got), "findings": got}
    return tests


class Wave:
    def __init__(self, path):
        with path.open() as f:
            rows = [
                r
                for r in csv.DictReader(f)
                if math.isclose(float(r["supply_V"]), MODEL["systemV"], abs_tol=0.001)
            ]
        if len(rows) < 8:
            raise ValueError("USB 4.7 V LED cycle required")
        origin = float(rows[0]["time_s"])
        self.t = [float(r["time_s"]) - origin for r in rows]
        self.i = [float(r["LED_A"]) for r in rows]
        self.period = self.t[-1]
        if (
            not all(math.isfinite(v) and v >= 0 for v in self.i + self.t)
            or any(b <= a for a, b in zip(self.t, self.t[1:]))
            or self.period <= 0
            or abs(self.i[-1] - self.i[0]) > 1e-5
            or max(self.i) < 3 * min(self.i)
        ):
            raise ValueError("invalid or incomplete blinking cycle")
        self.mean = (
            sum(
                (b - a) * (u + v) / 2
                for a, b, u, v in zip(self.t, self.t[1:], self.i, self.i[1:])
            )
            / self.period
        )
        self.min_vce = min(float(r["collector_V"]) - float(r["sense_V"]) for r in rows)
        self.samples = len(rows)

    def current(self, t):
        phase = t % self.period
        n = bisect.bisect_right(self.t, phase) - 1
        f = (phase - self.t[n]) / (self.t[n + 1] - self.t[n])
        return self.i[n] + f * (self.i[n + 1] - self.i[n])


def threshold_window(a, b, step, prior, required):
    """Duration accumulated below zero, and first threshold dwell event in the interval."""
    if a < 0 and b < 0:
        return prior + step, max(
            0.0, required - prior
        ) if prior + step >= required else None
    if a >= 0 and b >= 0:
        return 0.0, None
    crossing = step * a / (a - b)
    if a >= 0:
        duration = step - crossing
        return duration, crossing + required if duration >= required else None
    return 0.0, max(0.0, required - prior) if prior + crossing >= required else None


def simulate(w, ireg, scenario, dt=None):
    m = MODEL
    step = dt or m["dtS"]
    term = ireg * m["terminationRatio"]
    vreg = m["regulationV"]
    rth = vreg * m["rechargeRatio"]
    cap = m["capacityAh"] * 3600
    ro = m["ohmicOhm"]
    rp = m["polarizationOhm"]
    tau = m["polarizationTauS"]
    soc = m["initialSoc"]
    pol = m["initialPolarizationV"]
    t = 0
    on = True
    terminal = None
    recharged = None
    cv = None
    dwell = rdwell = 0
    max_kcl = 0
    extrema = {}
    samples = []
    next_log = 0
    last_chg = 0
    last_cell = 0
    last_vbat = 0
    wrong = scenario in ("lamp-on-battery", "sustained-battery-load")
    floor = (term + 0.002) if scenario == "sustained-battery-load" else 0

    def currents(tm, z, vp):
        led = w.current(tm) if scenario != "lamp-off" else 0.0
        test_load = (
            0.010
            if scenario == "controlled-recharge"
            and terminal is not None
            and tm >= terminal["tS"] + 3600
            and recharged is None
            else 0
        )
        batload = (led if wrong else 0.0) + floor + test_load
        ocv = m["ocvAtZeroV"] + z * (m["ocvAtFullV"] - m["ocvAtZeroV"])
        accept = (vreg - ocv - vp) / ro
        chg = min(ireg, max(0.0, accept + batload)) if on else 0.0
        cell = chg - batload
        vb = ocv + vp + ro * cell
        sysa = (0 if wrong else led) + m["assumedOtherSystemA"]
        return chg, cell, vb, led, batload, sysa, ocv

    def point(tm, v):
        ch, ce, vb, led, bl, sy, ocv = v
        return {
            "tS": tm,
            "vbatV": vb,
            "ocvV": ocv,
            "ichargerMa": 1e3 * ch,
            "icellMa": 1e3 * ce,
            "ibatLoadMa": 1e3 * bl,
            "iledMa": 1e3 * led,
            "isystemFromUsbMa": 1e3 * sy,
            "iusbModeledMa": 1e3 * (ch + sy + m["usbV"] / m["usbGatePulldownOhm"]),
        }

    while t < 6 * 3600:
        a = currents(t, soc, pol)
        ch, ce, vb, led, bl, _, _ = a
        max_kcl = max(max_kcl, abs(ch - ce - bl))
        if t >= next_log:
            samples.append(
                {
                    "state": "DONE" if not on else "CC" if ch >= ireg - 1e-9 else "CV",
                    **point(t, a),
                }
            )
            next_log += 60
        if cv is None and on and ch < ireg - 1e-9:
            cv = point(t, a)
        if recharged is not None and t >= recharged["tS"] + 60:
            break
        if (
            terminal is not None
            and scenario != "controlled-recharge"
            and t >= terminal["tS"] + 3600
        ):
            break
        if (
            scenario == "controlled-recharge"
            and terminal
            and not on
            and t < terminal["tS"] + 3600
            and vb < rth
        ):
            raise ValueError(
                "unexpected recharge threshold crossing during isolated hold"
            )

        # Predict voltage/current at the end of this integration interval.
        def evolve(h, z=soc, current=ce, vp=pol):
            return z + h * current / cap, vp + (rp * current - vp) * (-math.expm1(-h / tau))

        ns, np = evolve(step)
        b = currents(t + step, ns, np)
        h = step
        event = None
        if on and terminal is None:
            dwell, at = threshold_window(
                ch - term, b[0] - term, step, dwell, m["terminationDwellS"]
            )
            if at is not None:
                h = at
                event = "terminate"
        elif not on and recharged is None:
            rdwell, at = threshold_window(
                vb - rth, b[2] - rth, step, rdwell, m["rechargeDwellS"]
            )
            if at is not None:
                h = at
                event = "recharge"
        ns, np = evolve(h)
        end = currents(t + h, ns, np)
        if event == "terminate":
            terminal = point(t + h, end)
            terminal["soc"] = ns
            on = False
        elif event == "recharge":
            recharged = point(t + h, end)
            recharged["soc"] = ns
            on = True
        if (
            terminal
            and t > terminal["tS"] + 60
            and t < terminal["tS"] + 60 + 2 * w.period
        ):
            for name, sign in (("dark", -1), ("bright", 1)):
                if (
                    name not in extrema
                    or sign * led > sign * extrema[name]["iledMa"] / 1000
                ):
                    extrema[name] = point(t, a)
        soc, pol, t = ns, np, t + h
        last_chg, last_cell, last_vbat = end[:3]
    result = {
        "name": scenario,
        "start": samples[0],
        "firstCv": cv,
        "termination": terminal,
        "firstRecharge": recharged,
        "holdLampEndpoints": extrema,
        "durationS": t,
        "maxKclErrorA": max_kcl,
        "last": {
            "vbatV": last_vbat,
            "ichargerMa": last_chg * 1000,
            "icellMa": last_cell * 1000,
        },
        "faultDcFloorMa": floor * 1000,
    }
    if terminal:
        # Evaluate exact recorded waveform peak and valley at the isolated terminal state.
        ce = terminal["icellMa"] / 1000
        result["cvWithSameCellAcceptance"] = [
            {
                "ledState": lab,
                "icellMa": ce * 1000,
                "iledMa": i * 1000,
                "ichargerMa": 1000 * (ce + floor + (i if wrong else 0)),
            }
            for lab, i in (("dark", min(w.i)), ("bright", max(w.i)))
        ]
    return result, samples


def write_json(p, obj):
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def run(args):
    d = args.out
    d.mkdir(parents=True, exist_ok=True)
    board = read_board(json.loads(args.netlist.read_text()))
    issues = topology(board)
    output = {
        "schemaVersion": 1,
        "inputSha256": {
            k: hashlib.sha256(p.read_bytes()).hexdigest()
            for k, p in (("netlist", args.netlist), ("waveform", args.waveform))
        },
        "source": SOURCE,
        "netlistFindings": issues,
        "model": MODEL,
    }
    if issues:
        output["status"] = "topology-failed"
        write_json(d / "results.json", output)
        return 1
    w = Wave(args.waveform)
    rprog = ohms(board["R3"]["value"])
    ireg = 1000 / rprog
    term = ireg * MODEL["terminationRatio"]
    rth = MODEL["regulationV"] * MODEL["rechargeRatio"]
    output.update(
        {
            "part": "MCP73831T-2ACI/OT",
            "nativeComponents": len(board),
            "checkedPinNets": {r: board[r]["pins"] for r in PINS},
            "parameters": {
                "rprogOhm": rprog,
                "iregMa": 1000 * ireg,
                "itermTypicalMa": 1000 * term,
                "vregV": 4.2,
                "rechargeThresholdV": rth,
                "preconditionThresholdV": 4.2 * 0.665,
                "preconditionTypicalMa": ireg * 0.10 * 1000,
                "terminationFilterTypicalMs": 1.3,
                "terminationFilterMinMaxMs": [0.4, 3.2],
                "rechargeFilterTypicalMs": 1.3,
                "terminationRatioTestConditionRprogKohm": [2, 10],
                "ratioTypicalOnlyAtInstalledRprog": True,
                "usbCcRdOhm": {
                    "CC1": ohms(board["R1"]["value"]),
                    "CC2": ohms(board["R2"]["value"]),
                },
            },
            "waveform": {
                "periodS": w.period,
                "samples": w.samples,
                "railV": MODEL["systemV"],
                "ledMinMa": min(w.i) * 1000,
                "ledMeanMa": w.mean * 1000,
                "ledMaxMa": max(w.i) * 1000,
                "minimumOriginalCollectorEmitterHeadroomV": w.min_vce,
            },
            "faultInjections": negative_topologies(board),
            "scope": [
                "Typical behavioral model at 25 C and solid 5 V USB. 100 mAh illustrative single cell; no fitted pack or measured results.",
                "OCV=3.0+1.2*SOC; dSOC/dt=Icell/(0.1*3600); Vbat=OCV+Vpol+0.25*Icell; dVpol/dt=(2.5*Icell-Vpol)/540, I in A.",
                "CC limited to 1000/Rprog A. CV regulates VBAT=4.2 V. Continuous below-threshold dwell approximates the specified average-current comparator filter.",
                "When USB is present Q1 is off and D1 supplies the system. Off-state leakage, charger self-consumption, cable loss, hot-plug, thermal regulation and cell protection are omitted.",
                "USB current includes modeled system and charger currents and VBUS/R4, excluding CC current and regulator quiescent current. The auxiliary 0.45 mA covers assumed board electronics; LED current comes directly from the periodic 4.7 V CSV.",
                "Lamp-on-battery moves R10.1 alone to VBAT with control electronics remaining on 4.7 V. Replaying the regulated LED waveform presumes adequate transistor headroom; check near end-of-charge and at the modeled initial voltage.",
                "Controlled recharge adds a 10 mA test sink at the battery after one hour of charge complete with USB still on; it is removed at automatic recharge. The positive circuit has no such sink.",
                "Initial SOC excludes preconditioning. Datasheet DS20001984H pp. 3–5, 14–15, 26; termination ratio limits are characterized only with 2–10 kOhm RPROG. No claim of a guaranteed 20 kOhm production threshold.",
            ],
        }
    )
    all_rows = []
    cases = {}
    for name in (
        "usb-separated",
        "lamp-off",
        "lamp-on-battery",
        "sustained-battery-load",
        "controlled-recharge",
    ):
        case, samples = simulate(w, ireg, name)
        cases[name] = case
        for row in samples:
            all_rows.append({"case": name, **row})
    good = cases["usb-separated"]
    off = cases["lamp-off"]
    wrong = cases["lamp-on-battery"]
    steady = cases["sustained-battery-load"]
    rechg = cases["controlled-recharge"]
    fine = {}
    for name in ("usb-separated", "lamp-on-battery"):
        refined, _ = simulate(w, ireg, name, MODEL["dtS"] / 2)
        a, b = cases[name]["termination"], refined["termination"]
        fine[name] = {
            "fineDtS": MODEL["dtS"] / 2,
            "fineTerminationS": b["tS"] if b else None,
            "absoluteDifferenceS": abs(a["tS"] - b["tS"]) if a and b else None,
        }
    output["stepRefinement"] = fine

    def charge_pass(c):
        if not (c["firstCv"] and c["termination"]):
            return False
        a, b = c["firstCv"], c["termination"]
        return (
            abs(c["start"]["ichargerMa"] - ireg * 1000) < 1e-7
            and a["tS"] < b["tS"]
            and abs(b["vbatV"] - 4.2) < 1e-5
            and abs(b["ichargerMa"] - term * 1000) < 0.02
            and c["maxKclErrorA"] < 1e-10
        )

    checks = {
        "realNetlistMatches": not issues,
        "allNegativeTopologyInputsRejected": all(
            r["detected"] for r in output["faultInjections"].values()
        ),
        "usbCcCvAndTermination": charge_pass(good),
        "lampOffTerminates": charge_pass(off),
        "separatedTimeAgreesWithLampOff": bool(
            good["termination"]
            and off["termination"]
            and abs(good["termination"]["tS"] - off["termination"]["tS"]) < 0.01
        ),
        "brightAndDarkWithChargerOff": set(good["holdLampEndpoints"])
        == {"bright", "dark"}
        and all(
            abs(v["ichargerMa"]) + abs(v["icellMa"]) < 1e-8
            for v in good["holdLampEndpoints"].values()
        )
        and good["holdLampEndpoints"]["bright"]["iledMa"]
        > 3 * good["holdLampEndpoints"]["dark"]["iledMa"],
        "isolatedNoSpuriousRechargeDuringHour": good["firstRecharge"] is None
        and good["termination"] is not None
        and good["durationS"] - good["termination"]["tS"] >= 3599.9,
        "wrongBranchTerminatesInDimPhase": bool(
            wrong["termination"]
            and wrong["termination"]["iledMa"] < term * 1000
            and wrong["termination"]["icellMa"] < wrong["termination"]["ichargerMa"]
            and wrong["termination"]["tS"] > good["termination"]["tS"]
        ),
        "wrongBranchDarkAndBrightStraddleTypicalThreshold": bool(
            wrong.get("cvWithSameCellAcceptance")
        )
        and wrong["cvWithSameCellAcceptance"][0]["ichargerMa"]
        < term * 1000
        < wrong["cvWithSameCellAcceptance"][1]["ichargerMa"],
        "sustainedLoadPreventsTerminationThroughSixHours": steady["firstCv"] is not None
        and steady["termination"] is None
        and steady["durationS"] >= 21600
        and steady["faultDcFloorMa"] > term * 1000,
        "controlledRechargeThresholdAndPolarity": bool(
            rechg["firstRecharge"]
            and abs(rechg["firstRecharge"]["vbatV"] - rth) < 0.001
            and rechg["firstRecharge"]["tS"] > rechg["termination"]["tS"] + 3600
            and rechg["firstRecharge"]["icellMa"] < 0
            and rechg["last"]["ichargerMa"] > 0
        ),
        "regulatorHeadroomForBranchFault": w.min_vce
        - (MODEL["systemV"] - (3 + 1.2 * MODEL["initialSoc"]))
        > 0.2,
        "rejectShortCurrentDip": threshold_window(-1, -1, 0.0005, 0, 0.0013)[1] is None,
        "acceptSustainedCurrentDip": threshold_window(-1, -1, 0.004, 0, 0.0032)[1]
        is not None,
    }
    checks["refinementWithinOneBreathingCycle"] = all(
        v["absoluteDifferenceS"] is not None and v["absoluteDifferenceS"] <= w.period
        for v in fine.values()
    )
    output.update(
        {
            "cases": cases,
            "checks": checks,
            "status": "passed" if all(checks.values()) else "failed",
        }
    )
    write_json(d / "results.json", output)
    with (d / "charge-traces.csv").open("w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=list(all_rows[0]))
        wr.writeheader()
        wr.writerows(all_rows)
    with (d / "lamp-cycle.csv").open("w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(
            [
                "time_s",
                "led_mA",
                "isolated_cell_mA",
                "isolated_charger_mA",
                "wrong_cell_mA",
                "wrong_charger_mA",
                "typical_iterm_mA",
            ]
        )
        # The cell state is held at the instant of the respective termination to show phase dependence.
        if not (good["termination"] and wrong["termination"]):
            return 1
        for t, i in zip(w.t, w.i):
            a = good["termination"]["icellMa"]
            b = wrong["termination"]["icellMa"]
            wr.writerow([t, i * 1000, a, a, b, b + i * 1000, term * 1000])
    print(
        output["status"],
        [key for key, value in checks.items() if not value],
        flush=True,
    )
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--netlist", type=Path, required=True)
    p.add_argument("--waveform", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    try:
        sys.exit(run(args))
    except (KeyError, ValueError, OSError, TypeError) as exc:
        args.out.mkdir(parents=True, exist_ok=True)
        write_json(
            args.out / "results.json", {"status": "incomplete", "error": str(exc)}
        )
        sys.exit(2)
