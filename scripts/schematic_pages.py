"""Match selected source pages, native connectivity and layout across a sheet-only edit."""

import hashlib
import json
import runpy
from collections import Counter, defaultdict
from pathlib import Path

from audit_tables import labels, require

compare_pins = runpy.run_path(str(Path(__file__).with_name("export-production.py")))["compare"]


def check_plan(plan):
    require(isinstance(plan, dict) and set(plan) <= {"targetBoard", "pages"}, "Invalid plan")
    pages = plan["pages"]
    require(isinstance(pages, dict) and len(pages) >= 2, "Plan at least two functional sheets")
    labels(list(pages))
    refs = []
    for page, members in pages.items():
        require(isinstance(members, list), f"{page}: expected a list of designators")
        refs.extend(members)
    labels(refs)


def records(path):
    with path.open(encoding="utf-8-sig") as stream:
        for i, line in enumerate(stream, 1):
            last = not line.endswith("\n")
            line = line.rstrip("\r\n")
            if not line:
                continue
            require((last or line.endswith("|")) and "||" in line, f"{path.name}:{i} unsupported record")
            head, data = line.removesuffix("|").split("||", 1)
            # A deleted atom is serialized as header followed by three pipes.
            yield json.loads(head), json.loads(data) if data else None


def schematic_config(path):
    result = []
    for head, value in records(path):
        if head["type"] == "DOCHEAD" and value:
            head.pop("ticket", None)
            value.pop("client", None)
        result.append((head, value))
    return result


def source_evidence(project, target):
    """Only normalize component channel metadata. Retain record order and all other fields."""
    root = project.parent
    profile = json.loads(project.read_text(encoding="utf-8-sig"))["profile"]
    expected = {p["uuid"]: p["name"] for p in target["pages"]}
    require(profile["pcbs"][target["pcbUuid"]]["board"] == target["boardUuid"]
            and profile["schematics"][target["schematicUuid"]]["board"] == target["boardUuid"],
            "Project and native board association differ")
    registered = {
        uid: page["title"] for uid, page in profile["sheets"].items()
        if page["schematic_uuid"] == target["schematicUuid"]
    }
    require(registered == expected, "Project and native page inventory differ")
    files, nc = {}, []
    for path in (root / "sch").rglob("*.esch2"):
        active = None
        for head, data in records(path):
            if data is None:
                continue
            if head["type"] == "DOCHEAD":
                active = data["uuid"] if data["docType"] == "SCH_PAGE" else None
            elif active and head["type"] == "META" and data["schematic"] == target["schematicUuid"]:
                require(active not in files and expected.get(active) == data["title"],
                        f"Duplicate or stale sheet: {path.name}")
                files[active] = str(path.relative_to(root))
            elif active in files and head["type"] == "ATTR" and data.get("key") == "NO_CONNECT":
                nc.append((data["parentId"], data["value"]))
    require(expected.keys() == files.keys() and len(set(files.values())) == len(files),
            "Expected one .esch2 file for each selected sheet")
    pcbs = []
    for path in (root / "pcb").rglob("*.epcb2"):
        rows = list(records(path))
        if not any(d and h["type"] == "DOCHEAD" and d["docType"] == "PCB"
                   and d["uuid"] == target["pcbUuid"] for h, d in rows):
            continue
        digest = hashlib.sha256()
        for head, data in rows:
            if data and head["type"] == "COMPONENT":
                data.get("attrs", {}).pop("Channel ID", None)
            digest.update(json.dumps([head, data], sort_keys=True, allow_nan=False).encode() + b"\n")
        pcbs.append(digest.hexdigest())
    require(len(pcbs) == 1, "Cannot uniquely identify the selected PCB source")
    return dict(pageFiles=files, noConnect=sorted(nc), pcbExceptChannels=pcbs[0])


def erc_items(findings):
    """A single native warning may be split into batches differently after moving pages."""
    result = Counter()
    for warning in findings:
        rule = warning["rule"]
        ids = [v.get("primitiveId") for v in warning.get("primitives") or []]
        require(ids and all(ids), f"Cannot identify primitives for {rule}")
        result.update((warning["type"], rule, pid) for pid in ids)
    return result


def by_ref(netlist):
    result = {}
    for key, part in netlist["components"].items():
        props = part["props"]
        ref = props["Designator"]
        require(ref and ref not in result, f"Missing or duplicate designator {ref}")
        result[ref] = (key, part)
    require(result, "Empty native netlist")
    return result


def without_channel(entry):
    key, body = entry
    props = {k: v for k, v in body["props"].items() if k != "Channel ID"}
    return key, dict(body, props=props)


def audit(plan, before, after):
    check_plan(plan)
    issues = []

    def issue(code, **details):
        issues.append(dict(code=code, **details))

    for field in ("boardUuid", "pcbUuid", "schematicUuid"):
        if not before["target"][field] or before["target"][field] != after["target"][field]:
            issue("TARGET_CHANGED", field=field)
    for field in ("pcbExceptChannels", "noConnect"):
        if before["source"][field] != after["source"][field]:
            issue("SOURCE_CHANGED", field=field)
    expected = {name: sorted(members) for name, members in plan["pages"].items()}
    for name in sorted(expected.keys() | after["pages"].keys()):
        if expected.get(name) != after["pages"].get(name):
            issue("PAGE_MEMBERSHIP", page=name, expected=expected.get(name),
                  actual=after["pages"].get(name))

    old_erc = erc_items(before["erc"])
    new_erc = erc_items(after["erc"])
    for (severity, rule, pid), count in new_erc.items():
        if severity != "warn" or count > old_erc[severity, rule, pid]:
            issue("ERC", severity=severity, rule=rule, primitive=pid)
    if after["drc"]["state"] != "passed" or after["drc"]["totalCount"]:
        issue("PCB_DRC", state=after["drc"]["state"], count=after["drc"]["totalCount"])

    for version, data in (("before", before), ("after", after)):
        schem = by_ref(data["schematic"])
        pcb = by_ref(data["pcb"])
        members = Counter(ref for group in data["pages"].values() for ref in group)
        if members != Counter(schem.keys()):
            issue("NATIVE_PAGE_COVERAGE", version=version,
                  references=sorted(k for k in members.keys() | schem.keys()
                                    if members[k] != int(k in schem)))
        comparison = compare_pins(data["schematic"], data["pcb"])
        if comparison["status"] != "passed":
            issue("PIN_MAP", version=version, comparison=comparison)
        channels, identities = {}, {}
        for ref in sorted(schem.keys() & pcb.keys()):
            a, b = schem[ref][1]["props"], pcb[ref][1]["props"]
            uid = a.get("Unique ID")
            if not uid or uid != b.get("Unique ID") or uid in identities:
                issue("IDENTITY", version=version, ref=ref, duplicateOf=identities.get(uid))
            identities[uid] = ref
            channel = a.get("Channel ID")
            if not channel or channel != b.get("Channel ID") or channel in channels:
                issue("CHANNEL", version=version, ref=ref, schematic=channel,
                      pcb=b.get("Channel ID"), duplicateOf=channels.get(channel))
            channels[channel] = ref

    for side in ("schematic", "pcb"):
        old, new = by_ref(before[side]), by_ref(after[side])
        for ref in sorted(old.keys() | new.keys()):
            if ref not in old or ref not in new:
                issue("PART_SET", side=side, ref=ref)
            elif without_channel(old[ref]) != without_channel(new[ref]):
                a, b = (item[ref][1]["pinInfoMap"] for item in (old, new))
                issue("PART_CHANGED", side=side, ref=ref,
                      pins=sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k)))

    refs = {ref: name for name, group in after["pages"].items() for ref in group}
    nets = defaultdict(set)
    for ref, (_, part) in by_ref(after["schematic"]).items():
        for pin in part["pinInfoMap"].values():
            if pin["net"] and ref in refs:
                nets[pin["net"]].add(refs[ref])
    return dict(
        status="issues" if issues else "passed", issues=issues,
        pages=after["pages"], refPages=refs,
        netPages={n: sorted(pages) for n, pages in sorted(nets.items())},
        noConnectCount=len(after["source"]["noConnect"]),
        pinCount=comparison["schematicPins"], existingWarningPrimitives=sum(
            count for key, count in (old_erc & new_erc).items() if key[0] == "warn"
        ),
    )
