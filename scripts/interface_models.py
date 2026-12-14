"""Common-clock timing, surface differential pairs, return transitions and SAR screening."""

import math
import runpy
from collections import defaultdict
from pathlib import Path

import numpy as np
from scipy.linalg import expm
from shapely.geometry import LineString
from shapely.ops import nearest_points

HERE = Path(__file__).resolve().parent
IMPEDANCE = runpy.run_path(str(HERE / "integrity-impedance.py"))
# IPC-356 uses rounded pad/drill coordinates. Never use this to bridge route gaps.
IPC_MM = 0.004


def require(test, message):
    if not test:
        raise ValueError(message)


def number(x, *, positive=False, signed=False):
    require(
        type(x) in (int, float)
        and math.isfinite(x)
        and (signed or x >= 0)
        and (not positive or x > 0),
        f"Invalid model value {x!r}",
    )
    return x


def interval(pair, signed=False):
    lo, hi = pair
    require(number(lo, signed=signed) <= number(hi, signed=signed), "Reversed interval")
    return lo, hi


def required_cases(cases):
    require(
        all(type(s["required"]) is bool for s in cases.values())
        and any(s["required"] for s in cases.values()),
        "Need at least one required case",
    )


def ref(label):
    return label.rsplit(".", 1)[0]


def flight(row, pads, ends, spec):
    """Trace a unique path through a tree. Ignore off-path fanout."""
    graph = defaultdict(list)

    def key(p, layer):
        return (round(p[0], 5), round(p[1], 5), layer)

    def edge(i, j, mm, via):
        require(i != j, "Degenerate edge")
        graph[i].append((j, mm, via))
        graph[j].append((i, mm, via))

    for s in row["segments"]:
        a, b = s["a"], s["b"]
        edge(key(a, s["layer"]), key(b, s["layer"]), math.dist(a, b), 0)
    for p in row["vias"]:
        # Only two incident trace layers are supported on one through barrel.
        nodes = [k for k in graph if k[:2] == key(p, None)[:2]]
        require(len(nodes) == 2, f"Ambiguous transition at {p}")
        edge(*nodes, 0, 1)

    def endpoint(label):
        require(label in row["pins"], f"Wrong endpoint {label}")
        p, layer = pads[label]
        matches = [k for k in graph if k[2] == layer and math.dist(k[:2], p) < IPC_MM]
        require(len(matches) == 1, f"Unresolved pad center {label} {p}")
        return matches[0]

    start, end = map(endpoint, ends)
    costs = {start: (0, 0)}
    pending = [start]
    while pending:
        node = pending.pop()
        length, vias = costs[node]
        for nxt, d, v in graph[node]:
            if nxt not in costs:
                costs[nxt] = (length + d, vias + v)
                pending.append(nxt)
    require(
        start != end
        and len(costs) == len(graph)
        and sum(map(len, graph.values())) == 2 * (len(graph) - 1),
        f"Open or non-tree timing route {ends}",
    )
    length, vias = costs[end]
    return {
        "pins": ends,
        "xyPinsMm": [pads[p][0] for p in ends],
        "xyMm": length,
        "viaCount": vias,
        "ns": [
            (length * s + vias * t) / 1000
            for s, t in zip(interval(spec["psPerMm"]), interval(spec["viaPs"]))
        ],
    }


def timing(nets, pads, c):
    require(
        c["model"] == "common-clock" and c["paths"] and c["clocks"],
        "Missing common-clock paths",
    )
    required_cases(c["scenarios"])
    period = (
        1000
        / number(c["frequencyMHz"], positive=True)
        / (1 + number(c["oscillatorPpm"]) * 1e-6)
    )
    reserve = number(c["uncertaintyNs"])
    number(c["psPerMm"][0], positive=True)
    clocks = {}
    sources = set()
    used = {v[k] for v in c["paths"].values() for k in ("launchClock", "captureClock")}
    require(used == set(c["clocks"]), "Unused or missing clock branch")
    for name, chain in c["clocks"].items():
        sources.add(chain[0][1])
        legs = []
        for net, src, dst in chain:
            if legs:
                prev = legs[-1]["pins"][1]
                require(
                    ref(prev) == ref(src) and prev != src and legs[-1]["net"] != net,
                    f"Clock discontinuity {name}",
                )
            legs.append(dict(net=net, **flight(nets[net], pads, [src, dst], c)))
        clocks[name] = {
            "legs": legs,
            "ns": [sum(x["ns"][i] for x in legs) for i in (0, 1)],
        }
    require(len(sources) == 1, "Clocks must share one source")
    paths = {}
    reports = {v: {} for v in c["scenarios"]}
    limits = c["limits"]
    require(set(limits) == {"minSetupNs", "minHoldNs"}, "Unknown timing limits")
    for net, path in c["paths"].items():
        route = paths[net] = flight(nets[net], pads, path["pins"], c)
        launch, capture = [
            clocks[path[role]] for role in ("launchClock", "captureClock")
        ]
        for pin, clk in zip(path["pins"], [launch, capture]):
            require(
                ref(pin) == ref(clk["legs"][-1]["pins"][1]),
                f"Clock and data component mismatch {pin}",
            )
        src, dst = launch["ns"], capture["ns"]
        for name, case in c["scenarios"].items():
            early, late = interval(case["launchNs"][path["launch"]], signed=True)
            su, h = case["setupHoldNs"][path["capture"]]
            setup = (
                period
                + dst[0]
                - src[1]
                - late
                - route["ns"][1]
                - number(su, signed=True)
                - reserve
            )
            hold = (
                src[0]
                - dst[1]
                + early
                + route["ns"][0]
                - number(h, signed=True)
                - reserve
            )
            reports[name][net] = {
                "setupNs": setup,
                "holdNs": hold,
                "required": case["required"],
                "passed": setup > number(limits["minSetupNs"])
                and hold > number(limits["minHoldNs"]),
            }
    return {"paths": paths, "clocks": clocks, "periodMinNs": period, "margin": reports}


def via_response(nh, pf, mhz, port):
    w = 2j * math.pi * number(mhz, positive=True) * 1e6
    z, y = w * nh * 1e-9 / 2, w * number(pf) * 1e-12
    a, b, c = 1 + z * y, 2 * z + z * z * y, y
    denom = 2 * a + b / port + c * port
    s11, s21 = abs((b / port - c * port) / denom), abs(2 / denom)
    require(
        abs(s11 * s11 + s21 * s21 - 1) < 1e-10,
        "Lossless transition failed conservation",
    )
    return {
        "MHz": mhz,
        "pF": pf,
        "reflectionPercent": 100 * s11,
        "transmissionPercent": 100 * s21,
    }


def returns(nets, drills, layers, planes, c):
    signal = list(layers)
    refs = c["referenceLayers"]
    require(
        c["model"] == "parallel-vias"
        and len(signal) >= 4
        and refs == [signal[1], signal[-2]],
        "Need the two inner references adjacent to outer signal layers",
    )
    span = layers[refs[1]][1] - layers[refs[0]][1]
    ground = [
        (p, d)
        for n, p, d, contacts in drills
        if n == c["referenceNet"] and set(refs) <= contacts
    ]
    require(
        ground
        and c["nets"]
        and len(set(c["nets"])) == len(c["nets"])
        and c["capPf"]
        and c["frequencyMHz"],
        "Missing return stitching, signal or sweep",
    )
    limits = c["limits"]
    require(
        {"maxGapMm", "maxDistanceMm"}
        <= limits.keys()
        <= {"maxGapMm", "maxDistanceMm", "maxInductiveMv", "maxReflectionPercent"},
        "Unexpected return limits",
    )
    rows = []
    for n in c["nets"]:
        row = nets[n]
        require(
            set(row["layers"]) <= {signal[0], signal[-1]} and n != c["referenceNet"],
            f"Unsupported transition {n}",
        )
        for p in row["vias"]:
            for layer in (signal[0], signal[-1]):
                require(
                    any(
                        s["layer"] == layer
                        and min(math.dist(s[k], p) for k in ("a", "b")) < 1e-5
                        for s in row["segments"]
                    ),
                    f"Missing via endpoint {n} {p}",
                )
            holes = [
                d
                for name, q, d, contacts in drills
                if name == n
                and math.dist(p, q) < IPC_MM
                and {signal[0], signal[-1]} <= contacts
            ]
            dist, q, dia = min((math.dist(p, q), q, d) for q, d in ground)
            require(
                len(holes) == 1 and abs(dia - holes[0]) < 0.001 and dist > dia > 0,
                f"Unmatched via or unequal drill diameters {n} {p}",
            )
            inductance = 0.4 * span * math.acosh(dist / holes[0])
            line = LineString([p, q])
            a, b = number(c["signalRadiusMm"]), number(c["returnRadiusMm"])
            require(
                a + b < dist and min(a, b) >= dia / 2,
                f"Invalid radial clearance window {n} {p}",
            )
            ray = LineString([line.interpolate(a), line.interpolate(dist - b)])
            gaps = {ext: ray.difference(poly).length for ext, poly in planes.items()}
            sweep = [
                via_response(inductance, pf, f, number(c["portOhms"], positive=True))
                for pf in c["capPf"]
                for f in c["frequencyMHz"]
            ]
            mv = (
                inductance
                * number(c["currentMA"], positive=True)
                / number(c["edgeNs"], positive=True)
            )
            metrics = {
                "maxDistanceMm": dist,
                "maxGapMm": max(gaps.values()),
                "maxInductiveMv": mv,
                "maxReflectionPercent": max(s["reflectionPercent"] for s in sweep),
            }
            rows.append(
                {
                    "net": n,
                    "via": p,
                    "nearestReturn": q,
                    "spacingMm": dist,
                    "holeMm": dia,
                    "loopNH": inductance,
                    "frequencySweep": sweep,
                    "gapOnReturnRayMm": gaps,
                    "inductiveMv": mv,
                    "violations": [
                        k for k, v in limits.items() if metrics[k] > number(v)
                    ],
                }
            )
    require(rows, "No transitions found")
    return {"spanMm": span, "transitions": rows}


def differential(nets, stack, c, plane):
    require(c["model"] == "surface-pair" and c["pairs"], "Missing surface pairs")
    required_cases(c["corners"])
    t, above, below = IMPEDANCE["stack_section"](
        stack, str(c["layer"]), [str(c["referenceLayer"])]
    )
    require(len(above) + len(below) == 1, "Need a single outer dielectric")
    coat, source = IMPEDANCE["surface"](stack, c, above, below)
    require(source != "unknown", "Missing mask parameters")
    h, dk = (above or below)[0]
    coarse, fine = c["mesh"]
    require(
        type(coarse) is type(fine) is int and 1 < coarse < fine,
        "Need two increasing mesh resolutions",
    )
    limits = c["limits"]
    require(set(limits) == {"minOhm", "maxOhm"}, "Unexpected impedance limits")
    low, high = interval([limits["minOhm"], limits["maxOhm"]])
    out = []
    members = [net for pair in c["pairs"].values() for net in pair]
    require(
        len(members) == len(set(members)) and c["referenceNet"] not in members,
        "Duplicate or self-referenced signal",
    )
    for name, (pos, neg) in c["pairs"].items():
        require(
            pos != neg and not (nets[pos]["vias"] or nets[neg]["vias"]),
            f"Invalid surface pair {name}",
        )
        p, q = [nets[n]["segments"] for n in (pos, neg)]
        widths = [s["widthMm"] for s in p + q]
        require(
            max(widths) - min(widths) < 1e-5
            and all(s["layer"] == c["layer"] for s in p + q),
            f"Nonuniform width or wrong layer {name}",
        )
        w = sum(widths) / len(widths)
        plus, minus = [[LineString([s["a"], s["b"]]) for s in segs] for segs in (p, q)]
        pitch, i, j = min(
            (l.distance(r), i, j)
            for i, l in enumerate(plus)
            for j, r in enumerate(minus)
        )
        points = nearest_points(plus[i], minus[j])
        require(
            plane.covers(LineString(points)),
            f"Missing reference under closest cut {name}",
        )
        cases = []
        for label, corner in c["corners"].items():
            dw, dh, de = [
                number(corner[key], signed=True)
                for key in ("widthDeltaMm", "heightDeltaMm", "dkDelta")
            ]
            require(
                0 < w + dw < pitch and h + dh > 0 and dk + de >= 1,
                f"Invalid cross section {name} {label}",
            )
            dielectric = ((h + dh, dk + de),)
            values = []
            for gap in (pitch - w - dw, None):
                vals = [
                    IMPEDANCE["solve"](
                        w + dw,
                        gap,
                        t,
                        dielectric if above else (),
                        dielectric if below else (),
                        res,
                        coat,
                    )
                    * (2 if gap is None else 1)
                    for res in c["mesh"]
                ]
                z = vals[-1]
                margin = max(
                    number(c["minimumRelativeMargin"]) * z,
                    number(c["meshMultiplier"]) * abs(vals[0] - z),
                )
                values.append(
                    {
                        "zOhm": z,
                        "marginOhm": margin,
                        "inside": z - margin >= low and z + margin <= high,
                    }
                )
            cases.append(
                {
                    "corner": label,
                    "required": corner["required"],
                    "closestParallel": values[0],
                    "uncoupled": values[1],
                }
            )
        out.append(
            {
                "pair": name,
                "nets": [pos, neg],
                "widthMm": w,
                "closestPitchMm": pitch,
                "closestIds": [p[i]["id"], q[j]["id"]],
                "xyMm": [list(pt.coords[0]) for pt in points],
                "cases": cases,
            }
        )
    return {
        "copperMm": t,
        "dielectricMm": h,
        "dk": dk,
        "coating": coat,
        "coatingSource": source,
        "pairs": out,
    }


def adc(c, parts):
    require(
        c["model"] == "ratiometric-divider"
        and c["corners"]
        and c["refSweepHz"]
        and c["wipers"],
        "Missing divider corners or sweeps",
    )

    def net(pin):
        name, num = pin.rsplit(".", 1)
        return parts[name]["pins"][num]

    def element(role, key):
        labels = c[role]
        require(
            len(set(labels)) == len(labels) and len(set(map(ref, labels))) == 1,
            f"Invalid {role} pins",
        )
        return number(parts[ref(labels[0])]["model"][key], positive=True)

    pot = element("divider", "potOhms")
    series = element("series", "seriesOhms")
    cap = element("shunt", "capNF")
    gnd, tap, supply = map(net, c["divider"])
    vin = net(c["input"])
    require(
        len({gnd, tap, supply, vin}) == 4
        and [gnd, supply] == [net(c["ground"]), net(c["reference"])]
        and list(map(net, c["series"])) == [tap, vin]
        and list(map(net, c["shunt"])) == [vin, gnd],
        "ADC pin topology mismatch",
    )
    require(
        len({ref(c[k]) for k in ("input", "reference", "ground")}) == 1,
        "ADC reference or ground on wrong device",
    )
    for key in ("bits", "samples"):
        require(type(c[key]) is int and c[key] > 0, key)
    for key in (
        "sampleCapPf",
        "sampleCycles",
        "conversionCycles",
        "clockMHz",
        "rate",
        "switchOhms",
        "vref",
        "snrDB",
    ):
        number(c[key], positive=True)
    for key in ("leakNA", "refPeakMv", "typicalErrorLsb", "refTolerance"):
        number(c[key])
    require(
        number(c["temperatureC"], signed=True) > -273.15 and c["refTolerance"] < 1,
        "Invalid operating conditions",
    )
    codes = math.ldexp(1.0, c["bits"])
    require(0.5 in c["wipers"], "Include midpoint for worst divider resistance")
    rc = c["sampleCapPf"] * 1e-12
    ta = c["sampleCycles"] / c["clockMHz"] * 1e-6
    tc = c["conversionCycles"] / c["clockMHz"] * 1e-6
    ts = 1 / c["rate"]
    require(ts > ta + tc, "ADC rate exceeds conversion budget")
    v = c["vref"]
    lsb = v / codes
    kT = 1.380649e-23 * (273.15 + c["temperatureC"])
    white = v / (2 * math.sqrt(2)) * 10 ** (-c["snrDB"] / 20)
    tests = []
    for wiper in c["wipers"]:
        require(number(wiper) <= 1, "Invalid wiper position")
        for corner, k in c["corners"].items():
            R = (
                series * number(k["seriesFactor"], positive=True)
                + pot * number(k["potFactor"], positive=True) * wiper * (1 - wiper)
                + number(k["contactOhms"])
            )
            C = cap * number(k["capFactor"], positive=True) * 1e-9
            sw = c["switchOhms"]
            # Error states relative to ideal source, two capacitors during track.
            A = np.array(
                [[-(1 / R + 1 / sw) / C, 1 / sw / C], [1 / sw / rc, -1 / sw / rc]]
            )
            B = expm(A * ta)
            decay = math.exp(-(ts - ta) / (R * C))
            # Stress: full-scale sampling capacitor mismatch on every conversion.
            dc = B[0, 1] * v * decay / (1 - B[0, 0] * decay)
            stress = B[1, 0] * dc + B[1, 1] * v
            require(math.isfinite(stress) and stress >= 0, "Unstable ADC state")
            tests.append(
                {
                    "wiper": wiper,
                    "corner": corner,
                    "Rohm": R,
                    "fcHz": 1 / (2 * math.pi * R * C),
                    "settleHalfLsbMs": math.log(2 * codes) * R * C * 1e3,
                    "capThermalUv": math.sqrt(kT / C) * 1e6,
                    "leakMv": c["leakNA"] * 1e-6 * R,
                    "fullStepRecurringLsbs": stress / lsb,
                    "refScaleMv": wiper * v * c["refTolerance"] * 1e3,
                }
            )
    ripple = []
    # Small-signal ratio error from ripple shared by the divider and VREF+.
    tau = (series + pot / 4) * cap * 1e-9
    for freq in c["refSweepHz"]:
        number(freq)
        w = 2 * math.pi * freq
        single = 500 * c["refPeakMv"] * abs(1 / (1 + 1j * w * tau) - 1)
        # Reduce frequency modulo sample rate before evaluating the boxcar response.
        ratio = math.remainder(freq, c["rate"]) / c["rate"]
        gain = float(abs(np.sinc(ratio * c["samples"]) / np.sinc(ratio)))
        ripple.append({"hz": freq, "peakUv": single, "afterMeanPeakUv": single * gain})
    metrics = {
        "maxSourceOhms": max(r["Rohm"] for r in tests),
        "maxRecurringLsb": max(r["fullStepRecurringLsbs"] for r in tests),
        "maxSettleMs": max(r["settleHalfLsbMs"] for r in tests),
        "maxLeakMv": max(r["leakMv"] for r in tests),
        "maxAvgProxyUv": white * 1e6 / math.sqrt(c["samples"]),
        "maxRippleUv": max(r["afterMeanPeakUv"] for r in ripple),
    }
    limits = c["limits"]
    require(
        {"maxSourceOhms", "maxRecurringLsb"} <= limits.keys() <= metrics.keys(),
        "Invalid ADC limits",
    )
    return {
        "violations": [k for k, v in limits.items() if metrics[k] > number(v)],
        "worst": metrics,
        "worstCases": {
            key: max(tests, key=lambda row: row[field])
            for key, field in [
                ("maxSourceOhms", "Rohm"),
                ("maxRecurringLsb", "fullStepRecurringLsbs"),
                ("maxSettleMs", "settleHalfLsbMs"),
                ("maxLeakMv", "leakMv"),
            ]
        },
        "midpointRefSweep": ripple,
        "maxSourceOhms": max(r["Rohm"] for r in tests),
        "dividerMA": v * 1e3 / pot,
        "maxDividerMW": (v * (1 + c["refTolerance"])) ** 2
        * 1e3
        / (min(k["potFactor"] for k in c["corners"].values()) * pot),
        "lsbUv": lsb * 1e6,
        "trackUs": ta * 1e6,
        "busyUs": (ta + tc) * 1e6,
        "quantizationUv": lsb * 1e6 / math.sqrt(12),
        "sampleThermalUv": math.sqrt(kT / rc) * 1e6,
        "whiteProxyUv": white * 1e6,
        "avgProxyUv": white * 1e6 / math.sqrt(c["samples"]),
        "typicalErrorMv": c["typicalErrorLsb"] * lsb * 1e3,
        "halfCodeMv": lsb * 500,
        "delayMs": 500 * (c["samples"] - 1) / c["rate"],
        "cases": tests,
    }
