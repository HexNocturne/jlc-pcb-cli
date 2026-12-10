"""Fault injection and analytic sanity check of the dual-buck PWM model."""

import argparse
import copy
import json
from pathlib import Path

from transient import NOMINAL, pwm_case, read_inputs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("netlist", "layout", "copper"):
        parser.add_argument("--" + name, type=Path, required=True)
    a = parser.parse_args()
    native, geometry, copper = (
        json.loads(getattr(a, name).read_text())
        for name in ("netlist", "layout", "copper")
    )
    rails, copper_r, _ = read_inputs(native, geometry, copper)
    data = pwm_case(rails, copper_r, 12, (3, 3), "both", 0.5, NOMINAL)
    assert data["belowSourceLimit"], data
    for result, rail in zip(data["rails"], rails):
        ideal = rail.volts * (1 - rail.volts / 12) / (rail.inductance * 2.5e6)
        assert abs(result["loadedInductorRipple_App"] - ideal) < 0.13, (
            result["loadedInductorRipple_App"],
            ideal,
        )
        # An intentionally conservative 5% terminal criterion flags the sample board.
        assert result["worstTerminalDeviation_mV"] > 0
        assert result["loadedProbeRange_V"][1] > result["loadRiseMin_V"]
        assert result["loadReleaseMax_V"] > result["loadedProbeRange_V"][1]

    wrong_feedback = copy.deepcopy(native)
    u2 = next(
        c
        for c in wrong_feedback["components"].values()
        if c["props"]["Designator"] == "U2"
    )
    next(p for p in u2["pinInfoMap"].values() if str(p["number"]) == "5")["net"] = (
        "FB3V3"
    )
    bad_layout = copy.deepcopy(geometry)
    bad_layout["cells"][1]["bulkCap"] = "C15"
    bad_copper = dict(copper, outputCopper_mOhm=[-5, 0])
    for data, copper_geometry, copper_resistance in [
        (wrong_feedback, geometry, copper),
        (native, bad_layout, copper),
        (native, geometry, bad_copper),
    ]:
        try:
            read_inputs(data, copper_geometry, copper_resistance)
        except ValueError:
            pass
        else:
            raise AssertionError("accepted inconsistent PWM model inputs")
    print(
        "CCM analytical ripple, output step response, and three invalid-input controls passed"
    )


if __name__ == "__main__":
    main()
