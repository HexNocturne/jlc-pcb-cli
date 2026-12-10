"""Exercise the PDU power-budget thresholds and reject inconsistent inputs."""

import argparse
import copy
import json
import math
from pathlib import Path

from budget import evaluate


def check(model_input):
    report = evaluate(model_input)
    nominal, conservative = report["corners"]
    for case in report["corners"]:
        for row in case["rails"]:
            full = row["fullLoad"]
            if "power_W" not in full:
                raise AssertionError(full)
            assert abs(full["power_W"]["balanceResidual"]) < 1e-5
            assert row["maximumEqualLoad_A"] <= 3.0
            if row["availableContract"]:
                assert row["maximumEqualLoadPoint"]["withinLimits"]
            if row["rawRailMarginPoint"]:
                raw = row["rawRailMarginPoint"]
                assert raw["withinLimits"]
                assert abs(raw["power_W"]["balanceResidual"]) < 1e-5
                if report["inputs"]["rawRailCopper_mOhm"] > 0:
                    assert raw["rawOutputAtJ3_V"] < raw["busVPD_V"]
            for actual, local, ohm in zip(
                full["outputAtJ3_V"],
                full["localOutput_V"],
                model_input["outputCopper_mOhm"],
            ):
                assert math.isclose(local - actual, 3 * ohm / 1000, abs_tol=1e-9)
    assert nominal["efuseLimit_A"] > conservative["efuseLimit_A"]
    assert all(
        n["maximumEqualLoad_A"] >= c["maximumEqualLoad_A"]
        for n, c in zip(nominal["rails"], conservative["rails"])
    )
    for i, row in enumerate(nominal["rails"][:-1]):
        assert (
            row["fullLoad"]["usbDemand_A"]
            > nominal["rails"][i + 1]["fullLoad"]["usbDemand_A"]
        )
    assert not nominal["rails"][0]["fullLoad"]["withinLimits"]
    assert nominal["rails"][0]["rawRailMarginWithBoth3A_A"] == 0

    missing = copy.deepcopy(model_input)
    missing["pdoCurrent_A"] = {str(v): 3 for v in (9, 15)} | {"12": 0}
    for corner in evaluate(missing)["corners"]:
        row = corner["rails"][1]
        assert row["pd_V"] == 12 and not row["availableContract"]
        assert row["maximumEqualLoad_A"] == 0 and row["rawRailMarginWithBoth3A_A"] == 0
        assert row["maximumEqualLoadPoint"] is None
    copper_fault = copy.deepcopy(model_input)
    copper_fault["outputCopper_mOhm"][0] = -1
    try:
        evaluate(copper_fault)
    except ValueError as error:
        assert "outputCopper_mOhm" in str(error)
    else:
        raise AssertionError("negative copper resistance accepted")
    if "matrix" in model_input:
        copper_conflict = copy.deepcopy(model_input)
        copper_conflict["matrix"]["input"]["transferMatrix_mOhm"][0][0] += 1
        try:
            evaluate(copper_conflict)
        except ValueError as error:
            assert "self-resistance" in str(error)
        else:
            raise AssertionError("mismatched extracted copper fields accepted")

    weak = copy.deepcopy(model_input)
    weak["pdoCurrent_A"] = {str(v): 0.5 for v in (9, 12, 15)}
    for corner in evaluate(weak)["corners"]:
        assert all("PDO" in r["fullLoad"]["violations"] for r in corner["rails"])
        for row in corner["rails"]:
            assert row["maximumEqualLoad_A"] < 1
    return {
        "status": "passed",
        "checks": [
            "energy conservation and PCB loss aggregation across all six cases",
            "eFuse tolerance lowers the trip threshold",
            "nominal 9 V cannot sustain 3 A + 3 A",
            "missing 12 V PDO remains unavailable",
            "weak adapter does not inherit connector current limit",
            "negative trace resistance is rejected",
            *(
                ["extracted matrix and branch fields must agree"]
                if "matrix" in model_input
                else []
            ),
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, required=True)
    args = parser.parse_args()
    print(
        json.dumps(check(json.loads(args.inputs.read_text(encoding="utf-8"))), indent=2)
    )


if __name__ == "__main__":
    main()
