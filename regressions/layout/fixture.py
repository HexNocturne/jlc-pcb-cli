"""Populate a newly created, closed PCB1.epcb2 with two synthetic local connectors."""

import json
from pathlib import Path
import sys

DEVICE = "aaa1010000000001"
FOOTPRINT = "aaa1010000000002"


def generate(board, design):
    old = board.read_text(encoding="utf-8")
    if (
        '"type":"COMPONENT"' in old
        or '"type":"FOOTPRINT"' in old
        or '"docType":"FOOTPRINT"' in old
    ):
        raise ValueError("requires a new empty board")
    records = []

    def add(kind, value, key=None):
        head = {"type": kind}
        if key is not None:
            head.update(id=key, ticket=len(records) + 1)
        records.append(
            json.dumps(head, separators=(",", ":"))
            + "||"
            + json.dumps(value, separators=(",", ":"))
            + "|"
        )

    def document(kind, uid):
        add(
            "DOCHEAD",
            {
                "docType": kind,
                "uuid": uid,
                "editVersion": "4.1.126",
                "version": "1",
                "updateTime": 1,
                "user": {},
            },
        )

    document("FOOTPRINT", FOOTPRINT)
    add(
        "META",
        {"title": "LayoutTest-2SMD", "description": "Two synthetic pads; fixture only"},
        "META",
    )
    for i, dy in enumerate([-35, 35], 1):
        add(
            "PAD",
            {
                "groupId": 0,
                "netName": "",
                "layerId": 1,
                "num": str(i),
                "centerX": 0,
                "centerY": dy,
                "padAngle": 0,
                "hole": None,
                "defaultPad": {
                    "padType": "RECT",
                    "width": 30,
                    "height": 30,
                    "radius": 0,
                },
                "specialPad": [],
                "padOffsetX": 0,
                "padOffsetY": 0,
                "relativeAngle": 0,
                "plated": True,
                "padType": "NORMAL",
                "locked": False,
                "zIndex": i,
            },
            "p" + str(i),
        )
    document("DEVICE", DEVICE)
    add(
        "META",
        {
            "title": "LayoutTestConnector",
            "source": "",
            "attributes": {
                "Footprint": FOOTPRINT,
                "Designator": "J?",
                "Add into BOM": "yes",
                "Convert to PCB": "yes",
                "Manufacturer Part": "LAYOUT-TEST-2P",
                "Value": "2P",
            },
        },
        "META",
    )
    records.append(old.rstrip())
    for n, c in enumerate(design["components"], 1):
        uid = "aaa102000000000" + str(n)
        ref = c["ref"]
        add(
            "COMPONENT",
            {
                "groupId": 0,
                "layerId": 1,
                "x": c["initialMil"][0],
                "y": c["initialMil"][1],
                "angle": 0,
                "attrs": {
                    "Unique ID": "fixture" + str(n),
                    "DeviceName": json.dumps(
                        {"name": "LayoutTestConnector", "uuid": DEVICE, "source": ""}
                    ),
                },
                "locked": c["fixed"],
                "zIndex": n,
                "footprintPrimitives": True,
            },
            uid,
        )
        for key, val in [
            ("Footprint", FOOTPRINT),
            ("Device", DEVICE),
            ("Designator", ref),
        ]:
            add(
                "ATTR",
                {
                    "groupId": 0,
                    "parentId": uid,
                    "layerId": 3,
                    "key": key,
                    "value": val,
                    "keyVisible": False,
                    "valueVisible": False,
                    "fontSize": 40,
                    "strokeWidth": 6,
                    "origin": "LEFT_BOTTOM",
                    "angle": 0,
                    "mirror": False,
                    "locked": False,
                    "zIndex": n,
                },
                uid + key,
            )
        for net, pins in design["nets"].items():
            for refdes, num in pins:
                if refdes == ref:
                    add(
                        "PAD_NET",
                        {
                            "padNet": net,
                            "padLen": None,
                            "propagationDelay": None,
                            "attrsMap": {},
                        },
                        json.dumps(
                            ["PAD_NET", uid, num, "p" + num], separators=(",", ":")
                        ),
                    )
    board.write_text("\n".join(records) + "\n", encoding="utf-8")


if __name__ == "__main__":
    generate(
        Path(sys.argv[1]),
        json.loads(Path(__file__).with_name("netlist.json").read_text()),
    )
