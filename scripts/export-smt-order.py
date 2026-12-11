"""Build upload-format SMT BOM/CPL from a verified native assembly export."""

import argparse
from collections import defaultdict
import csv
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import runpy
import sys

HERE = Path(__file__).resolve().parent
read_rows = runpy.run_path(str(HERE / "assembly-preflight.py"))["rows"]
backfill = runpy.run_path(str(HERE / "backfill-smt.py"))
POSITION = ("Mid X", "Mid Y", "Ref X", "Ref Y", "Pad X", "Pad Y")
CPL_HEADER = ("Designator", "Footprint", *POSITION, "Layer", "Rotation", "Comment")
BOM_HEADER = (
    "Comment",
    "Designator",
    "Footprint",
    "Quantity",
    "嘉立创元件编号",
)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def table_index(rows, multiple):
    index = {}
    for row in rows:
        designators = row["Designator"].split(",") if multiple else [row["Designator"]]
        if multiple and int(row["Quantity"]) != len(designators):
            raise ValueError(f"Wrong native BOM quantity: {row['Designator']}")
        for text in designators:
            ref = text.strip()
            if not ref or ref.upper() in index:
                raise ValueError(f"Empty or duplicate native reference {ref!r}")
            index[ref.upper()] = row
    return index


def number(value, remove_mm=False):
    normalized = value.strip()
    if remove_mm:
        normalized = normalized.removesuffix("mm").strip()
    if not Decimal(normalized).is_finite():
        raise ValueError(f"Invalid native placement number {value!r}")
    return normalized


def write_csv(path, columns, rows):
    with path.open("x", encoding="utf-8-sig", newline="") as handle:
        w = csv.writer(handle, lineterminator="\n")
        w.writerow(columns)
        w.writerows(rows)


def compile_order(native, items, out):
    items = {ref.upper(): item for ref, item in items.items()}
    fields = backfill["changes"](items)
    assembly = json.loads((native / "assembly.json").read_text())
    if assembly.get("passed") is not True:
        raise ValueError("Native assembly preflight did not pass")
    for name in ("BOM.tsv", "CPL.tsv"):
        if sha(native / name) != assembly["sha256"].get(name):
            raise ValueError(f"Native input hash mismatch: {name}")
    bom = table_index(
        read_rows(
            (native / "BOM.tsv").read_bytes(),
            (
                "Designator",
                "Quantity",
                "Value",
                "Footprint",
                "Manufacturer Part",
                "Supplier Part",
                "Manufacturer",
            ),
        ),
        multiple=True,
    )
    cpl = table_index(
        read_rows((native / "CPL.tsv").read_bytes(), CPL_HEADER), multiple=False
    )
    placement_mount = {
        ref.upper(): kind
        for kind, refs in assembly["placementMount"].items()
        for ref in refs
    }
    active = {ref for ref, row in items.items() if row["mount"] != "dnp"}
    if (
        set(cpl) - items.keys()
        or active - bom.keys()
        or active - cpl.keys()
        or set(placement_mount) != set(cpl)
    ):
        raise ValueError("Selection and native BOM/CPL mount coverage differ")

    mismatches = []
    for ref in sorted(active):
        item = items[ref]
        expected = {
            "BOM Value": item["boardValue"],
            "BOM Footprint": item["boardFootprint"],
            "CPL Footprint": item["boardFootprint"],
            "Mount": item["mount"],
            "Manufacturer Part": fields.get(ref, {}).get("Manufacturer Part", ""),
            "Supplier Part": fields.get(ref, {}).get("Supplier Part", ""),
        }
        actual = {
            "BOM Value": bom[ref]["Value"],
            "BOM Footprint": bom[ref]["Footprint"],
            "CPL Footprint": cpl[ref]["Footprint"],
            "Mount": placement_mount[ref],
            "Manufacturer Part": bom[ref]["Manufacturer Part"].strip(),
            "Supplier Part": bom[ref]["Supplier Part"].strip(),
        }
        if ref in fields:
            expected["Manufacturer"] = fields[ref]["Manufacturer"]
            actual["Manufacturer"] = bom[ref]["Manufacturer"].strip()
        for field, value in expected.items():
            if actual[field] != value:
                mismatches.append(
                    f"{ref} {field}: native {actual[field]!r}, selection {value!r}"
                )
    if mismatches:
        raise ValueError(
            "Native assembly attributes differ from selection:\n  "
            + "\n  ".join(mismatches)
        )

    bom_groups, positions, separate = defaultdict(list), {}, []
    for ref, item in items.items():
        kind = item["mount"]
        mpn, code, footprint = (
            item.get("mpn") or "",
            item.get("code") or "",
            item["boardFootprint"],
        )
        if kind == "smd":
            place = cpl[ref]
            bom_groups[(mpn, footprint, code)].append(ref)
            coordinates = [
                number(place[k], True) if place[k].strip() else "" for k in POSITION
            ]
            side = place["Layer"]
            if side not in ("T", "B") or not all(coordinates[:2]):
                raise ValueError(f"{ref}: missing placement center or side")
            positions[ref] = (
                ref,
                footprint,
                *coordinates,
                side,
                number(place["Rotation"]),
                mpn,
            )
        else:
            separate.append((ref, kind, mpn, code, footprint, item.get("note", "")))

    if not positions:
        raise ValueError("No references were selected for SMT")

    out.mkdir(parents=True, exist_ok=False)
    groups = [
        (mpn, ",".join(sorted(refs)), fp, len(refs), code)
        for (mpn, fp, code), refs in bom_groups.items()
    ]
    write_csv(out / "BOM.csv", BOM_HEADER, groups)
    write_csv(
        out / "CPL.csv", CPL_HEADER, [positions[ref] for ref in sorted(positions)]
    )
    write_csv(
        out / "separate-process.csv",
        ("Designator", "Mount", "MPN", "嘉立创元件编号", "Footprint", "Notes"),
        sorted(separate),
    )

    # Read the finished UTF-8 CSV files back through a fresh parser.
    sent_bom = table_index(read_rows((out / "BOM.csv").read_bytes(), BOM_HEADER), True)
    sent_cpl = table_index(read_rows((out / "CPL.csv").read_bytes(), CPL_HEADER), False)
    if set(sent_bom) != positions.keys() or sent_bom.keys() != sent_cpl.keys():
        raise ValueError("SMT BOM and CPL references differ after encoding")
    for ref in sent_bom:
        if (
            sent_bom[ref]["嘉立创元件编号"] != fields[ref]["Supplier Part"]
            or sent_cpl[ref]["Comment"] != fields[ref]["Manufacturer Part"]
        ):
            raise ValueError(f"{ref}: order table readback drift")

    result = dict(
        format="JLC SMT BOM and CPL CSV",
        pcbUuid=assembly["documentUuid"],
        units="mm",
        angle="native EDA degrees",
        baselineSha256=assembly["sha256"],
        outputSha256={path.name: sha(path) for path in out.iterdir()},
        bomLines=len(groups),
        placementReferences=len(positions),
        cCodes=len({row[4] for row in groups}),
        separateReferences={row[0]: row[1] for row in separate},
        status="passed",
    )
    (out / "checks.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    )
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--native", type=Path, required=True, help="assembly-preflight output"
    )
    p.add_argument("--selection", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    try:
        compile_order(args.native, backfill["selection"](args.selection), args.out)
    except (OSError, KeyError, TypeError, ValueError, InvalidOperation) as error:
        print(f"SMT export failed: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
