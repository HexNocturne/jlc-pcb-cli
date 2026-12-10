"""Compare native netlists independently of editor session IDs."""

import hashlib
import json


def circuit_signature(export):
    """Stable across independent exports; includes all footprints, values, pins and nets."""
    parts = {}
    for component in export["components"].values():
        p = component["props"]
        ref = p["Designator"]
        if not ref or ref in parts:
            raise ValueError("absent or duplicate designator")
        pins = {}
        for pin in component["pinInfoMap"].values():
            num = str(pin["number"])
            item = [pin["net"], pin["name"]]
            if num in pins and pins[num] != item:
                raise ValueError(f"conflicting pin {ref}.{num}")
            pins[num] = item
        parts[ref] = [p["Value"], p["Footprint"], pins]
    return hashlib.sha256(
        json.dumps(
            parts, sort_keys=True, ensure_ascii=True, separators=(",", ":")
        ).encode("ascii")
    ).hexdigest()
