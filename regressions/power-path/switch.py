"""Verify a breather power path from its JLCEDA netlist and simulated LED-current waveform."""

import argparse
import csv
import ctypes
import ctypes.util
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from bisect import bisect_right
from pathlib import Path

from fixture_identity import circuit_signature

KICAD = "/Applications/KiCad/KiCad.app/Contents/Frameworks/libngspice.0.dylib"
T0 = 0.002
LEV = {
    "sysMin_V": 2.0,
    "boardLightRangeMin_V": 3.0,
    "maxCellRelativeDrop_V": 0.65,
    "tightDropDiagnostic_V": 0.30,
    "peakUnregulatedIntoBattery_mA": 1.0,
    "positiveUnregulatedCharge_uC": 0.10,
    "highZResidualAt250ms_V": 0.8,
    "offPortSteadyReverse_uA": 20.0,
    "maxKclResidual_uA": 2.0,
}
FIXTURE = {
    "J1": (
        "USB4125-GF-A",
        {
            "A5": "CC1",
            "B5": "CC2",
            "A9": "VBUS",
            "B9": "VBUS",
            "A12": "GND",
            "B12": "GND",
            "SH": "GND",
        },
    ),
    "J2": ("B2B-PH-K-S(LF)(SN)", {"1": "VBAT", "2": "GND"}),
    "Q1": ("AO3401A", {"1": "VBUS", "2": "VSYS", "3": "VBAT"}),
    "D1": ("MBR0530T1G", {"1": "VSYS", "2": "VBUS"}),
    "U1": (
        "MCP73831T-2ACI/OT",
        {"1": "", "2": "GND", "3": "VBAT", "4": "VBUS", "5": "PROG"},
    ),
}
PASSIVES = {
    "R1": ("5.1k", "CC1", "GND"),
    "R2": ("5.1k", "CC2", "GND"),
    "R3": ("20k", "PROG", "GND"),
    "R4": ("10k", "VBUS", "GND"),
    "C1": ("4.7u", "VBUS", "GND"),
    "C2": ("4.7u", "VBAT", "GND"),
    "C3": ("100n", "VSYS", "GND"),
    "C7": ("100n", "VSYS", "GND"),
}
# Reserve these supply contacts for the replayed circuit. An extra supply contact
# would create a possible unmodeled load; require review rather than discarding it.
REPLAY = {
    "U2": ("TLC555CDR", {"4": "VSYS", "8": "VSYS"}),
    "U3": ("TLV9001IDBVR", {"5": "VSYS"}),
    "R10": ("33R", {"1": "VSYS"}),
    "Q2": ("MMBT3904LT1G", {}),
    "D2": ("LTST-C190KRKT", {}),
}
COLUMNS = [
    "t",
    "sys",
    "bat",
    "bus",
    "port",
    "cin",
    "q",
    "reg",
    "leak",
    "diode",
    "cj",
    "gs",
    "gd",
    "ds",
    "pull",
    "pack",
    "cbat",
    "load",
    "host",
    "enable",
]
VECTORS = [
    "v(vsys)",
    "v(vbat)",
    "v(vbus)",
    "i(vport)",
    "i(vcin)",
    "i(vq)",
    "i(vreg)",
    "i(vleak)",
    "i(vd)",
    "i(vj)",
    "i(vgs)",
    "i(vgd)",
    "i(vds)",
    "i(vr4)",
    "i(vpack)",
    "i(vc2)",
    "i(vload)",
    "v(target)",
    "v(enable)",
]

NOMINAL = dict(
    sourceOhm=0.50,
    hostOffOhm=20.0,
    sourceLimitA=0.5,
    packOhm=0.15,
    capFactor=1.0,
    gateCapFactor=1.0,
    vth=-0.9,
    extraReverseA=0.0,
    precharged=False,
)
VARIANTS = {
    "hot-leakage-stress": {"extraReverseA": 20e-6},
    "low-threshold": {"vth": -0.5},
    "high-threshold": {"vth": -1.3},
    "half-effective-ceramics": {"capFactor": 0.5},
    "high-effective-ceramics": {"capFactor": 1.2},
    "weak-source": {"sourceOhm": 1.5},
    "stiff-source": {"sourceOhm": 0.15},
    "5-ohm-host-off": {"hostOffOhm": 5.0},
    "100-ohm-host-off": {"hostOffOhm": 100.0},
    "higher-pack-resistance": {"packOhm": 0.5},
    "lower-pack-resistance": {"packOhm": 0.05},
    "higher-low-bias-mos-capacitance": {"gateCapFactor": 3.0},
    "precharged-fast-source": {
        "sourceOhm": 0.15,
        "sourceLimitA": 2.0,
        "capFactor": 0.5,
        "gateCapFactor": 3.0,
        "precharged": True,
    },
}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def number(value, kind):
    text = str(value).strip().replace("µ", "u").replace("μ", "u").replace(" ", "")
    text = (
        re.sub(r"(?:ohms?|Ω)$", "", text, flags=re.I)
        if kind == "R"
        else re.sub("F$", "", text, flags=re.I)
    )
    match = re.fullmatch(r"(\d+(?:\.\d*)?|\.\d+)(meg|[pnumkKMR]?)", text)
    scales = {
        "": 1,
        "R": 1,
        "k": 1e3,
        "K": 1e3,
        "M": 1e6,
        "meg": 1e6,
        "m": 1e-3,
        "u": 1e-6,
        "n": 1e-9,
        "p": 1e-12,
    }
    if not match:
        raise ValueError(f"Invalid native passive value {value!r}")
    return float(match[1]) * scales[match[2]]


def read_netlist(path):
    raw = path.read_bytes()
    data = json.loads(raw)
    if not isinstance(data.get("components"), dict) or "version" not in data:
        raise ValueError("Expected a native JLCEDA schematic netlist")
    parts = {}
    expected = {}
    actual = set()
    values = {}
    for c in data["components"].values():
        p = c["props"]
        ref = p["Designator"]
        if not ref or ref in parts:
            raise ValueError(f"Duplicate or blank designator {ref!r}")
        pins = {}
        for k, entry in c["pinInfoMap"].items():
            if str(entry.get("number", k)) != k:
                raise ValueError(f"Ambiguous pin {ref}.{k}")
            pins[k] = entry["net"] or ""
            if pins[k] in ("VBUS", "VBAT", "VSYS"):
                actual.add((ref, k, pins[k]))
        parts[ref] = (p.get("Value") or p.get("Manufacturer Part"), pins)
    for ref, (part, pins) in FIXTURE.items():
        if parts.get(ref) != (part, pins):
            raise ValueError(f"{ref}: expected {part} and {pins}, got {parts.get(ref)}")
        expected[ref] = pins
    for ref, (value, a, b) in PASSIVES.items():
        native, nets = parts[ref]
        if set(nets) != {"1", "2"} or sorted(nets.values()) != sorted((a, b)):
            raise ValueError(f"{ref}: expected {a} to {b}, got {nets}")
        values[ref] = number(native, ref[0])
        if not math.isclose(values[ref], number(value, ref[0]), rel_tol=1e-9):
            raise ValueError(f"{ref}: Rev A expects {value}, got {native}")
        expected[ref] = nets
    for ref, (value, pins) in REPLAY.items():
        actual_value, nets = parts[ref]
        if (
            number(actual_value, "R") != 33 if ref == "R10" else value != actual_value
        ) or any(nets.get(k) != v for k, v in pins.items()):
            raise ValueError(
                f"{ref}: waveform-load identification or rail connections differ"
            )
        expected[ref] = pins
    wanted = {
        (r, k, v)
        for r, nets in expected.items()
        for k, v in nets.items()
        if v in ("VBUS", "VBAT", "VSYS")
    }
    if actual != wanted:
        raise ValueError(f"Unexpected power contact changes {sorted(actual ^ wanted)}")
    return values, sha(raw)


def read_wave(path, net_hash, netlist, report_path):
    raw = path.read_bytes()
    groups = {}
    for row in csv.DictReader(raw.decode("utf-8-sig").splitlines()):
        supply, t, i = map(float, (row["supply_V"], row["time_s"], row["LED_A"]))
        if not all(map(math.isfinite, (supply, t, i))) or not 0 <= i <= 0.03:
            raise ValueError("Invalid LED waveform sample")
        groups.setdefault(supply, []).append((t, i))
    for supply in (3.0, 3.7, 4.2, 4.7):
        g = groups.get(supply, [])
        if (
            len(g) < 40
            or any(t >= u for (t, _), (u, _) in zip(g, g[1:]))
            or not 2.5 < g[-1][0] - g[0][0] < 3.6
        ):
            raise ValueError(f"Incomplete or unordered breathing cycle at {supply} V")
        if max(i for _, i in g) < 20 * min(i for _, i in g):
            raise ValueError("Waveform lacks expected modulation")
    linked = False
    provenance = report_path or path.with_name("results.json")
    if provenance.is_file():
        saved = json.loads(provenance.read_text())
        if saved.get("sourceNetlistSha256"):
            fixture_report = Path(__file__).resolve().parent / "fixture/baseline.json"
            is_fixture = provenance.resolve() == fixture_report
            if saved.get("status") != "passed" or saved.get("waveformSha256LF") != sha(
                raw.replace(b"\r\n", b"\n")
            ):
                raise ValueError("Waveform differs from the verified LED regression")
            if is_fixture:
                if (
                    circuit_signature(json.loads(netlist.read_bytes()))
                    != saved["circuitSignature"]
                ):
                    raise ValueError(
                        "Fixture circuit differs from the recorded waveform"
                    )
            elif saved["sourceNetlistSha256"] != net_hash:
                raise ValueError(
                    "Waveform sibling results.json identifies a different netlist"
                )
            if sorted(row["supply_V"] for row in saved["results"]) != [
                3.0,
                3.7,
                4.2,
                4.7,
            ]:
                raise ValueError("Waveform provenance does not cover all four supplies")
            for row in saved["results"]:
                currents = [i * 1000 for _, i in groups[row["supply_V"]]]
                if not all(
                    math.isclose(m, r, rel_tol=0.015, abs_tol=0.001)
                    for m, r in (
                        (min(currents), row["led_min_mA"]),
                        (max(currents), row["led_max_mA"]),
                    )
                ):
                    raise ValueError(
                        "Waveform extrema disagree with associated LED regression"
                    )
            linked = "fixture-circuit-signature" if is_fixture else "same-export-sha256"
    if not linked:
        raise ValueError(
            "Waveform requires adjacent LED results.json with sourceNetlistSha256"
        )
    return groups, sha(raw), linked


def load_points(wave, phase, duration):
    times = [x - wave[0][0] for x, _ in wave]
    amps = [i for _, i in wave]
    peak = max(amps) if phase == "bright" else min(amps)
    start = times[amps.index(peak)]
    period = times[-1]

    def at(t):
        pos = (start + t) % period
        k = max(0, min(len(times) - 2, bisect_right(times, pos) - 1))
        led = amps[k] + (amps[k + 1] - amps[k]) * (pos - times[k]) / (
            times[k + 1] - times[k]
        )
        return 0.00045 + 1.008 * led

    return [(duration * k / 64, at(duration * k / 64)) for k in range(65)]


def pwl(pairs):
    return "PWL(" + " ".join(f"{t:.11g} {v:.11g}" for t, v in pairs) + ")"


def make_deck(params, waves, cell, event, edge, phase, fault=None, refine=1):
    t1 = T0 + edge
    stop = t1 + 0.251
    cfg = {**NOMINAL, **VARIANTS.get(fault, {})}
    rs = cfg["sourceOhm"]
    # Source curves describe imposed upstream voltage, connection admittance and source impedance.
    if event == "attach":
        start, end = (5.0 if cfg["precharged"] else 0.0, 0.0, rs), (5.0, 1.0, rs)
    elif event == "open":
        start, end = (5.0, 1.0, rs), (5.0, 0.0, rs)
    else:
        start, end = (5.0, 1.0, rs), (0.0, 1.0, cfg["hostOffOhm"])

    def drive(k):
        n = 32 * refine
        steps = [
            (T0 + edge * i / n, start[k] + (end[k] - start[k]) * i / n)
            for i in range(n + 1)
        ]
        return pwl([(0, start[k]), *steps, (stop, end[k])])

    def R(name):
        return (
            f"{params[name] * (cfg['capFactor'] if name.startswith('C') else 1):.12g}"
        )

    load = load_points(waves[cell if event == "attach" else 4.7], phase, stop)
    gate = "0" if fault == "gate-stuck-low" else "VBUS"
    diode = "VSYS D_AN" if fault == "D1-reversed" else "D_AN VSYS"
    leakage = cfg["extraReverseA"]
    return f"""Breather Type-C path / {cell} V / {event} / {edge:.6g} s / {phase} / {fault or "nominal"}
.temp 25
.options method=gear reltol=3e-5 abstol=2e-12 vntol=1e-7
Vtarget TARGET 0 {drive(0)}
Venable ENABLE 0 {drive(1)}
Vimp RHOST 0 {drive(2)}
Vport VBUS USBMON 0
Bhost USBMON 0 I=V(ENABLE)*min(max((V(USBMON)-V(TARGET))/V(RHOST),-{cfg["sourceLimitA"]}),{cfg["sourceLimitA"]})
Vcin VBUS CIN_ESR 0
Resr1 CIN_ESR CIN .04
C1 CIN 0 {R("C1")}
Vr4 VBUS R4IN 0
R4 R4IN 0 {R("R4")}
Vpack VBAT PACKNODE 0
Rpack PACKNODE OCV {cfg["packOhm"]}
Vcell OCV 0 {cell}
Vc2 VBAT C2_ESR 0
Resr2 C2_ESR C2IN .04
C2 C2IN 0 {R("C2")}
Vd VBUS D_AN 0
D1 {diode} SCHOTTKY
.model SCHOTTKY D(IS=1u N=1.12 RS=.08)
BextraLea VSYS D_AN I={leakage}*tanh(max(V(VSYS,D_AN),0)/.1)
Vj VBUS CJAN 0
Cjunction CJAN VSYS 100p
* PMOS D,G,S,bulk. Built-in body diode points from the cell to VSYS.
Vq QD VBAT 0
M1 QD {gate} VSYS VSYS PCHAN W=1u L=1u
.model PCHAN PMOS(LEVEL=1 VTO={cfg["vth"]} KP=19 RD=.015 RS=.015 IS=2e-11)
Vgs {gate} GS_CAP 0
Cgs GS_CAP VSYS {540 * cfg["gateCapFactor"]}p
Vgd {gate} GD_CAP 0
Cgd GD_CAP VBAT {85 * cfg["gateCapFactor"]}p
Vds VSYS DS_CAP 0
Cds DS_CAP VBAT {80 * cfg["gateCapFactor"]}p
* Distinct charger-controlled forward branch and pessimistic reverse path to input.
Vreg VBUS CCIN 0
Breg CCIN VBAT I={1000 / params["R3"]:.12g}*min(max((V(VBUS)-3.60)/.15,0),1)*min(max((V(VBUS,VBAT)-.05)/.25,0),1)*min(max((4.2-V(VBAT))/.12,0),1)
Vleak VBAT LEAKBAT 0
Bleak LEAKBAT VBUS I=0.25u*tanh(max(V(LEAKBAT,VBUS),0)/.05)
RsysESR VSYS SYSC .03
C3 SYSC 0 {R("C3")}
C7 SYSC 0 {R("C7")}
Vload VSYS LOAD 0
Iload LOAD 0 {pwl(load)}
.tran 10u {stop:.10g} 0 {25e-6 / refine:.10g}
.end
"""


class Engine:
    def __init__(self, binary, library):
        self.binary = binary
        if binary:
            version = subprocess.check_output([binary, "--version"], text=True)
            self.name = next(
                (x.strip(" *") for x in version.splitlines() if "ngspice-" in x),
                "ngspice",
            )
            return
        if not library:
            raise RuntimeError("Install ngspice or pass --libngspice PATH")
        self.lib = ctypes.CDLL(library)
        self.log = []
        factory = ctypes.CFUNCTYPE(
            ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p
        )

        @factory
        def capture(msg, _id, _user):
            self.log.append(msg.decode(errors="replace"))
            return 0

        self.capture = capture
        if self.lib.ngSpice_Init(capture, None, None, None, None, None, None):
            raise RuntimeError("ngspice init failed")
        self.name = next(
            (x.replace("stdout ** ", "") for x in self.log if "shared library" in x),
            str(library),
        )

    def run(self, deck):
        commands = [
            "set wr_singlescale",
            "set numdgt=12",
            "run",
            "wrdata measurements.dat " + " ".join(VECTORS),
        ]
        output = Path("measurements.dat")
        output.unlink(missing_ok=True)
        if self.binary:
            text = deck.splitlines()[:-1] + [
                ".control",
                *commands,
                "quit",
                ".endc",
                ".end",
            ]
            Path("case.cir").write_text("\n".join(text) + "\n")
            p = subprocess.run(
                [self.binary, "-b", "case.cir"], capture_output=True, text=True
            )
            log = p.stdout + p.stderr
            if p.returncode:
                raise RuntimeError(log[-2500:])
        else:
            self.log.clear()
            lines = deck.splitlines()
            cards = (ctypes.c_char_p * (len(lines) + 1))(
                *[s.encode() for s in lines], None
            )
            if self.lib.ngSpice_Circ(cards):
                raise RuntimeError("Deck rejected")
            try:
                for c in commands:
                    if self.lib.ngSpice_Command(c.encode()):
                        raise RuntimeError(c)
                log = "\n".join(self.log)
            finally:
                self.lib.ngSpice_Command(b"destroy all")
                self.lib.ngSpice_Command(b"remcirc")
        if not output.exists() or any(
            s in log.lower()
            for s in ("error:", "timestep too small", "simulation(s) aborted")
        ):
            raise RuntimeError(log[-2500:])
        rows = [
            [float(v) for v in s.split()] for s in output.read_text().splitlines() if s
        ]
        if not rows or any(
            len(r) != len(COLUMNS) or not all(map(math.isfinite, r)) for r in rows
        ):
            raise RuntimeError("Invalid or incomplete ngspice vector set")
        return rows


def positive_charge(t, amps):
    total = 0.0
    for a, b, x, y in zip(t, t[1:], amps, amps[1:]):
        dt = b - a
        if x >= 0 and y >= 0:
            total += dt * (x + y) / 2
        elif x * y < 0:
            total += dt * max(x, y) ** 2 / (2 * abs(y - x))
    return total * 1e6


def below_threshold(t, volts, threshold):
    spans = []
    for a, b, x, y in zip(t, t[1:], volts, volts[1:]):
        if x >= threshold and y >= threshold:
            continue
        start, stop = a, b
        if (x < threshold) != (y < threshold):
            cross = a + (b - a) * (threshold - x) / (y - x)
            if x < threshold:
                stop = cross
            else:
                start = cross
        if spans and abs(spans[-1][1] - start) < 1e-12:
            spans[-1][1] = stop
        else:
            spans.append([start, stop])
    return {
        "threshold_V": threshold,
        "total_ms": sum(b - a for a, b in spans) * 1e3,
        "belowAtWindowStart": volts[0] < threshold,
        "belowAtWindowEnd": volts[-1] < threshold,
        "intervalsAfterEdgeStart_ms": [
            [(a - T0) * 1e3, (b - T0) * 1e3] for a, b in spans
        ],
    }


def analyze(rows, event, edge, fault):
    rows = [r for r in rows if r[0] >= T0 - 1e-12]
    c = {name: values for name, values in zip(COLUMNS, zip(*rows))}
    t = c["t"]
    end = T0 + edge
    if t[-1] < end + 0.250 or t[0] > T0 + edge / 20:
        raise ValueError("Unresolved event or incomplete 250 ms settling window")

    def when(v, q):
        k = bisect_right(t, q) - 1
        if k < 0 or k + 1 >= len(t):
            raise ValueError("Observation outside simulated time")
        return v[k] + (v[k + 1] - v[k]) * (q - t[k]) / (t[k + 1] - t[k])

    def average(v, a, b):
        i, j = bisect_right(t, a), bisect_right(t, b)
        tx = [a, *t[i:j], b]
        vx = [when(v, a), *v[i:j], when(v, b)]
        return sum(
            (z - y) * (x + w) / 2 for y, z, x, w in zip(tx, tx[1:], vx, vx[1:])
        ) / (b - a)

    gate_in_bus = fault != "gate-stuck-low"
    noncharger = []
    bus_kcl = []
    bat_kcl = []
    silicon = []
    internal = []
    for r in rows:
        d = dict(zip(COLUMNS, r))
        uncontrolled = d["q"] + d["gd"] + d["ds"]
        noncharger.append(uncontrolled)
        semiconductor = -d["diode"] + d["leak"] - d["reg"]
        silicon.append(semiconductor)
        noncin = semiconductor - d["cj"] - (d["gs"] + d["gd"] if gate_in_bus else 0)
        internal.append(noncin)
        bus_kcl.append(d["port"] + d["cin"] + d["pull"] - noncin)
        bat_kcl.append(uncontrolled + d["reg"] - d["leak"] - d["cbat"] - d["pack"])
    idx = max(range(len(t)), key=c["port"].__getitem__)
    bat_peak = max(range(len(t)), key=noncharger.__getitem__)
    sign = lambda v: max(0.0, v)
    max_drop = max(b - s for b, s in zip(c["bat"], c["sys"]))
    worst_kcl = 1e6 * max(max(map(abs, bus_kcl)), max(map(abs, bat_kcl)))
    final = average(c["port"], end + 0.245, end + 0.250) * 1e6
    residual = when(c["bus"], end + 0.250)
    measurements = {
        "vsysMin_V": min(c["sys"]),
        "vsysMax_V": max(c["sys"]),
        "windowAfterEdgeStart_ms": [(t[0] - T0) * 1e3, (t[-1] - T0) * 1e3],
        "supplyBelow3V": below_threshold(t, c["sys"], 3.0),
        "supplyBelow2V": below_threshold(t, c["sys"], 2.0),
        "worstVbatMinusVsys_V": max_drop,
        "cellTerminalMin_V": min(c["bat"]),
        "loadMin_mA": 1000 * min(c["load"]),
        "loadPeak_mA": 1000 * max(c["load"]),
        "insertionNonchargerPeak_mA": 1000 * sign(max(noncharger))
        if event == "attach"
        else None,
        "insertionNonchargerPositiveCharge_uC": positive_charge(t, noncharger)
        if event == "attach"
        else None,
        "batteryPathPeakDetails_mA": {
            "timeAfterEdgeStart_us": (t[bat_peak] - T0) * 1e6,
            "Q1ChannelAndBodyIntoBatteryNode": 1000 * c["q"][bat_peak],
            "Q1GateDrainDisplacement": 1000 * c["gd"][bat_peak],
            "Q1DrainSourceDisplacement": 1000 * c["ds"][bat_peak],
            "chargerControlled": 1000 * c["reg"][bat_peak],
            "chargerLeakToUSB": 1000 * c["leak"][bat_peak],
            "cellTerminalActualCharge": 1000 * c["pack"][bat_peak],
            "C2Absorption": 1000 * c["cbat"][bat_peak],
        },
        "chargerPeak_mA": 1000 * max(c["reg"]),
        "cellTerminalPeakCharge_mA": 1000 * sign(max(c["pack"])),
        "portReversePeak_mA": 1000 * sign(max(c["port"])),
        "portPositiveCharge_uC": positive_charge(t, c["port"]),
        "steadyIntoPort_uA": final,
        "steadySiliconIntoBus_uA": average(silicon, end + 0.245, end + 0.250) * 1e6,
        "vbusAfterEdge_V": {
            str(ms) + "ms": when(c["bus"], end + ms / 1000) for ms in (1, 10, 100, 250)
        },
        "portReversePeakBudget_mA": {
            "timeAfterEdgeStart_us": (t[idx] - T0) * 1e6,
            "signedTotalIntoPort": 1000 * c["port"][idx],
            "C1DischargeIntoBus": -1000 * c["cin"][idx],
            "schottkyReverseConduction": -1000 * c["diode"][idx],
            "schottkyDisplacement": -1000 * c["cj"][idx],
            "mosGateDisplacement": -1000 * (c["gs"][idx] + c["gd"][idx])
            if gate_in_bus
            else 0.0,
            "chargerReverseLeak": 1000 * c["leak"][idx],
            "chargerDraw": -1000 * c["reg"][idx],
            "R4Draw": -1000 * c["pull"][idx],
        },
        "maximumKclResidual_uA": worst_kcl,
    }
    checks = {
        "timerOperatingFloor": min(c["sys"]) >= LEV["sysMin_V"],
        "cellRelativeDroop": max_drop <= LEV["maxCellRelativeDrop_V"],
        "kcl": worst_kcl <= LEV["maxKclResidual_uA"],
    }
    if event == "attach":
        checks["batteryNonchargerPeak"] = (
            measurements["insertionNonchargerPeak_mA"]
            <= LEV["peakUnregulatedIntoBattery_mA"]
        )
        checks["batteryNonchargerPositiveCharge"] = (
            measurements["insertionNonchargerPositiveCharge_uC"]
            <= LEV["positiveUnregulatedCharge_uC"]
        )
    else:
        checks["portResidual250ms"] = residual <= LEV["highZResidualAt250ms_V"]
        if event == "port-off":
            checks["steadyOffPortBackfeed"] = (
                sign(final) <= LEV["offPortSteadyReverse_uA"]
            )
    diagnostics = {
        "below3VCharacterizedLampSupply": min(c["sys"]) < LEV["boardLightRangeMin_V"],
        "exceedsTight300mVDroop": max_drop > LEV["tightDropDiagnostic_V"],
    }
    return {
        "status": "passed" if all(checks.values()) else "issues",
        "checks": checks,
        "violations": [k for k, v in checks.items() if not v],
        "diagnostics": diagnostics,
        "measurements": measurements,
    }


def one(
    engine, params, waves, cell, event, edge, phase, fault=None, refine=1, trace=None
):
    deck = make_deck(params, waves, cell, event, edge, phase, fault, refine)
    rows = engine.run(deck)
    if trace:
        with trace.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(
                [
                    "time_s",
                    "VSYS_V",
                    "VBAT_V",
                    "VBUS_V",
                    "intoPort_A",
                    "C1_in_A",
                    "Q1_intoBAT_A",
                    "charger_intoBAT_A",
                    "charger_toVBUS_leak_A",
                    "D1_forward_A",
                    "D1_Cjunction_VBUS_to_VSYS_A",
                    "Q1_Cgs_gate_to_SYS_A",
                    "Q1_Cgd_gate_to_BAT_A",
                    "Q1_Cds_SYS_to_BAT_A",
                    "R4_to_GND_A",
                    "intoCell_A",
                    "C2_in_A",
                    "load_A",
                    "hostTarget_V",
                    "hostEnable",
                ]
            )
            writer.writerows(rows)
    result = analyze(rows, event, edge, fault)
    result.update(
        cellOCV_V=cell,
        event=event,
        edge_us=edge * 1e6,
        phase=phase,
        variant=fault or "nominal",
    )
    return result, deck


def parse_args():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--netlist", required=True, type=Path)
    p.add_argument("--waveform", required=True, type=Path)
    p.add_argument("--waveform-report", type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--ngspice", default=None)
    p.add_argument("--libngspice", default=None)
    return p.parse_args()


def main(args):
    dest = args.out.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    params, h = read_netlist(args.netlist)
    waves, w, linked = read_wave(args.waveform, h, args.netlist, args.waveform_report)
    binary = args.ngspice or (None if args.libngspice else shutil.which("ngspice"))
    if binary:
        binary = shutil.which(binary) or str(Path(binary).resolve())
    library = (
        args.libngspice
        or ctypes.util.find_library("ngspice")
        or (KICAD if Path(KICAD).exists() else None)
    )
    if library and Path(library).exists():
        library = str(Path(library).resolve())
    e = Engine(binary, library)
    base = []
    stress = []
    controls = []
    cwd = os.getcwd()
    try:
        with tempfile.TemporaryDirectory(prefix="spice-", dir=dest) as tmp:
            os.chdir(tmp)
            for cell in (3.0, 3.7, 4.2):
                for event in ("attach", "open", "port-off"):
                    for edge in (10e-6, 0.005):
                        for phase in ("bright", "dim"):
                            row, deck = one(e, params, waves, cell, event, edge, phase)
                            base.append(row)
            for event in ("open", "port-off"):
                row, deck = one(
                    e, params, waves, 4.2, event, 0.005, "bright", "hot-leakage-stress"
                )
                stress.append(row)
            for variant, cell, event, edge in [
                ("low-threshold", 3.0, "open", 10e-6),
                ("high-threshold", 3.0, "open", 10e-6),
                ("low-threshold", 3.0, "attach", 10e-6),
                ("high-threshold", 3.0, "attach", 10e-6),
                ("half-effective-ceramics", 3.0, "open", 0.005),
                ("high-effective-ceramics", 3.0, "open", 0.005),
                ("weak-source", 3.0, "attach", 10e-6),
                ("stiff-source", 3.0, "attach", 10e-6),
                ("5-ohm-host-off", 4.2, "port-off", 10e-6),
                ("100-ohm-host-off", 4.2, "port-off", 10e-6),
                ("higher-pack-resistance", 3.0, "open", 10e-6),
                ("lower-pack-resistance", 3.0, "open", 10e-6),
                ("higher-low-bias-mos-capacitance", 3.0, "attach", 10e-6),
                ("precharged-fast-source", 3.0, "attach", 0.25e-6),
            ]:
                row, _ = one(e, params, waves, cell, event, edge, "bright", variant)
                stress.append(row)
            for fault, event, expected in [
                ("D1-reversed", "port-off", "steadyOffPortBackfeed"),
                ("gate-stuck-low", "attach", "batteryNonchargerPositiveCharge"),
            ]:
                row, deck = one(e, params, waves, 3.7, event, 0.005, "bright", fault)
                row["expectedFailure"] = expected
                row["detected"] = expected in row["violations"]
                controls.append(row)
                (dest / (fault + ".cir")).write_text(deck)
            repeat, _ = one(e, params, waves, 3.0, "attach", 10e-6, "bright", refine=2)
            orig = next(
                r
                for r in base
                if r["cellOCV_V"] == 3
                and r["event"] == "attach"
                and r["edge_us"] == 10
                and r["phase"] == "bright"
            )
            m, n = orig["measurements"], repeat["measurements"]
            resolution = {
                "case": "3.0 V bright, fast attach, 2x temporal refinement",
                "minimumSupplyDelta_mV": 1000 * abs(m["vsysMin_V"] - n["vsysMin_V"]),
                "unregulatedPeakDelta_mA": abs(
                    m["insertionNonchargerPeak_mA"] - n["insertionNonchargerPeak_mA"]
                ),
                "unregulatedChargeDelta_uC": abs(
                    m["insertionNonchargerPositiveCharge_uC"]
                    - n["insertionNonchargerPositiveCharge_uC"]
                ),
            }
            resolution["passed"] = (
                resolution["minimumSupplyDelta_mV"] < 5
                and resolution["unregulatedPeakDelta_mA"] < 0.05
                and resolution["unregulatedChargeDelta_uC"] < 0.01
            )
            fast = next(r for r in stress if r["variant"] == "precharged-fast-source")
            repeat, _ = one(
                e,
                params,
                waves,
                3.0,
                "attach",
                0.25e-6,
                "bright",
                "precharged-fast-source",
                refine=2,
            )
            fast_delta = abs(
                fast["measurements"]["insertionNonchargerPeak_mA"]
                - repeat["measurements"]["insertionNonchargerPeak_mA"]
            )
            resolution.update(
                prechargedPeakDelta_mA=fast_delta,
                prechargedRepeatPeak_mA=repeat["measurements"][
                    "insertionNonchargerPeak_mA"
                ],
            )
            resolution["passed"] &= (
                fast_delta < 0.05 and fast["violations"] == repeat["violations"]
            )
            lowest = min(base, key=lambda r: r["measurements"]["vsysMin_V"])
            one(
                e,
                params,
                waves,
                lowest["cellOCV_V"],
                lowest["event"],
                lowest["edge_us"] * 1e-6,
                lowest["phase"],
                trace=dest / "lowest-nominal-transient.csv",
            )
    finally:
        os.chdir(cwd)
    valid = (
        all(r["detected"] for r in controls)
        and resolution["passed"]
        and all(r["checks"]["kcl"] for r in base + stress + controls)
    )
    nominal = "passed" if all(r["status"] == "passed" for r in base) else "issues"
    sensitivity = "passed" if all(r["status"] == "passed" for r in stress) else "issues"
    status = (
        "incomplete"
        if not valid
        else ("passed" if nominal == sensitivity == "passed" else "issues")
    )
    out = {
        "status": status,
        "regressionStatus": "passed" if valid else "failed",
        "nominalDesignScreen": nominal,
        "sensitivityDesignScreen": sensitivity,
        "engine": e.name,
        "netlistSha256": h,
        "waveformSha256": w,
        "waveformProvenance": linked,
        "nativeSIValues": params,
        "thresholds": LEV,
        "nominalModelParameters": NOMINAL,
        "sensitivityOverrides": VARIANTS,
        "lowestNominalTrace": {
            k: lowest[k] for k in ("variant", "cellOCV_V", "event", "edge_us", "phase")
        },
        "traceFile": "lowest-nominal-transient.csv",
        "limitations": [
            "Current load replays the pre-event supply waveform with breathing phase advancing through the 251 ms hold.",
            "No dynamic lamp feedback, electrochemistry, charger startup state machine, connector bounce or ESD model.",
            "Power and battery impedance, low-bias capacitance, leakage and switching characteristics are behavioral assumptions.",
        ],
        "nominalCases": base,
        "sensitivityCases": stress,
        "negativeControls": controls,
        "stepConvergence": resolution,
    }
    (dest / "results.json").write_text(
        json.dumps(out, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    )
    with (dest / "cases.csv").open("w", newline="") as f:
        fields = [
            "variant",
            "cellOCV_V",
            "event",
            "edge_us",
            "phase",
            "status",
            "vsysMin_V",
            "worstVbatMinusVsys_V",
            "insertionNonchargerPeak_mA",
            "insertionNonchargerPositiveCharge_uC",
            "portReversePeak_mA",
            "steadyIntoPort_uA",
            "vbus250ms_V",
            "violations",
        ]
        writer = csv.DictWriter(f, fields)
        writer.writeheader()
        for row in base + stress + controls:
            m = row["measurements"]
            writer.writerow(
                {
                    **{k: row.get(k, m.get(k)) for k in fields},
                    "vbus250ms_V": m["vbusAfterEdge_V"]["250ms"],
                    "violations": ",".join(row["violations"]),
                }
            )
    print(
        json.dumps(
            {
                k: out[k]
                for k in (
                    "status",
                    "regressionStatus",
                    "nominalDesignScreen",
                    "sensitivityDesignScreen",
                    "stepConvergence",
                )
            }
        )
    )
    return {"passed": 0, "issues": 1, "incomplete": 2}[status]


if __name__ == "__main__":
    args = parse_args()
    try:
        code = main(args)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as error:
        result = {
            "status": "incomplete",
            "regressionStatus": "incomplete",
            "error": str(error),
        }
        args.out.mkdir(exist_ok=True, parents=True)
        (args.out / "results.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False) + "\n"
        )
        print(json.dumps(result, ensure_ascii=False))
        code = 2
    raise SystemExit(code)
