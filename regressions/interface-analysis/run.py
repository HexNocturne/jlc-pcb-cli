"""Reacquire both pinned PCB revisions. Compare numerical outputs, not cached pass flags."""

import argparse
import json
import math
import os
import runpy
import subprocess
import sys
import tempfile
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCRIPTS = ROOT.parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
entry = SCRIPTS / "check-interface.py"
api = runpy.run_path(str(entry))
read = api["read"]
require = api["require"]
A = "aa43151378118802ef1cab260fd08ebad878b94b"
B = "4dfaa2c61eedb0bb61af9c30ced1156ca017be52"
REPO = Path(
    os.getenv("JLC_INTERFACE_REPO", ROOT.parents[2] / "stm32h7-eth-daq")
).resolve()


def blob(commit, name):
    return subprocess.check_output(
        ["git", "-C", str(REPO), "cat-file", "blob", commit + ":" + name]
    )


def compare(actual, expected, path=""):
    if isinstance(expected, dict):
        for k, v in expected.items():
            compare(actual[k], v, path + "/" + k)
    elif isinstance(expected, list):
        require(len(expected) == len(actual), path + " count")
        for i, (a, b) in enumerate(zip(actual, expected)):
            compare(a, b, path + "/" + str(i))
    elif type(expected) in (float, int):
        require(
            type(actual) in (float, int)
            and math.isclose(actual, expected, rel_tol=1e-6, abs_tol=1e-7),
            f"{path}: {actual} != {expected}",
        )
    else:
        require(actual == expected, f"{path}: {actual} != {expected}")


def verify(rev, report):
    old = json.loads(
        blob(B, "verification/" + ("rev-a-" if rev == "a" else "") + "engineering.json")
    )
    timing = report["timing"]
    for c in timing["clocks"].values():
        xo, branch = c["legs"]
        c.update(xo=xo, branch=branch)
    for rows in old["timing"]["margin"].values():
        for row in rows.values():
            row["passed"] = row.pop("positive")
    compare(timing, old["timing"], "timing")
    compare(report["differential"]["pairs"], old["mdi"], "pairs")
    compare(report["returns"]["spanMm"], old["groundSpanMm"], "span")
    for via in old["transitions"]:
        via["nearestReturn"] = via.pop("nearestGnd")
        via.pop("withinBudget")
    compare(report["returns"]["transitions"], old["transitions"], "return")
    base = old["adc"]
    base["typicalErrorMv"] = base.pop("typ20LsbMv")
    base.pop("withinSourceLimit")
    compare(report["adc"], base, "adc")
    require(report["drcCount"] == 0 and report["dfm"] == "passed", "DRC or DFM")
    issues = report["issues"]
    if rev == "a":
        require(
            report["status"] == "failed" and len(issues) == 6,
            "Rev A regression escaped",
        )
        require(
            {
                (i["pair"], i["corner"], i["cut"])
                for i in issues
                if i["analysis"] == "differential"
            }
            == {(n, "tight", "closestParallel") for n in ("TX", "RX")},
            "Rev A impedance",
        )
        require(
            {i["net"]: i["violations"] for i in issues if i["analysis"] == "returns"}
            == {
                "TXD1": ["maxDistanceMm"],
                "RXD1": ["maxDistanceMm"],
                "TXEN": ["maxGapMm"],
            },
            "Rev A return routing",
        )
        require(
            [i["violations"] for i in issues if i["analysis"] == "adc"]
            == [["maxSourceOhms", "maxRecurringLsb"]],
            "Rev A ADC",
        )
    else:
        require(
            report["status"] == "passed" and not issues, "Rev B required conditions"
        )
    diag = report["diagnostics"]
    require(
        {(i["scenario"], i["net"]) for i in diag if i["analysis"] == "timing"}
        == {("Y", "RXD0"), ("Y", "RXD1")},
        "Unexpected silicon hold result",
    )
    require(
        {i["corner"] for i in diag if i["analysis"] == "differential"}
        == {"stressLow", "stressHigh"},
        "Stress limits went missing",
    )
    return {
        "status": report["status"],
        "issueCount": len(issues),
        "diagnostics": len(diag),
        "verifiedVias": report["verifiedVias"],
        "configSha256": report["configSha256"],
    }


def reject(fn, reason):
    try:
        fn()
    except ValueError as error:
        require(reason in str(error), str(error))
    else:
        raise RuntimeError("Expected rejection: " + reason)


def mutations(out):
    capture = out / "b/native"
    spec = read(ROOT / "rev-b.json")
    reject(lambda: api["bind"](read(ROOT / "rev-a.json"), capture), "MPN or value")
    wrong = deepcopy(spec)
    wrong["parts"]["U2"]["pins"]["7"] = "RXD0"
    reject(lambda: api["bind"](wrong, capture), "U2.7")
    reject(
        lambda: api["captured_target"](
            read(capture / "acquisition.json"), {"pcbUuid": "wrong"}
        ),
        "No PCB",
    )
    extra = deepcopy(spec)
    extra["routes"]["nets"]["ADC_IN"]["pins"].append("U2.7")
    reject(lambda: api["bind"](extra, capture), "extra load")
    with tempfile.TemporaryDirectory() as tmp:
        stale = Path(tmp)
        for p in capture.iterdir():
            (stale / p.name).write_bytes(p.read_bytes())
        with (stale / "board.zip").open("ab") as f:
            f.write(b"stale")
        reject(lambda: api["analyze"](spec, stale), "Native input changed")
    swapped = deepcopy(spec["adc"])
    swapped["series"].reverse()
    reject(lambda: api["adc"](swapped, spec["parts"]), "topology")
    overspeed = dict(spec["adc"], rate=1e6)
    reject(lambda: api["adc"](overspeed, spec["parts"]), "conversion budget")
    alternate = deepcopy(spec)
    del alternate["returns"], alternate["differential"]
    alternate["timing"]["frequencyMHz"] = 25
    alternate["timing"]["scenarios"]["Y"]["required"] = True
    alternate["timing"]["limits"]["minHoldNs"] = 0.6
    alternate["adc"].update(bits=12, samples=1)
    alternate["adc"]["limits"]["maxSourceOhms"] = 80
    r = api["analyze"](alternate, capture)
    compare(r["timing"]["periodMinNs"], 40 / 1.00005)
    compare(r["adc"]["lsbUv"], 3.3e6 / 4096)
    compare(r["adc"]["avgProxyUv"], r["adc"]["whiteProxyUv"])
    require(
        {(i["scenario"], i["net"]) for i in r["issues"] if i["analysis"] == "timing"}
        == {("V", "RXD0"), ("Y", "RXD0"), ("Y", "RXD1"), ("Y", "CRS_DV")},
        "Hold limits ignored",
    )
    require(r["adc"]["violations"] == ["maxSourceOhms"], "ADC limits ignored")
    api["write_json"](out / "alternate.json", r)

    signal = deepcopy(spec)
    del signal["timing"], signal["adc"]
    signal["returns"]["limits"].update(maxInductiveMv=1, maxReflectionPercent=0.1)
    signal["differential"]["corners"]["stressHigh"]["required"] = True
    si = api["analyze"](signal, capture)
    require(
        all(
            row["violations"] == ["maxInductiveMv", "maxReflectionPercent"]
            for row in si["returns"]["transitions"]
        ),
        "Return thresholds ignored",
    )
    require(
        {
            (i["corner"], i["pair"])
            for i in si["issues"]
            if i["analysis"] == "differential"
        }
        == {("stressHigh", "TX"), ("stressHigh", "RX")},
        "Required process corners ignored",
    )
    api["write_json"](out / "alternate-si.json", si)
    bad = deepcopy(signal)
    bad["returns"]["referenceLayers"] = [15, 17]
    reject(lambda: api["analyze"](bad, capture), "inner references")

    # A one-leg clock on renamed pins with no series termination. No implicit TX/RX naming.
    def line(a, b):
        return {"layer": 1, "a": a, "b": b}

    def net(a, b, length):
        return {"pins": [a, b], "segments": [line([0, 0], [length, 0])], "vias": []}

    rows = {
        "strobeA": net("O.out", "X.clk", 5),
        "strobeB": net("O.out", "Z.clk", 9),
        "bit": net("X.out", "Z.in", 10),
    }
    pads = {
        "O.out": ((0, 0), 1),
        "X.clk": ((5, 0), 1),
        "Z.clk": ((9, 0), 1),
        "X.out": ((0, 0), 1),
        "Z.in": ((10, 0), 1),
    }
    c = {
        "model": "common-clock",
        "frequencyMHz": 100,
        "oscillatorPpm": 0,
        "uncertaintyNs": 0.1,
        "psPerMm": [10, 10],
        "viaPs": [0, 0],
        "clocks": {k: [[k, *rows[k]["pins"]]] for k in ("strobeA", "strobeB")},
        "paths": {
            "bit": {
                "pins": rows["bit"]["pins"],
                "launchClock": "strobeA",
                "captureClock": "strobeB",
                "launch": "out",
                "capture": "in",
            }
        },
        "scenarios": {
            "fast": {
                "required": True,
                "launchNs": {"out": [1, 2]},
                "setupHoldNs": {"in": [0.4, 0.25]},
            }
        },
        "limits": {"minSetupNs": 0, "minHoldNs": 0},
    }
    compare(
        api["timing"](rows, pads, c)["margin"]["fast"]["bit"],
        {"setupNs": 7.44, "holdNs": 0.71, "passed": True},
    )
    rows["bit"]["segments"].append(line([0, 0], [10, 0]))
    reject(lambda: api["timing"](rows, pads, c), "non-tree")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    require(
        REPO.is_dir(),
        "Set JLC_INTERFACE_REPO to the local stm32h7-eth-daq repository with both revisions",
    )
    args.out.mkdir(parents=True, exist_ok=False)
    results = {}
    for rev, commit, expected in [("a", A, 1), ("b", B, 0)]:
        with tempfile.TemporaryDirectory(prefix="interface-") as temp:
            for name in [
                "EtherDAQ.eprj3",
                "pcb/EtherDAQ.epcb2",
                "sch/Control/Control.ecfg",
                "sch/Control/Control.esch2",
            ]:
                p = Path(temp) / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(blob(commit, "eda/" + name))
            dest = args.out / rev
            proc = subprocess.run(
                [
                    sys.executable,
                    str(entry),
                    "--project",
                    str(Path(temp) / "EtherDAQ.eprj3"),
                    "--cli",
                    args.cli,
                    "--spec",
                    str(ROOT / f"rev-{rev}.json"),
                    "--out",
                    str(dest),
                ],
                check=False,
            )
            require(proc.returncode == expected, f"Rev {rev} exit {proc.returncode}")
            results[rev] = dict(
                commit=commit, **verify(rev, read(dest / "report.json"))
            )
    mutations(args.out)
    api["write_json"](args.out / "results.json", results)
    print(
        "Compared both native revisions with published timing, field, return and ADC results. Negative and alternate cases passed.",
        results,
    )


if __name__ == "__main__":
    main()
