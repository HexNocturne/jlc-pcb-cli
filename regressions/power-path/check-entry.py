"""Exercise rejected topologies and incomplete input through the public charge regression CLI."""

import argparse
import copy
import json
import subprocess
import sys
from pathlib import Path

p = argparse.ArgumentParser(description=__doc__)
p.add_argument("--netlist", type=Path, required=True)
p.add_argument("--waveform", type=Path, required=True)
p.add_argument("--out", type=Path, required=True)
args = p.parse_args()
source = json.loads(args.netlist.read_text())
results = []
for name, ref, pin, net in (
    ("lamp-on-battery", "R10", "1", "VBAT"),
    ("missing-second-cc", "R2", "1", ""),
    ("reversed-pmos", "Q1", "3", "VSYS"),
    ("wrong-charger-suffix", "U1", "", "MCP73831T-2ATI/OT"),
    ("missing-led-column", "", "", ""),
):
    directory = args.out / name
    directory.mkdir(exist_ok=True, parents=True)
    altered = copy.deepcopy(source)
    wave = args.waveform
    if ref:
        component = next(
            c for c in altered["components"].values() if c["props"]["Designator"] == ref
        )
        if pin:
            component["pinInfoMap"][pin]["net"] = net
        else:
            component["props"]["Value"] = net
        expected = 1
    else:
        wave = directory / "broken.csv"
        wave.write_text(args.waveform.read_text().replace("LED_A", "missing"))
        expected = 2
    netlist_path = directory / "injected-netlist.json"
    netlist_path.write_text(json.dumps(altered))
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("charge.py")),
            "--netlist",
            str(netlist_path),
            "--waveform",
            str(wave),
            "--out",
            str(directory),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    body = json.loads((directory / "results.json").read_text())
    status = "topology-failed" if expected == 1 else "incomplete"
    if result.returncode != expected or body["status"] != status:
        raise RuntimeError(f"{name} unexpectedly returned {result.returncode}: {body}")
    if ref:
        key = f"{ref}.{pin}" if pin else ref
        if not any(f["where"] == key for f in body["netlistFindings"]):
            raise RuntimeError(f"{name} did not identify {key}")
    results.append({"case": name, "exit": result.returncode, "status": body["status"]})
(args.out / "negative-entry-results.json").write_text(
    json.dumps(results, indent=2) + "\n"
)
print(f"{len(results)} public CLI rejection tests passed")
