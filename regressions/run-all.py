"""Run the installed EDA and CAM regression suites in isolated project copies."""

import argparse
import json
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--ngspice")
    parser.add_argument("--libngspice")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    folder = args.out.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    checks = [
        ("net-constraints", root / "net-constraints.py", []),
        (
            "schematic-pages",
            root / "project-simulation/pages.py",
            ["--out", str(folder / "schematic-pages")],
        ),
        ("production", root / "production/run.py", ["--out", str(folder / "cam")]),
        (
            "via-drills",
            root / "production/via-drills.py",
            ["--out", str(folder / "via-drills")],
        ),
        ("layout-assembly", root / "layout/run.py", ["--out", str(folder / "layout")]),
        ("silkscreen", root / "silkscreen/run.py", ["--out", str(folder / "silkscreen")]),
        (
            "silkscreen-repair",
            root / "silkscreen/repair.py",
            ["--out", str(folder / "silkscreen-repair")],
        ),
        (
            "assembly-silkscreen",
            root / "silkscreen/assembly.py",
            ["--out", str(folder / "assembly-silkscreen")],
        ),
        ("integrity", root / "integrity/run.py", ["--out", str(folder / "integrity")]),
        (
            "plane-power",
            root / "plane-power/run.py",
            ["--out", str(folder / "plane-power")],
        ),
        (
            "plane-repair",
            root / "plane-repair/run.py",
            ["--out", str(folder / "plane-repair")],
        ),
        (
            "plane-rollback",
            root / "plane-repair/transaction-test.py",
            ["--out", str(folder / "plane-rollback")],
        ),
        ("simulation", root / "simulation/check-rc.py", []),
    ]
    for flag in ("ngspice", "libngspice"):
        if getattr(args, flag):
            checks[-1][2].extend(["--" + flag, getattr(args, flag)])
    power_path_args = ["--out", str(folder / "power-path")]
    for engine in ("ngspice", "libngspice"):
        if getattr(args, engine):
            power_path_args.extend(["--" + engine, getattr(args, engine)])
    checks.append(("power-path", root / "power-path/run.py", power_path_args))
    checks.append(
        (
            "project-simulation",
            root / "project-simulation/run.py",
            ["--out", str(folder / "project-simulation"), *power_path_args[2:]],
        )
    )
    checks.append(
        (
            "multi-board-simulation",
            root / "project-simulation/multi-board.py",
            ["--out", str(folder / "multi-board-simulation"), *power_path_args[2:]],
        )
    )
    checks.append(
        ("dual-buck", root / "dual-buck/run.py", ["--out", str(folder / "dual-buck")])
    )
    checks.append(
        (
            "dual-buck-rev-b",
            root / "dual-buck/rev-b.py",
            [
                "--a-native",
                str(folder / "dual-buck/native"),
                "--a-copper",
                str(folder / "dual-buck/copper.json"),
                "--out",
                str(folder / "dual-buck-rev-b"),
            ],
        )
    )
    checks.extend(
        [
            ("buck-layout-model", root / "buck-layout/model.py", []),
            ("slot-model", root / "production/slot-model.py", []),
            ("route-groups-model", root / "route-groups.py", []),
            ("circuit-intent-model", root / "circuit-intent-model.py", []),
            ("smt-stock-model", root / "smt-stock-model.py", []),
            ("impedance-model", root / "impedance-model.py", []),
            ("plane-mesh-model", root / "plane-power/mesh-tests.py", []),
            ("bottleneck-model", root / "plane-power/bottleneck-tests.py", []),
            ("plane-options-model", root / "plane-repair/option-tests.py", []),
            ("power-model", root / "integrity/power-tests.py", []),
        ]
    )
    checks.append(
        (
            "interface-analysis",
            root / "interface-analysis/run.py",
            ["--out", str(folder / "interface-analysis")],
        )
    )
    checks.append(("channel-matrix-model", root / "channel-matrix.py", []))
    checks.append(("release-model", root / "release.py", []))
    for name in ("sweep-history", "probe-history", "via-silk", "paste-windows"):
        checks.append((name + "-model", root / (name + ".py"), []))
    results = {}
    for name, script, extra in checks:
        with (folder / (name + ".log")).open("w", encoding="utf-8") as log:
            result = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    *([] if name.endswith("-model") else ["--cli", args.cli]),
                    *extra,
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=folder,
                check=False,
            )
        results[name] = {"exitCode": result.returncode, "log": name + ".log"}
        print(f"{name}  {result.returncode}", flush=True)
        (folder / "results.json").write_text(
            json.dumps(results, indent=2), encoding="utf-8"
        )
    return int(any(row["exitCode"] for row in results.values()))


if __name__ == "__main__":
    sys.exit(main())
