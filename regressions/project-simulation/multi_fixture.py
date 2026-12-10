"""Combine the released test boards and split the battery schematic at VSYS."""

import json
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
LOAD_PAGE = "b68f474b8bfd5bff"


def read_rows(data):
    return [
        tuple(map(json.loads, line.removesuffix("|").split("||", 1)))
        for line in data.decode().splitlines()
        if line
    ]


def write_rows(file, rows):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        "".join(
            json.dumps(h, separators=(",", ":"))
            + "||"
            + json.dumps(b, ensure_ascii=False, separators=(",", ":"))
            + "|\n"
            for h, b in rows
        )
    )


def split_pages(data, dest):
    rows = read_rows(data)
    start = next(
        i
        for i, (h, b) in enumerate(rows)
        if h["type"] == "DOCHEAD" and b["docType"] == "SCH_PAGE"
    )
    library, page = rows[:start], rows[start:]
    on_load_page = {}
    for h, b in page:
        if h["type"] == "COMPONENT":
            on_load_page[h["id"]] = b["y"] >= 300
        if h["type"] == "LINE":
            a, z = b["startY"] >= 300, b["endY"] >= 300
            if a != z:
                raise ValueError("Fixture wire crosses the schematic page split")
            on_load_page[b["lineGroup"]] = a
    head, meta, canvas = page[:3]
    channels = {}
    for is_load, title in [(False, "Power"), (True, "Load")]:
        uid = LOAD_PAGE if is_load else head[1]["uuid"]
        contents = []
        for h, b in page[3:]:
            kind = h["type"]
            if kind in ("COMPONENT", "WIRE"):
                on_load = on_load_page[h["id"]]
            elif kind == "LINE":
                on_load = on_load_page[b["lineGroup"]]
            elif kind == "ATTR":
                on_load = on_load_page[b["parentId"].split("-")[0]]
            elif kind == "TEXT":
                on_load = b["y"] >= 300
            elif kind == "RECT":
                on_load = b["dotY1"] >= 300
            else:
                raise ValueError(kind)
            if on_load == is_load:
                contents.append((h, b))
        # Native netlist enumeration for this fixture gives Load channel 1,
        # Power channel 2, with instances in their original order within a page.
        instances = [h["id"] for h, _ in contents if h["type"] == "COMPONENT"]
        for index, ref in enumerate(instances, 1):
            channels[ref] = f"${1 if is_load else 2}I{index}"
        write_rows(
            dest / (title + ".esch2"),
            library
            + [
                (head[0], {**head[1], "uuid": uid}),
                (meta[0], {**meta[1], "title": title, "zIndex": 1 + is_load}),
                canvas,
                *contents,
            ],
        )
    return head[1]["uuid"], channels


def generate(dest):
    with (
        ZipFile(ROOT / "project-simulation/battery-board.zip") as battery,
        ZipFile(ROOT / "dual-buck/rev-b.zip") as pdu,
    ):
        return write_project(dest, battery, pdu)


def write_project(dest, battery, pdu):
    project = json.loads(battery.read("hardware/Breather.eprj3"))
    other = json.loads(pdu.read("hardware/PDU.eprj3"))
    project.update(name="MultiPowerRegression", uuid="a88c1acf89833794")
    profile = project["profile"]
    for key in ["boards", "schematics", "sheets", "pcbs"]:
        if profile[key].keys() & other["profile"][key].keys():
            raise ValueError(f"Repeated {key} UUIDs in fixture source projects")
        profile[key].update(other["profile"][key])
    profile["boards"]["600a09ac233003a5"]["zIndex"] = 2
    first = other["default_sheet"]
    project["default_sheet"] = first
    project["config"]["defaultSheet"] = first
    profile["schematics"]["509ff608e3feeec9"]["name"] = "Distribution"
    page, channels = split_pages(
        battery.read("hardware/sch/Control/Control.esch2"), dest / "sch/Control"
    )
    profile["sheets"][page]["title"] = "Power"
    profile["sheets"][LOAD_PAGE] = {
        **profile["sheets"][page],
        "uuid": LOAD_PAGE,
        "title": "Load",
        "zIndex": 2,
    }
    for archive, names in [
        (battery, ["pcb/Breather.epcb2", "sch/Control/Control.ecfg"]),
        (pdu, ["pcb/PDU.epcb2"]),
    ]:
        for name in names:
            f = dest / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(archive.read("hardware/" + name))
    file = dest / "pcb/Breather.epcb2"
    applied = set()
    rows = []
    for line in file.read_text().splitlines(keepends=True):
        if line.startswith('{"type":"COMPONENT",'):
            h, b = read_rows(line.encode())[0]
            primitive = h["id"]
            b["attrs"]["Channel ID"] = channels[primitive]
            body = json.dumps(b, ensure_ascii=False, separators=(",", ":"))
            line = line.split("||", 1)[0] + "||" + body + "|\n"
            applied.add(primitive)
        rows.append(line)
    if applied != channels.keys():
        raise ValueError(
            "Fixture PCB components changed before channel synchronization"
        )
    file.write_text("".join(rows))
    src = pdu.read("hardware/sch/Control/Control.esch2")
    (dest / "sch/Distribution").mkdir()
    (dest / "sch/Distribution/Control.esch2").write_bytes(src)
    ecfg = read_rows(pdu.read("hardware/sch/Control/Control.ecfg"))
    for h, b in ecfg:
        if h["type"] == "META":
            b.update(name="Distribution", title="Distribution")
    write_rows(dest / "sch/Distribution/Distribution.ecfg", ecfg)
    output = dest / "MultiPower.eprj3"
    output.write_text(json.dumps(project, indent=2) + "\n")
    return output
