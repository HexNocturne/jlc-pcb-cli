"""Averaged PG/EN, soft-start and contract-transition model for the three-PDO PDU."""

import argparse
import csv
import gzip
import hashlib
import itertools
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def value(text, capacitor=False):
    match = re.match(r"^(\d+(?:\.\d+)?)([pnuRkM])\b", text)
    if not match:
        raise ValueError(f"unsupported passive value: {text}")
    scale = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "R": 1, "k": 1e3, "M": 1e6}[match[2]]
    if capacitor != (scale < 1):
        raise ValueError(f"unexpected passive unit: {text}")
    return float(match[1]) * scale


@dataclass(frozen=True)
class Parts:
    uv_ratio: float
    ov_ratio: float
    pgth_ratio: float
    en5_ratio: float
    en5_bleed_on_ohm: float
    en5_bleed_off_ohm: float
    vpd_bleed_ohm: float
    ilim_a: float
    rise_v_ms: float
    vout: tuple
    tss_ms: tuple
    divider_ohm: tuple
    enable3_pullup_ohm: float
    cin_uF: float
    cout_uF: tuple
    rc_common: float
    rc_input: tuple
    rc_output: tuple
    bleed_ohm: float = 0.0
    bleed_hold_ms: float = 0.0


def extract(netlist, copper, *, inhibit_value="2N7002K"):
    components = {}
    for part in netlist["components"].values():
        ref = part["props"]["Designator"]
        if not ref or ref in components:
            raise ValueError(f"missing or duplicate reference: {ref!r}")
        components[ref] = part

    def actual(ref):
        return {
            str(p["number"]): p["net"] or ""
            for p in components[ref]["pinInfoMap"].values()
        }

    def check(ref, pins, model=None):
        footprint = components[ref]["props"]["Value"]
        if model and not footprint.startswith(model):
            raise ValueError(f"{ref}: expected {model}, found {footprint}")
        observed = actual(ref)
        for pin, expected in pins.items():
            if observed.get(str(pin)) != expected:
                raise ValueError(
                    f"{ref}.{pin}: expected {expected!r}, found {observed.get(str(pin))!r}"
                )

    def passive(ref, net_a, net_b, capacitor=False):
        check(ref, {1: net_a, 2: net_b})
        return value(components[ref]["props"]["Value"], capacitor)

    def resistance(ref, a, b):
        return passive(ref, a, b)

    def capacitance(ref, a, b="GND"):
        return passive(ref, a, b, capacitor=True)

    def ratio(top, bottom, a, node, b="GND"):
        upper, lower = resistance(top, a, node), resistance(bottom, node, b)
        return lower / (upper + lower), upper + lower

    check("U1", {1: "VBUS", 8: "VBUS", 9: "CFG1", 10: "PG_N"}, "CH224A")
    check("Q1", {1: "PG_BASE", 2: "VBUS", 3: "PD_OK"}, "MMBT3906")
    resistance("R4", "PG_N", "PG_BASE")
    resistance("R5", "PG_BASE", "VBUS")
    check(
        "U4",
        {
            1: "EF_EN",
            2: "OVLO",
            3: "EN5",
            4: "PGTH",
            5: "VBUS",
            6: "VPD",
            7: "DVDT",
            8: "GND",
            9: "ILM",
            10: "",
        },
        "TPS259474A",
    )
    check("U6", {1: "GND", 2: "AUX3V3", 3: "VBUS"}, "MCP1799")
    check(
        "U5",
        {1: "AUX3V3", 2: "MCU_SDA", 3: "MCU_SCL", 4: "SDA_EXT", 5: "SCL_EXT"},
        "ATTINY402",
    )
    check("J3", {1: "VPD", 2: "GND", 3: "VOUT5", 4: "VOUT3V3"})

    uv_ratio, _ = ratio("R30", "R31", "PD_OK", "EF_EN")
    ov_ratio, _ = ratio("R32", "R33", "VBUS", "OVLO")
    pgth_ratio, pgth_r = ratio("R34", "R35", "VPD", "PGTH")
    en5_ratio, en5_bleed_on = ratio("R37", "R6", "VPD", "EN5")
    en5_bleed_off = resistance("R37", "VPD", "EN5")
    rilm = resistance("R36", "ILM", "GND")
    rise = 2000 / (1e12 * capacitance("C30", "DVDT"))
    pullup = resistance("R7", "VOUT5", "EN3V3")

    bleed_ohm = bleed_hold_ms = 0.0
    if set(components) & {"U7", "U8", "U9", "Q4", "Q5", "R59"}:
        check(
            "U7",
            {1: "PD_LOST", 2: "GND", 3: "PD_REF", 4: "PD_SENSE", 5: "AUX3V3"},
            "TLV7011",
        )
        check(
            "U8",
            {
                1: "GND",
                2: "PD_LOST",
                3: "AUX3V3",
                4: "GND",
                5: "BLEED_HOLD",
                6: "TIME_C",
                7: "TIME_RC",
                8: "AUX3V3",
            },
            "SN74LVC1G123",
        )
        check(
            "U9",
            {1: "PD_LOST", 2: "BLEED_HOLD", 3: "GND", 4: "BLEED_CTL", 5: "AUX3V3"},
            "SN74LVC1G32",
        )
        check("Q4", {1: "BLEED_GATE", 2: "GND", 3: "BLEED_D"}, "AO3400A")
        check("Q5", {1: "INHIBIT_GATE", 2: "GND", 3: "EF_EN"}, inhibit_value)
        sense, _ = ratio("R50", "R51", "PD_OK", "PD_SENSE")
        ref, _ = ratio("R52", "R53", "AUX3V3", "PD_REF")
        threshold = 3.3 * ref / sense
        if not 3.0 <= threshold <= 5.0 or sense * 28 > 3.3:
            raise ValueError(
                "PD_OK sense or comparator reference outside modeled range"
            )
        timer_r = resistance("R54", "AUX3V3", "TIME_RC")
        timer_c = capacitance("C53", "TIME_RC", "TIME_C")
        bleed_hold_ms = 1.02 * timer_r * timer_c * 1000
        bleed_ohm = resistance("R59", "VPD", "BLEED_D")
        for series, pulldown, gate in (
            ("R55", "R56", "BLEED_GATE"),
            ("R57", "R58", "INHIBIT_GATE"),
        ):
            resistance(series, "BLEED_CTL", gate)
            resistance(pulldown, gate, "GND")
        capacitance("C54", "INHIBIT_GATE")

    cin = 0
    vout, tss_ms, divider, cout = [], [], [], []
    for index, tag in enumerate(("5", "3V3"), start=1):
        rail, en, fb, ss = "VOUT" + tag, "EN" + tag, "FB" + tag, "SS" + tag
        check(
            f"U{index + 1}",
            {
                4: "EN3V3" if index == 1 else "",
                5: fb,
                6: "GND",
                7: "GND",
                8: "GND",
                9: ss,
                10: "VPD",
                11: "VPD",
                12: "VPD",
                13: en,
                14: rail,
                15: "GND",
                16: "GND",
                17: "GND",
            },
            "TPS62130A",
        )
        r, r_sum = ratio(f"R{index}1", f"R{index}2", rail, fb)
        divider.append(r_sum)
        vout.append(0.8 / r)
        tss_ms.append(capacitance(f"C{index}6", ss) * 1.25 / 2.5e-6 * 1000)
        cin += sum(capacitance(f"C{index}{j}", "VPD") for j in (1, 2, 3))
        banks = (4, 5, 7, 8) if bleed_ohm else (4, 5)
        cout.append(sum(capacitance(f"C{index}{j}", rail) for j in banks) * 1e6)

    def milliohm(key, pair=False):
        raw = copper[key]
        if pair and (not isinstance(raw, list) or len(raw) != 2):
            raise ValueError(f"{key}: expected two loop resistances")
        nums = tuple(float(x) / 1000 for x in raw) if pair else (float(raw) / 1000,)
        if any(not math.isfinite(x) or not 0 < x < 1 for x in nums):
            raise ValueError(
                f"{key}: expected finite, positive copper resistance < 1 Ω"
            )
        return nums if pair else nums[0]

    return Parts(
        uv_ratio,
        ov_ratio,
        pgth_ratio,
        en5_ratio,
        en5_bleed_on,
        en5_bleed_off,
        pgth_r,
        3334 / rilm,
        rise,
        tuple(vout),
        tuple(tss_ms),
        tuple(divider),
        pullup,
        cin * 1e6,
        tuple(cout),
        milliohm("commonVBUS_mOhm"),
        milliohm("inputCopper_mOhm", pair=True),
        milliohm("outputCopper_mOhm", pair=True),
        bleed_ohm,
        bleed_hold_ms,
    )


@dataclass(frozen=True)
class Case:
    name: str
    source_from_v: float
    source_to_v: float
    kind: str
    target_a: float = 1.0
    target_raw_a: float = 0.0
    source_limit_a: float = 3.0
    pd_window_ms: float = 20.0
    voltage_ramp_ms: float = 1.0
    oc_scale: float = 1.0
    efficiency: float = 0.90
    k_cap_in: float = 0.60
    k_cap_out: float = 0.65
    rise_scale: float = 1.0
    ss_scale: float = 1.0
    hilo: tuple = (1.20, 1.09)
    uvpin: tuple = (1.20, 1.09)
    ovpin: tuple = (1.20, 1.09)
    buck_pg: tuple = (0.95, 0.90)
    efuse_ron: float = 0.0282
    cable_r: float = 0.05
    recovery_ms: float = 0.050
    resistance_state_leak_a: float = 0.0
    bleed_hold_ms: float = -1.0
    initial_out_v: tuple = (0.0, 0.0)

    @property
    def event_ms(self):
        return (
            50.0 if self.kind.startswith("switch") or self.kind == "ovlo-reset" else 5.0
        )

    @property
    def duration_ms(self):
        if self.kind == "switch-release" and self.source_from_v > self.source_to_v:
            return 600.0
        if self.kind == "ovlo-reset":
            return 160.0
        return (
            295.0
            if self.kind in ("breaker", "pdo-limit")
            else 130.0
            if self.kind.startswith("switch")
            else 85.0
        )

    def stimulus(self, t):
        event = self.event_ms
        if self.kind == "ovlo-reset":
            if t < 5.0:
                return 5.0, False
            for until, voltage in ((event, 15), (65.0, 20), (100.0, 15)):
                if t < until:
                    return voltage, True
            return 12.0, True
        if self.kind == "missing-pdo":
            return 5.0, False
        if self.kind == "switch-hold":
            old, new = self.source_from_v, self.source_to_v
            ramp = min(1.0, max(0.0, (t - event) / self.voltage_ramp_ms))
            return old + ramp * (new - old), True
        if self.kind == "switch-release":
            if t < 5.0:
                return 5.0, False
            if t < event:
                return self.source_from_v, True
            if t < event + self.pd_window_ms:
                return 5.0, False
            ramp = min(1.0, (t - event - self.pd_window_ms) / self.voltage_ramp_ms)
            return 5 + ramp * (self.source_to_v - 5), ramp >= 1.0
        if t < event:
            return 5.0, False
        ramp = min(1.0, (t - event) / self.voltage_ramp_ms)
        return 5.0 + ramp * (self.source_to_v - 5.0), ramp >= 1.0


@dataclass
class Rail:
    out_v: float = 0.0
    enable: bool = False
    pg: bool = False
    vin_ok: bool = False
    start_ms: float = 0.0


@dataclass
class State:
    rails: list
    vpd: float = 0.0
    current: float = 0.0
    efuse_enabled: bool = False
    inrush_complete: bool = False
    ovlo: bool = False
    ovlo_since: float = -1.0
    on_since: float = -1.0
    trip_since: float = -1.0
    retry_at: float = -1.0
    source_high_since: float = -1.0
    contract_dropped: bool = False
    pg: bool = False
    pg_wait: float = -1.0
    reverse_at: float = -1.0
    tripped: int = 0
    events: list = field(default_factory=list)


def clip_zero(v):
    return max(0.0, v)


def turn_on_delay(vbus, c_scale):
    # TPS25947 Rev C Table 6-7 at 3300 pF, linearly interpolate 2.7–12–23 V.
    x0, y0, x1, y1 = (2.7, 0.97, 12, 2.35) if vbus <= 12 else (12, 2.35, 23, 3.69)
    return (y0 + (y1 - y0) * (max(2.7, min(23.0, vbus)) - x0) / (x1 - x0)) * c_scale


def simulate(parts, case, step_ms=0.002, capture=False):
    rails = [Rail(out_v=v) for v in case.initial_out_v]
    s = State(rails=rails)
    frame_count = round(case.duration_ms / step_ms)
    cin = parts.cin_uF * case.k_cap_in
    cout = tuple(c * case.k_cap_out for c in parts.cout_uF)
    start_delay = 0.050
    pg_glitch_ms = 0.012
    ovlo_delay_ms = 0.0012
    efuse_oc_delay_ms = 0.002
    retry_ms = 110.0
    source_overload_ms = 0.130
    ilim = parts.ilim_a * case.oc_scale
    joint_r = parts.rc_common + case.cable_r
    trace = []
    maxima = {
        "eFuse_a": 0.0,
        "vbus_v": 0.0,
        "vpd_v": 0.0,
        "u3_en_minus_vin_v": 0.0,
        "out1_v": 0.0,
        "out2_v": 0.0,
    }
    minima = {"vpd_v": math.inf, "out1_v": math.inf, "out2_v": math.inf}
    interruptions = [0, 0]
    previous = {}
    ready_after_event = [None, None]
    vbus = 5.0
    off_pg_window = [[], []]
    last_pg = False
    hold_until = -1.0
    hold_ms = parts.bleed_hold_ms if case.bleed_hold_ms < 0 else case.bleed_hold_ms

    def event(t, name, data=True):
        s.events.append({"ms": round(t, 6), "signal": name, "value": data})

    for tick in range(frame_count + 1):
        t = tick * step_ms
        source, pd_pg = case.stimulus(t)
        if s.contract_dropped:
            source, pd_pg = 5.0, False
        if pd_pg and s.current > case.source_limit_a:
            if s.source_high_since < 0:
                s.source_high_since = t
            elif t - s.source_high_since + 1e-10 >= source_overload_ms:
                s.contract_dropped, source, pd_pg = True, 5.0, False
                event(t, "PDO_SOURCE_RECOVERY_TO_5V", s.current)
        else:
            s.source_high_since = -1.0

        if parts.bleed_ohm and last_pg and not pd_pg:
            hold_until = t + hold_ms
        last_pg = pd_pg
        vpd_discharge = bool(parts.bleed_ohm and (not pd_pg or t < hold_until))

        vbus = clip_zero(source - joint_r * s.current)
        ef_en_pin = (
            clip_zero(vbus - 0.12) * parts.uv_ratio
            if pd_pg and not vpd_discharge
            else 0.0
        )
        ov_pin = vbus * parts.ov_ratio
        if ov_pin >= case.ovpin[0]:
            if s.ovlo_since < 0:
                s.ovlo_since = t
            if not s.ovlo and t - s.ovlo_since >= ovlo_delay_ms:
                s.ovlo = True
                event(t, "OVLO_TRIP", vbus)
        else:
            s.ovlo_since = -1.0
            if s.ovlo and ov_pin < case.ovpin[1]:
                s.ovlo = False
                event(t, "OVLO_RELEASE", vbus)

        uv_pin = case.uvpin[1 if s.efuse_enabled else 0]
        request_path = vbus > 2.7 and ef_en_pin >= uv_pin and not s.ovlo
        if not pd_pg and s.retry_at >= 0 and not s.contract_dropped:
            s.retry_at = -1.0  # The EN pin was actively driven below VSD.
        wait_retry = t + 1e-10 < s.retry_at
        path_enable = request_path and not wait_retry
        if path_enable and not s.efuse_enabled:
            s.on_since = t
            event(t, "EFUSE_ENABLE")
        elif s.efuse_enabled and not path_enable:
            event(t, "EFUSE_DISABLE")
            s.inrush_complete = False
        s.efuse_enabled = path_enable
        start_window = path_enable and t - s.on_since < turn_on_delay(
            vbus, 1 / case.rise_scale
        )
        max_path = clip_zero(vbus - case.efuse_ron * s.current)
        # Reverse current blocking while the output reservoir is above source;
        # recovery uses the 50 µs datasheet typical when forward headroom returns.
        if path_enable and s.vpd > vbus + 0.0293 and s.reverse_at < 0:
            s.reverse_at = t
            event(t, "EFUSE_REVERSE_BLOCK")
        if s.reverse_at >= 0:
            if not path_enable:
                s.reverse_at = -1.0
            elif vbus - s.vpd > 0.1041 and t - s.reverse_at >= case.recovery_ms:
                s.reverse_at = -1.0
                event(t, "EFUSE_REVERSE_RECOVER")
        feed = path_enable and not start_window and s.reverse_at < 0

        # PG has a separate divider and qualifies on the completed inrush.
        if feed and s.vpd >= max_path - 0.015:
            s.inrush_complete = True
        complete = feed and s.inrush_complete
        pgth = s.vpd * parts.pgth_ratio
        want_pg = (
            ((feed or s.ovlo) and pgth >= case.hilo[1])
            if s.pg
            else (complete and pgth >= case.hilo[0])
        )
        if want_pg != s.pg:
            if s.pg_wait < 0:
                s.pg_wait = t
            if t - s.pg_wait + 1e-10 >= pg_glitch_ms:
                s.pg, s.pg_wait = want_pg, -1.0
        else:
            s.pg_wait = -1.0

        en_pin = [
            s.vpd * parts.en5_ratio if s.pg else 0.07,
            s.rails[0].out_v if s.rails[0].pg or s.vpd < 0.7 else 0.07,
        ]
        demands = []
        for i, rail in enumerate(s.rails):
            # Rail load is resistive at and below nominal. R7 loads VOUT5
            # when PG5 is low. The 3.3 V rail is never discharged by U3 PG.
            target = parts.vout[i]
            rout = (
                parts.rc_output[i] + target / case.target_a
                if case.target_a
                else math.inf
            )
            drain = 1.0 / rout + 1.0 / parts.divider_ohm[i]
            if i == 0 and not rail.pg and s.vpd >= 0.7:
                drain += 1.0 / parts.enable3_pullup_ohm
            discharge = rail.out_v * drain
            vin = clip_zero(
                s.vpd
                - parts.rc_input[i]
                * rail.out_v
                * discharge
                / max(s.vpd * case.efficiency, 0.2)
            )
            rail.vin_ok = vin >= (2.7 if rail.vin_ok else 2.9)
            next_en = rail.vin_ok and en_pin[i] >= (0.45 if rail.enable else 0.90)
            if next_en and not rail.enable:
                rail.start_ms = t
            rail.enable = next_en

            if rail.enable and t - rail.start_ms >= start_delay:
                ss = min(
                    1.0,
                    (t - rail.start_ms - start_delay)
                    / (parts.tss_ms[i] * case.ss_scale),
                )
                ref = min(target * ss, clip_zero(vin - 0.104 * discharge))
                # Prebiased output can discharge through its actual loads until
                # the internal soft-start ramp catches up. It is never forced low.
                need = clip_zero(
                    (ref - rail.out_v) * cout[i] / (1000 * step_ms) + discharge
                )
                current_limit = 1.6 if rail.out_v < 0.5 else 3.6
                from_converter = min(need, current_limit) if ref >= rail.out_v else 0.0
            else:
                from_converter = 0.0
            updated = clip_zero(
                rail.out_v + 1000 * step_ms * (from_converter - discharge) / cout[i]
            )
            demands.append(
                max(updated, rail.out_v)
                * from_converter
                / max(vin * case.efficiency, 0.2)
            )
            rail.out_v = min(updated, max(rail.out_v, target))
            if rail.out_v < 1e-9:
                rail.out_v = 0.0
            pg_threshold = case.buck_pg[1 if rail.pg else 0]
            rail.pg = bool(rail.enable and rail.out_v >= pg_threshold * target)
            if not rail.enable and i == 0 and s.vpd < 0.7:
                maxima["u3_en_minus_vin_v"] = max(
                    maxima["u3_en_minus_vin_v"], en_pin[1] - vin
                )
            if (case.kind.startswith("switch") and t >= case.event_ms) or case.kind in (
                "breaker",
                "pdo-limit",
            ):
                if case.kind.startswith("switch") and rail.out_v < 0.95 * target:
                    interruptions[i] += 1
                minima[f"out{i + 1}_v"] = min(minima[f"out{i + 1}_v"], rail.out_v)
            if (
                t >= case.event_ms
                and rail.out_v >= 0.95 * target
                and ready_after_event[i] is None
            ):
                ready_after_event[i] = t
            if en_pin[i] >= 0.90 and not rail.enable:
                off_pg_window[i].append(t)

        raw = case.target_raw_a * s.vpd / max(case.source_to_v, 1.0)
        # PGTH is always connected. EN5 pull-up is loaded by either divider or PG.
        bleed = s.vpd / parts.vpd_bleed_ohm + s.vpd / (
            parts.en5_bleed_on_ohm if s.pg else parts.en5_bleed_off_ohm
        )
        if vpd_discharge:
            bleed += s.vpd / parts.bleed_ohm
        buck_idle = 3e-6 if s.vpd > 2.7 else 0.0
        reverse_leak = case.resistance_state_leak_a if s.reverse_at >= 0 else 0.0
        demand = sum(demands) + raw + bleed + buck_idle + reverse_leak
        aux_a = 0.006 if source > 3.5 else 0.0
        alpha = 1000 * step_ms / cin
        if feed:
            # Implicit solve for capacitor voltage after the time step with
            # estimated load current fixed over the same short interval.
            dc_resistance = joint_r + case.efuse_ron
            unconstrained_a = (source - joint_r * aux_a - s.vpd + alpha * demand) / (
                dc_resistance + alpha
            )
            # During inrush the chip limits total current. The 474A breaker
            # operates after the inrush ends, with ITIMER open on this board.
            source_path = clip_zero(unconstrained_a)
            if not complete:
                source_path = min(
                    ilim,
                    source_path,
                    demand + cin * case.rise_scale * parts.rise_v_ms / 1000,
                )
            if complete and source_path > ilim:
                if s.trip_since < 0:
                    s.trip_since = t
                elif t - s.trip_since + 1e-10 >= efuse_oc_delay_ms:
                    s.tripped += 1
                    event(t, "EFUSE_BREAKER_TRIP", source_path)
                    s.retry_at = t + retry_ms
                    source_path = 0.0
            else:
                s.trip_since = -1.0
        else:
            source_path = 0.0
            s.trip_since = -1.0
        s.vpd = clip_zero(s.vpd + alpha * (source_path - demand))
        # The port auxiliary rail current is accounted separately from U4 current.
        s.current = source_path + aux_a
        maxima["eFuse_a"] = max(maxima["eFuse_a"], source_path)
        maxima["vbus_v"] = max(maxima["vbus_v"], vbus)
        maxima["vpd_v"] = max(maxima["vpd_v"], s.vpd)
        for i, rail in enumerate(rails):
            maxima[f"out{i + 1}_v"] = max(maxima[f"out{i + 1}_v"], rail.out_v)
        if t >= case.event_ms:
            minima["vpd_v"] = min(minima["vpd_v"], s.vpd)
        states = {
            "CH224_PG_ASSERTED": pd_pg,
            "VPD_DISCHARGE": vpd_discharge,
            "U4_PG": s.pg,
            "U2_EN": rails[0].enable,
            "U2_PG": rails[0].pg,
            "U3_EN": rails[1].enable,
            "U3_PG_MODEL": rails[1].pg,
        }
        for name, state in states.items():
            if state != previous.get(name, False):
                event(t, name, state)
        previous = states
        if capture and tick % max(1, round(0.05 / step_ms)) == 0:
            trace.append(
                (
                    round(t, 6),
                    source,
                    vbus,
                    ef_en_pin,
                    pgth,
                    s.vpd,
                    source_path,
                    *map(
                        int,
                        (
                            state
                            for name, state in states.items()
                            if name != "VPD_DISCHARGE"
                        ),
                    ),
                    en_pin[0],
                    en_pin[1],
                    rails[0].out_v,
                    rails[1].out_v,
                )
            )

    return {
        "name": case.name,
        "dt_us": step_ms * 1000,
        "from_v": case.source_from_v,
        "to_v": case.source_to_v,
        "kind": case.kind,
        "load_a_at_nominal_per_rail": case.target_a,
        "raw_a_at_target_v": case.target_raw_a,
        "source_limit_a": case.source_limit_a
        if math.isfinite(case.source_limit_a)
        else None,
        "source_event_ms": case.event_ms,
        "breaker_threshold_a": ilim,
        "events": s.events,
        "maxima": maxima,
        "minima_after_event": {
            k: v if math.isfinite(v) else None for k, v in minima.items()
        },
        "under_95_pct_ms_after_transition": [
            round(x * step_ms, 6) for x in interruptions
        ],
        "first_out_95pct_after_event_ms": ready_after_event,
        "ends": {
            "vbus_v": vbus,
            "vpd_v": s.vpd,
            "out1_v": rails[0].out_v,
            "out2_v": rails[1].out_v,
        },
        "efuse_trips": s.tripped,
        "source_fallback": s.contract_dropped,
        "unpowered_en_overdrive_ms": [len(w) * step_ms for w in off_pg_window],
    }, trace


def cases():
    for v in (9, 12, 15):
        yield Case(f"cold-{v}v", 5, v, "cold")
        yield Case(
            f"cold-{v}v-slow-corner",
            5,
            v,
            "cold",
            rise_scale=0.75,
            ss_scale=1.08,
            hilo=(1.223, 1.116),
            uvpin=(1.223, 1.116),
            ovpin=(1.183, 1.076),
            buck_pg=(0.98, 0.94),
            efuse_ron=0.045,
            cable_r=0.10,
        )
    for old, new in itertools.permutations((9, 12, 15), 2):
        yield Case(f"{old}v-to-{new}v-pg-held", old, new, "switch-hold")
        yield Case(f"{old}v-to-{new}v-pg-released", old, new, "switch-release")
    yield Case(
        "15v-to-9v-released-reverse-leak",
        15,
        9,
        "switch-release",
        resistance_state_leak_a=0.000234,
    )
    yield Case(
        "12v-prebiased-light-load",
        5,
        12,
        "cold",
        target_a=0.001,
        initial_out_v=(2.5, 1.65),
    )
    for v in (12, 15):
        yield Case(f"cold-{v}v-dual-3a", 5, v, "cold", target_a=3)
    yield Case("requested-12v-missing-pdo", 5, 12, "missing-pdo")
    yield Case("unexpected-20v-input", 5, 20, "cold")
    yield Case("ovlo-return-15v-then-12v", 15, 12, "ovlo-reset")
    yield Case("9v-dual-3a-efuse-breaker", 5, 9, "breaker", target_a=3)
    yield Case(
        "9v-dual-3a-pdo-source-first", 5, 9, "pdo-limit", target_a=3, oc_scale=1.12
    )


def signal_times(result, signal, value=True, after_ms=0.0):
    return [
        row["ms"]
        for row in result["events"]
        if row["signal"] == signal and row["value"] == value and row["ms"] >= after_ms
    ]


def ordered(result, after=0):
    # Exact simultaneous transitions can be legitimate where PG is wired to EN.
    names = ("U4_PG", "U2_EN", "U2_PG", "U3_EN", "U3_PG_MODEL")
    events = [signal_times(result, name, after_ms=after) for name in names]
    return all(events) and all(a[0] <= b[0] for a, b in zip(events, events[1:]))


def assessment(p, rows, followup):
    report = {r["name"]: r for r in rows}
    healthy_rails = lambda r: all(
        r["ends"][f"out{i + 1}_v"] >= 0.95 * expected
        for i, expected in enumerate(p.vout)
    )
    faults = ("unexpected-20v-input", "requested-12v-missing-pdo")
    ok = {
        "startup_order_and_stable_outputs": all(
            ordered(r) and healthy_rails(r)
            for r in rows
            if r["name"].startswith("cold-")
        ),
        "missing_pdo_and_ovlo_hold_off": all(
            not signal_times(report[n], "U2_EN")
            and not signal_times(report[n], "U3_EN")
            for n in faults
        )
        and any(
            e["signal"] == "OVLO_TRIP" for e in report["unexpected-20v-input"]["events"]
        ),
        "ovlo_latch_releases_at_lower_threshold": (
            not any(
                t < 100
                for t in signal_times(
                    report["ovlo-return-15v-then-12v"], "EFUSE_ENABLE", after_ms=50
                )
            )
            and ordered(report["ovlo-return-15v-then-12v"], after=100)
        ),
        "each_pd_pair_reaches_final_outputs": all(
            healthy_rails(r) and not r["efuse_trips"] and not r["source_fallback"]
            for r in rows
            if r["kind"].startswith("switch")
        ),
        "power_good_release_followed_by_ordered_recovery": all(
            ordered(r, after=r["source_event_ms"])
            and min(r["under_95_pct_ms_after_transition"]) > 1
            for r in rows
            if r["kind"] == "switch-release"
        ),
        "separate_source_overload_behavior": report["9v-dual-3a-pdo-source-first"][
            "source_fallback"
        ]
        and report["9v-dual-3a-pdo-source-first"]["efuse_trips"] == 0,
        "efuse_breaker_not_sustained_limiter": report["9v-dual-3a-efuse-breaker"][
            "efuse_trips"
        ]
        >= 2
        and not report["9v-dual-3a-efuse-breaker"]["source_fallback"],
        "prebiased_start_recovers": healthy_rails(report["12v-prebiased-light-load"]),
    }
    differences = {}
    for refined in followup:
        base = report[refined["name"]]
        changes = {}
        for signal in ("U4_PG", "U2_EN", "U2_PG", "U3_EN", "U3_PG_MODEL"):
            refined_times, base_times = (
                signal_times(refined, signal),
                signal_times(base, signal),
            )
            changes[signal] = (
                None
                if len(refined_times) != len(base_times)
                else max(
                    (abs(a - b) for a, b in zip(refined_times, base_times)), default=0
                )
            )
        changes["minimumOutputV"] = max(
            (
                abs(
                    base["minima_after_event"][key] - refined["minima_after_event"][key]
                )
                for key in ("out1_v", "out2_v")
                if base["minima_after_event"][key] is not None
            ),
            default=0,
        )
        differences[refined["name"]] = changes
    ok["half_step_consistency"] = all(
        d["minimumOutputV"] < 0.02
        and all(
            value is not None and value < 1.0
            for key, value in d.items()
            if key != "minimumOutputV"
        )
        for d in differences.values()
    )
    findings = []
    for r in rows:
        if r["kind"].startswith("switch"):
            if max(r["under_95_pct_ms_after_transition"]) >= 0.1:
                findings.append(
                    {
                        "code": "OUTPUT_INTERRUPTION",
                        "case": r["name"],
                        "out1Out2Below95Ms": r["under_95_pct_ms_after_transition"],
                    }
                )
        if r["efuse_trips"]:
            findings.append(
                {"code": "EFUSE_BREAKER", "case": r["name"], "trips": r["efuse_trips"]}
            )
        if r["source_fallback"]:
            findings.append({"code": "PDO_SOURCE_FALLBACK", "case": r["name"]})
        waits = [
            t - r["source_event_ms"] - 21.0
            for t in signal_times(
                r, "EFUSE_REVERSE_RECOVER", after_ms=r["source_event_ms"]
            )
        ]
        if r["kind"] == "switch-release" and waits:
            findings.append(
                {
                    "code": "VPD_HOLD_UP_REVERSE_BLOCK",
                    "case": r["name"],
                    "msAfterNewSourceReady": max(waits),
                }
            )
    return ok, differences, findings


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--netlist", required=True, type=Path)
    p.add_argument("--copper", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    args = p.parse_args()
    net = json.loads(args.netlist.read_bytes())
    copper = json.loads(args.copper.read_bytes())
    parts = extract(net, copper)
    args.out.mkdir(parents=True, exist_ok=False)
    rows, samples, followup = [], [], []
    for case in cases():
        result, trace = simulate(parts, case, capture=True)
        rows.append(result)
        samples.extend((case.name, *row) for row in trace)
        if case.name in {
            "cold-12v-dual-3a",
            "15v-to-9v-pg-released",
            "15v-to-9v-pg-held",
            "9v-dual-3a-efuse-breaker",
            "9v-dual-3a-pdo-source-first",
        }:
            followup.append(simulate(parts, case, step_ms=0.001)[0])
    checks, convergence, findings = assessment(parts, rows, followup)
    payload = {
        "status": "passed" if all(checks.values()) else "regression-failed",
        "model": "millisecond averaged eFuse, PG/EN and resistive-output-load behavioral model",
        "inputSha256": {"nativeNetlist": sha(args.netlist), "copper": sha(args.copper)},
        "thresholds": {
            "eFuseInputEnableSourceVThroughPNP": [
                1.20 / parts.uv_ratio + 0.12,
                1.09 / parts.uv_ratio + 0.12,
            ],
            "eFuseInputOverVoltageLockoutV": [
                1.20 / parts.ov_ratio,
                1.09 / parts.ov_ratio,
            ],
            "eFuseOutputPG_V": [1.20 / parts.pgth_ratio, 1.09 / parts.pgth_ratio],
            "eFuseGateReadyRequiresInrushCompletion": True,
            "eFusePGA_PGD_deglitch_us": 12,
            "eFuseCurrentBreakerA": parts.ilim_a,
            "eFuseRetryMs": 110,
            "eFuseSlew_V_per_ms": parts.rise_v_ms,
            "buckSoftStartMs": parts.tss_ms,
            "buckENHiLowV": [0.90, 0.45],
            "buckPGHiLowFraction": [0.95, 0.90],
        },
        "nativeParameters": vars(parts),
        "assumptions": [
            "Board-local voltages with positive current from USB to raw VPD and each regulator. Copper resistances are fixed DC loop equivalents.",
            "Buck inrush, headroom and current limits are behavioral. LC/PWM cycles, compensation, overcurrent spikes and EMI are outside this time-domain model.",
            "Output loads are resistors rated at the requested operating point. Contract fallback handling is a 0.13 ms modeled guard at the PDO limit, not one vendor's USB-PD policy.",
            "Nominal output-to-input conversion efficiency is 90%; effective VPD and rail capacitances are respectively 60% and 65% of nominal, with raw VPD unloaded.",
            "Cold source rises 5 V to requested voltage in 1 ms and asserts PG at completion. Transition brackets use uninterrupted 1 ms source change or CH224 PG release with a 20 ms 5 V window and subsequent 1 ms ramp. WCH does not specify this waveform as a guarantee.",
            "An eFuse trip disconnects input power and resets PG after delay, followed by a typical 110 ms retry. The ITIMER pin is open; a 2 us model cutoff near threshold is an optimistic timing extrapolation from the datasheet >1.2 times ILIM test.",
            "The cold-start timing model does not include charging the USB port input capacitors or transient source-port overshoot. Pin PG pull-low when VIN disappears is outside the modeled eFuse range. U3 PG is computed from output as an internal state and is physically unconnected.",
            "No external backfeed or deliberate output discharge for 3.3 V; 5 V PG pull-down dissipates through R7 and output divider/load.",
        ],
        "cases": rows,
        "waveform": "sequence.csv.gz",
        "stepComparison": convergence,
        "checks": checks,
        "engineeringFindings": findings,
        "sources": [
            "https://www.wch.cn/downloads/CH224DS1_PDF.html",
            "https://www.ti.com/lit/ds/symlink/tps25947.pdf",
            "https://www.ti.com/lit/ds/symlink/tps62130a.pdf",
        ],
    }
    (args.out / "sequence.json").write_text(
        json.dumps(payload, indent=2, allow_nan=False) + "\n"
    )
    with gzip.open(
        args.out / "sequence.csv.gz", "wt", newline="", encoding="utf-8"
    ) as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(
            [
                "case",
                "time_ms",
                "source_v",
                "VBUS_v",
                "EF_EN_v",
                "PGTH_v",
                "VPD_v",
                "EF_I_A",
                "CH224_PG_ASSERTED",
                "U4_PG",
                "U2_EN",
                "U2_PG",
                "U3_EN",
                "U3_PG_MODEL",
                "EN5_v",
                "EN3V3_v",
                "VOUT5_v",
                "VOUT3V3_v",
            ]
        )
        writer.writerows(
            [f"{v:.8g}" if isinstance(v, float) else v for v in row] for row in samples
        )
    print(
        json.dumps({"status": payload["status"], "cases": len(rows), "checks": checks})
    )
    return int(not all(checks.values()))


if __name__ == "__main__":
    raise SystemExit(main())
