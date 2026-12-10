"""Coupled DC power, sustained load and steady-state temperature screening."""

import argparse
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path

PD_V = (9, 12, 15)
RATED_BUCK_A = 3.0
TPS_TJ_MAX_C = 125.0
COIL_MAX_C = 165.0
# Figure 9-6 / 9-10, visual readings at 1/2/3 A; roughly ±0.5 percentage point.
EVM_EFFICIENCY = (
    ((0.931, 0.923, 0.904), (0.948, 0.933, 0.915)),
    ((0.901, 0.888, 0.865), (0.871, 0.871, 0.852)),
)


@dataclass(frozen=True)
class Corner:
    name: str
    ambient_C: float
    cable_mOhm: float
    pdoScale: float
    tripScale: float
    rilmTolerance: float
    auxiliary_A: float
    fetHigh_mOhm: float
    fetLow_mOhm: float
    fetTemperatureCoeff: float
    efuse_mOhm: float
    efuseTemperatureCoeff: float
    inductor_mOhm: float
    effectiveLScale: float
    dynamicLossScale: float
    referenceScale: float
    thetaSelf_K_W: tuple
    thetaMutual_K_W: float


NOMINAL = Corner(
    "nominal",
    25,
    60,
    1,
    1,
    0,
    0.004,
    90,
    40,
    0.003,
    28.2,
    0.004,
    13.2,
    1,
    1,
    1,
    (45, 45, 74.5, 27, 27),
    6,
)
HOT = Corner(
    "hotConservative",
    50,
    150,
    0.95,
    0.85,
    0.01,
    0.016,
    170,
    70,
    0,
    45,
    0,
    14.5,
    0.8,
    1.20,
    1.018,
    (60, 60, 95, 38, 38),
    12,
)
SOURCE_DATA = {
    "buck": "https://www.ti.com/lit/ds/symlink/tps62130a.pdf",
    "efuse": "https://www.ti.com/lit/ds/symlink/tps25947.pdf",
    "inductor": "https://www.coilcraft.com/en-us/products/power/high-voltage-inductors/xal/xal50xx/xal5030-222/",
    "connector": "https://gct.co/files/drawings/usb4125.pdf",
}


def thermal_geometry(data):
    """Translate verified via geometry into axial thermal resistance checks."""
    shape = data.get("thermalGeometry")
    if shape is None:
        return None
    thickness = valid_number(shape["boardThicknessMm"], "boardThicknessMm", 0.1, 5)
    area = valid_number(shape["bottomGroundAreaMm2"], "bottomGroundAreaMm2", 1, 1e6)
    refs = {}
    for ref in ("U2", "U3"):
        holes = shape["viaHoleDiametersMm"][ref]
        if not holes or len(holes) > 64:
            raise ValueError(f"{ref} thermal via count outside 1..64")
        diameters = [valid_number(h, ref, 0.1, 2) / 1000 for h in holes]
        edges = []
        for plating_um in (20, 25):
            plating_m = plating_um * 1e-6
            cross_section = math.pi * sum(
                plating_m * (d + plating_m) for d in diameters
            )
            edges.append(thickness / 1000 / (390 * cross_section))
        refs[ref] = {
            "barrels": len(holes),
            "bottomOnlyBarrelResistance_K_W": {"20um": edges[0], "25um": edges[1]},
        }
    return {
        "assumedCopperThermalConductivity_W_mK": 390,
        "assumedSurfaceConvectionPlusRadiation_W_m2K": 10,
        "boardThicknessMm": thickness,
        "bottomGroundAreaMm2": area,
        "uniformBottomPlaneToAir_K_W": 1 / (10 * area * 1e-6),
        "regulators": refs,
    }


def valid_number(v, name, minimum, maximum):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{name} must be numeric")
    if not math.isfinite(v) or not minimum <= v <= maximum:
        raise ValueError(f"{name} outside {minimum}..{maximum}")
    return v


def prepared(data):
    values = {}
    for name, low, high in (
        ("efuseRilmOhm", 549, 6650),
        ("commonVBUS_mOhm", 0, 250),
    ):
        values[name] = valid_number(data[name], name, low, high)
    for name, low, high in (
        ("outputV", 0.9, 6),
        ("inductance_uH", 1, 4.7),
        ("inputCopper_mOhm", 0, 250),
        ("outputCopper_mOhm", 0, 250),
    ):
        seq = data[name]
        if not isinstance(seq, (tuple, list)) or len(seq) != 2:
            raise ValueError(f"{name} needs the two converter values")
        values[name] = tuple(valid_number(x, name, low, high) for x in seq)
    if any(abs(a - b) > 0.075 for a, b in zip(values["outputV"], (5, 3.3))):
        raise ValueError(
            "efficiency calibration applies to the original 5 V / 3.3 V rails"
        )
    values["pdoCurrent_A"] = {
        str(v): valid_number(
            data.get("pdoCurrent_A", {}).get(str(v), 3), f"{v} V PDO", 0, 5
        )
        for v in PD_V
    }
    values["cableLoop_mOhm"] = valid_number(
        data.get("cableLoop_mOhm", 60), "cableLoop_mOhm", 0, 250
    )
    values["hotCableLoop_mOhm"] = valid_number(
        data.get("hotCableLoop_mOhm", 150), "hotCableLoop_mOhm", 0, 250
    )
    input_matrix = data.get("matrix", {}).get("input", {}).get("transferMatrix_mOhm")
    if input_matrix is not None:
        if len(input_matrix) != 3 or any(len(row) != 3 for row in input_matrix):
            raise ValueError("expected a 3×3 input copper matrix for U2/U3/J3.1")
        if any(
            not math.isclose(
                input_matrix[k][k], values["inputCopper_mOhm"][k], abs_tol=1e-5
            )
            for k in (0, 1)
        ):
            raise ValueError(
                "buck self-resistance does not agree with input copper matrix"
            )
        values["rawRailCopper_mOhm"] = valid_number(
            input_matrix[2][2], "J3.1 self resistance", 0, 250
        )
        values["rawTransferCopper_mOhm"] = tuple(
            valid_number(input_matrix[k][2], "J3.1 transfer resistance", 0, 250)
            for k in (0, 1)
        )
    else:
        values["rawRailCopper_mOhm"] = 0.0
        values["rawTransferCopper_mOhm"] = (0.0, 0.0)
    values["transferCopper_mOhm"] = valid_number(
        input_matrix[0][1]
        if input_matrix is not None
        else data.get("transferCopper_mOhm", 0),
        "transferCopper_mOhm",
        0,
        min(values["inputCopper_mOhm"]),
    )
    return values


def conduction(vin, vo, current, inductance_uH, high_mOhm, low_mOhm):
    duty = min(1.0, vo / vin)
    pp = vo * (1 - duty) / (2.5 * inductance_uH)
    rms2 = current**2 + pp**2 / 12
    fet = rms2 * (duty * high_mOhm + (1 - duty) * low_mOhm) / 1000
    return pp, rms2, fet


def residual_loss(rail, vin, current):
    """Residual EVM loss after subtracting nominal measured-path conduction."""
    vo = (5, 3.3)[rail]
    rows = []
    for v, efficiencies in zip((12, 17), EVM_EFFICIENCY[rail]):
        row = []
        for i, efficiency in enumerate(efficiencies, 1):
            _, rms2, fet = conduction(v, vo, i, 2.2, 90, 40)
            core_and_ac = 0.06 * min(i, 1)
            row.append(
                i * vo * (1 / efficiency - 1) - fet - rms2 * 0.0132 - core_and_ac
            )
        rows.append(row)
    # Bound below the range at 9 V. EVM point extraction is approximate.
    weight = (min(17, max(9, vin)) - 12) / 5
    losses = [0.0] + [a + weight * (b - a) for a, b in zip(*rows)]
    k = min(2, int(current))
    return max(0.0, losses[k] + (current - k) * (losses[k + 1] - losses[k]))


def solve(data, corner, pd_v, loads, raw_load=0.0, cable_mOhm=None):
    """Find the high-voltage, constant-output-current operating point and heat balance."""
    out_v = tuple(v * corner.referenceScale for v in data["outputV"])
    p_out = tuple(v * i for v, i in zip(out_v, loads))
    cable = corner.cable_mOhm if cable_mOhm is None else cable_mOhm
    branch_i = [p / pd_v / 0.9 for p in p_out]
    temperatures = [corner.ambient_C] * 5
    common = data["commonVBUS_mOhm"] / 1000
    inp = [r / 1000 for r in data["inputCopper_mOhm"]]
    out = [r / 1000 for r in data["outputCopper_mOhm"]]
    mutual_copper = data["transferCopper_mOhm"] / 1000
    raw_copper = data["rawRailCopper_mOhm"] / 1000
    raw_transfer = [r / 1000 for r in data["rawTransferCopper_mOhm"]]
    for iteration in range(1, 241):
        bus_i = sum(branch_i) + raw_load
        usb_i = bus_i + corner.auxiliary_A
        # The always-on CH224A/LDO/MCU and eFuse bias are upstream of the pass switch.
        at_connector = pd_v * corner.pdoScale - usb_i * cable / 1000
        efuse_in = at_connector - usb_i * common
        efuse_r = (
            corner.efuse_mOhm
            / 1000
            * (1 + corner.efuseTemperatureCoeff * max(0, temperatures[2] - 25))
        )
        vpd = efuse_in - bus_i * efuse_r
        vin = [
            vpd - r * i - mutual_copper * other - transfer * raw_load
            for r, i, other, transfer in zip(
                inp, branch_i, reversed(branch_i), raw_transfer
            )
        ]
        if min(vin) <= max(out_v):
            raise ArithmeticError("model is outside its defined buck headroom")
        ripple, coil, fet_losses, residuals, losses_ic = [], [], [], [], []
        for k, (v, vo, i) in enumerate(zip(vin, out_v, loads)):
            hot_r = 1 + corner.fetTemperatureCoeff * max(0, temperatures[k] - 25)
            pp, rms2, fet = conduction(
                v,
                vo,
                i,
                data["inductance_uH"][k] * corner.effectiveLScale,
                corner.fetHigh_mOhm * hot_r,
                corner.fetLow_mOhm * hot_r,
            )
            winding_r = (
                corner.inductor_mOhm / 1000 * (1 + 0.00393 * (temperatures[k + 3] - 25))
            )
            coil.append(rms2 * winding_r + 0.06 * min(i, 1) * corner.dynamicLossScale)
            residual = residual_loss(k, v, i) * corner.dynamicLossScale
            losses_ic.append(fet + residual + v * 17e-6)
            fet_losses.append(fet)
            residuals.append(residual)
            ripple.append(pp)
        pass_loss = bus_i**2 * efuse_r
        dissipated = [*losses_ic, pass_loss + efuse_in * 428e-6, *coil]
        copper_loss = usb_i**2 * common + sum(i**2 * r for i, r in zip(branch_i, inp))
        copper_loss += 2 * mutual_copper * math.prod(branch_i)
        raw_reference_drop = sum(i * r for i, r in zip(branch_i, raw_transfer))
        copper_loss += raw_load**2 * raw_copper + 2 * raw_load * raw_reference_drop
        copper_loss += sum(i**2 * r for i, r in zip(loads, out))
        # Use on-board input bias as a small distributed heat source.
        other_bias = efuse_in * max(0, corner.auxiliary_A - 428e-6)
        board_background = copper_loss + other_bias
        new_temperature = [
            corner.ambient_C
            + r * p
            + corner.thetaMutual_K_W * (sum(dissipated) - p + board_background)
            for r, p in zip(corner.thetaSelf_K_W, dissipated)
        ]
        new_branch_i = [
            (p + ic + l) / v for p, ic, l, v in zip(p_out, losses_ic, coil, vin)
        ]
        if (
            max(abs(a - b) for a, b in zip(branch_i, new_branch_i)) < 1e-8
            and max(abs(a - b) for a, b in zip(temperatures, new_temperature)) < 1e-5
        ):
            break
        branch_i = [(a + b) / 2 for a, b in zip(branch_i, new_branch_i)]
        temperatures = [(a + b) / 2 for a, b in zip(temperatures, new_temperature)]
    else:
        raise ArithmeticError("electrothermal iteration did not converge")
    j3_v = [v - i * r for v, i, r in zip(out_v, loads, out)]
    raw_j3 = vpd - raw_load * raw_copper - raw_reference_drop
    delivered = sum(v * i for v, i in zip(j3_v, loads)) + raw_j3 * raw_load
    source_power = pd_v * corner.pdoScale * usb_i
    cable_loss = usb_i**2 * cable / 1000
    efficiency = [
        p / (p + ic + l) if p > 0 else 0.0 for p, ic, l in zip(p_out, losses_ic, coil)
    ]
    return {
        "buckCurrent_A": list(loads),
        "rawLoad_A": raw_load,
        "usbDemand_A": usb_i,
        "efuseDemand_A": bus_i,
        "buckInputCurrent_A": branch_i,
        "connectorVBUS_V": at_connector,
        "busVPD_V": vpd,
        "rawOutputAtJ3_V": raw_j3,
        "buckInput_V": vin,
        "localOutput_V": out_v,
        "outputAtJ3_V": j3_v,
        "buckEfficiency_fraction": efficiency,
        "inductorPeak_A": [i + pp / 2 for i, pp in zip(loads, ripple)],
        "inductorRipplePP_A": ripple,
        "power_W": {
            "source": source_power,
            "delivered": delivered,
            "cable": cable_loss,
            "copper": copper_loss,
            "buck": losses_ic,
            "fetConduction": fet_losses,
            "estimatedBuckResidual": residuals,
            "inductor": coil,
            "efuse": dissipated[2],
            "otherBoardBias": other_bias,
            "balanceResidual": source_power
            - delivered
            - cable_loss
            - board_background
            - sum(dissipated),
        },
        "temperature_C": dict(zip(("U2", "U3", "U4", "L1", "L2"), temperatures)),
        "iterationCount": iteration,
    }


def maximum(upper, predicate):
    if predicate(upper):
        return upper
    if not predicate(0.0):
        return 0.0
    lower = 0.0
    for _ in range(30):
        middle = (lower + upper) / 2
        if predicate(middle):
            lower = middle
        else:
            upper = middle
    return lower


def evaluate(inputs, nominal=NOMINAL, hot=HOT):
    data = prepared(inputs)
    result = []
    for corner, cable in (
        (nominal, data["cableLoop_mOhm"]),
        (hot, data["hotCableLoop_mOhm"]),
    ):
        by_voltage = []
        trip = (
            3334
            / (data["efuseRilmOhm"] * (1 + corner.rilmTolerance))
            * corner.tripScale
        )
        for pd_v in PD_V:
            pdo = data["pdoCurrent_A"][str(pd_v)]
            source_limit = min(pdo, 3.0)

            def evaluate_load(loads, raw=0.0):
                try:
                    point = solve(data, corner, pd_v, loads, raw, cable)
                except ArithmeticError as error:
                    return {"withinLimits": False, "violations": [str(error)]}
                point["margins_A"] = {
                    "PDO": pdo - point["usbDemand_A"],
                    "J1": 3.0 - point["usbDemand_A"],
                    "U4": trip - point["efuseDemand_A"],
                }
                violations = [
                    name for name, margin in point["margins_A"].items() if margin < 0
                ]
                if any(
                    v < vo + 1.0
                    for v, vo in zip(point["buckInput_V"], point["localOutput_V"])
                ):
                    violations.append("buck headroom")
                if max(point["inductorPeak_A"]) > 3.6:
                    violations.append("buck peak current")
                for part, temp in point["temperature_C"].items():
                    if temp > (COIL_MAX_C if part.startswith("L") else TPS_TJ_MAX_C):
                        violations.append(f"{part} temperature")
                point["withinLimits"] = not violations
                point["violations"] = violations
                return point

            full = evaluate_load((RATED_BUCK_A, RATED_BUCK_A))
            equal = maximum(
                RATED_BUCK_A, lambda i: evaluate_load((i, i))["withinLimits"]
            )
            raw = (
                maximum(
                    source_limit,
                    lambda i: evaluate_load((RATED_BUCK_A, RATED_BUCK_A), i)[
                        "withinLimits"
                    ],
                )
                if full["withinLimits"]
                else 0.0
            )
            by_voltage.append(
                {
                    "pd_V": pd_v,
                    "pdo_A": pdo,
                    "availableContract": pdo > 0,
                    "fullLoad": full,
                    "maximumEqualLoad_A": equal,
                    "maximumEqualLoadPoint": evaluate_load((equal, equal))
                    if pdo
                    else None,
                    "rawRailMarginWithBoth3A_A": raw,
                    "rawRailMarginPoint": evaluate_load(
                        (RATED_BUCK_A, RATED_BUCK_A), raw
                    )
                    if raw > 0
                    else None,
                }
            )
        settings = asdict(corner)
        settings["cable_mOhm"] = cable
        result.append(
            {
                **settings,
                "efuseLimit_A": trip,
                "rails": by_voltage,
            }
        )
    return {
        "status": "modeled",
        "inputs": data,
        "thermalGeometryCrosscheck": thermal_geometry(inputs),
        "corners": result,
        "sources": SOURCE_DATA,
        "temperatureLimits_C": {"buckAndEFuse": TPS_TJ_MAX_C, "coil": COIL_MAX_C},
        "EVMReferenceEfficiencyApprox": EVM_EFFICIENCY,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    result = evaluate(json.loads(args.inputs.read_text(encoding="utf-8")))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
