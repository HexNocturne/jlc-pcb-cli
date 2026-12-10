"""Exercise native project acquisition, reusable simulation benches and failure reporting."""

import argparse
import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SIMULATE = HERE.parents[1] / "scripts" / "simulate-project.py"


def run(args, config, source, out, expected=0):
    cmd = [
        sys.executable,
        str(SIMULATE),
        "--config",
        str(config),
        *source,
        "--out",
        str(out),
    ]
    for engine in ("ngspice", "libngspice"):
        if value := getattr(args, engine):
            cmd.extend(("--" + engine, value))
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=1200)
    (out.parent / f"{out.name}.log").write_text(result.stdout + result.stderr)
    if result.returncode != expected:
        raise ValueError(
            f"{out.name}: exit {result.returncode}, expected {expected}\n{result.stderr[-2500:]}"
        )
    print(f"{out.name}: exit {expected}", flush=True)
    return result


def board(args, name, archive, fixture, config):
    provided = getattr(args, f"{name}_project")
    dest = args.out / name
    if provided:
        run(
            args,
            config,
            ["--project", str(provided.resolve()), "--cli", args.cli],
            dest,
        )
    else:
        with tempfile.TemporaryDirectory(prefix=f"jlc-regression-{name}-") as tmp:
            with zipfile.ZipFile(archive) as files:
                files.extractall(tmp)
            source = ["--project", str(Path(tmp) / fixture), "--cli", args.cli]
            run(args, config, source, dest)
    return dest / "native"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--pdu-project", type=Path)
    parser.add_argument("--battery-project", type=Path)
    engine = parser.add_mutually_exclusive_group()
    engine.add_argument("--ngspice")
    engine.add_argument("--libngspice")
    args = parser.parse_args()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    pdu = board(
        args,
        "pdu",
        HERE.parent / "dual-buck" / "rev-b.zip",
        "hardware/PDU.eprj3",
        HERE / "dual-regulator.json",
    )
    battery = board(
        args,
        "battery",
        HERE / "battery-board.zip",
        "hardware/Breather.eprj3",
        HERE / "battery-power-path.json",
    )
    alternate = HERE / "alternate-diode-or.json"
    source = ["--native", str(battery)]
    run(args, alternate, source, args.out / "alternate")
    pdu_report, battery_report, alternate_report = [
        json.loads((args.out / name / "simulation.json").read_text())
        for name in ("pdu", "battery", "alternate")
    ]
    for report in (pdu_report, battery_report):
        evidence = report["evidence"]
        if evidence["ercCount"] or evidence["drcCount"] or not report["copper"]:
            raise ValueError(
                f"{report['config']}: revision or native copper evidence changed"
            )
    pdu_decks = {c["kind"] for c in pdu_report["cases"].values()}
    if (
        pdu_decks != {"sequence", "load-step", "thermal"}
        or len(pdu_report["cases"]) != 10
    ):
        raise ValueError("PDU case coverage changed")
    if len(battery_report["cases"]) != 2 or any(
        c["kind"] != "charge-switch" for c in battery_report["cases"].values()
    ):
        raise ValueError("Battery case coverage changed")
    if battery_report["evidence"] != alternate_report["evidence"]:
        raise ValueError("Configuration-only test did not use identical native input")
    original = (
        args.out / "battery" / "usb_removal_and_return" / "bench.cir"
    ).read_text()
    variant = (args.out / "alternate" / "diode_or_handoff" / "bench.cir").read_text()
    if "MBATT " not in original or "DBAT " not in variant or "MBATT " in variant:
        raise ValueError(
            "Configuration-only test did not change the simulated topology"
        )

    spec = json.loads(alternate.read_text())
    bad_limit = args.out / "expected-failure.json"
    spec["cases"][0]["checks"][0]["min"] = 4.5
    bad_limit.write_text(json.dumps(spec))
    run(args, bad_limit, source, args.out / "limit_failure", expected=1)
    failure = json.loads((args.out / "limit_failure" / "simulation.json").read_text())
    if [
        n
        for case in failure["cases"].values()
        for n, r in case["checks"].items()
        if r["status"] == "failed"
    ] != ["battery_diode_output_floor"]:
        raise ValueError("Expected exactly the injected limit violation")
    spec["ports"]["load"]["pin"] = "999"
    bad_pin = args.out / "invalid-pin.json"
    bad_pin.write_text(json.dumps(spec))
    result = run(args, bad_pin, source, args.out / "pin_failure", expected=2)
    if "native terminal U2.999" not in result.stderr:
        raise ValueError("Incorrect native pin was not identified")
    summary = {
        "status": "passed",
        "captures": [str(pdu), str(battery)],
        "passedCases": sum(
            len(r["cases"]) for r in (pdu_report, battery_report, alternate_report)
        ),
        "configurationOnlyTopologyChange": True,
        "expectedLimitFailure": True,
        "rejectedWrongNativePin": True,
    }
    (args.out / "results.json").write_text(json.dumps(summary, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
