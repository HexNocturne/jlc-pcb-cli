"""Acquire the native circuit and copper used by the multi-rail regression."""

import argparse
import runpy
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parents[1]
SCRIPTS = SKILL / "scripts"
NETS = ["VBUS", "VPD", "VOUT5", "VOUT3V3", "GND", "SW5", "SW3V3"]
native = runpy.run_path(str(SCRIPTS / "simulation_native.py"))
write_json, sha = native["write_json"], native["sha"]


def acquire(cli_path, project, dest):
    native["acquire"](cli_path, project, dest, NETS)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cli", required=True)
    p.add_argument("--project", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    acquire(a.cli, a.project.resolve(), a.out.resolve())


if __name__ == "__main__":
    main()
