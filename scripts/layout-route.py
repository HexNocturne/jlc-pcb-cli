"""Place an unrouted PCB from an explicit placement plan and route ordinary nets via LCEDA-Pro."""

import argparse
import collections
import json
import math
from pathlib import Path
import runpy
import time

ROOT = Path(__file__).resolve().parent
invoke = runpy.run_path(str(ROOT / "repair-pcb.py"))["invoke"]
SNAPSHOT = """
const info=await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (info.documentType!==3) throw Error("请先激活 PCB");
const comps=(await eda.pcb_PrimitiveComponent.getAll()).map(c=>({id:c.primitiveId,ref:c.designator,layer:c.layer,
  fixed:c.primitiveLock,x:c.x,y:c.y,rotation:c.rotation,pins:c.pads}));
const nets=await eda.pcb_Net.getAllNetsName();
const violations=await eda.pcb_Drc.checkDetailed();
const layerIds=(await eda.pcb_Layer.getStackup()).layers.filter(l=>l.kind==="copper").map(l=>l.layerId);
const copper=[...await eda.pcb_PrimitiveLine.getAll(),...await eda.pcb_PrimitiveArc.getAll(),...await eda.pcb_PrimitivePolyline.getAll()].filter(p=>layerIds.includes(p.layer));
const vias=await eda.pcb_PrimitiveVia.getAll();
const drc=eda.pcb_Drc;
return {uuid:info.uuid,comps,nets,layerIds, copperCount:copper.length+vias.length,
 lines:copper.map(p=>({net:p.net,layer:p.layer,width:p.lineWidth})),outline:(await eda.pcb_PrimitivePolyline.getAll(undefined,11)).length,
 rules:{padGroups:await drc.getAllPadPairGroups(),pairs:await drc.getAllDifferentialPairs(),lengthGroups:await drc.getAllEqualLengthNetGroups(),classes:await drc.getAllNetClasses(),
 bindings:await drc.getNetRules(),regions:await drc.getRegionRules(),netToNet:await drc.getNetByNetRules()},
 drc:{failedItems:violations.failedItems,total:violations.totalCount,errors:violations.violations.map(v=>v.errorType),
      items:violations.violations.map(v=>({rule:v.errorType,config:v.ruleName,objects:[v.obj1,v.obj2].filter(Boolean).sort(),
        layers:v.layerIds,position:v.position,actual:v.minDistance,required:v.clearance}))}};
"""


def memberships(comps, nets):
    found = collections.defaultdict(list)
    for c in comps:
        for pin in c["pins"]:
            name = pin.get("net")
            if name in nets:
                found[name].append([c["ref"], pin["padNumber"]])
    return {n: sorted(found[n]) for n in nets}


def summarize(snap):
    counts = dict(collections.Counter(snap["drc"]["errors"]))
    return {
        "drcViolations": counts,
        "unconnectedPadOrRouteMarkers": counts.get("No Connection", 0),
        "copperPrimitives": snap["copperCount"],
        "failedChecks": snap["drc"]["failedItems"],
    }


def initial_placement(spec, components):
    """Place floating parts on a grid, minimizing total anchor-to-anchor net length."""
    planned = {
        p["ref"]: list(p["placedMil"]) for p in spec["components"] if "placedMil" in p
    }
    floating = [p for p in spec["components"] if p["ref"] not in planned]
    if not floating and "mechanical" not in spec:
        return planned
    if {p["ref"] for p in spec["components"]} != set(components):
        raise ValueError("all bodies must be described for automatic placement")
    mech = spec["mechanical"]
    x0, y0, x1, y1 = mech["outlineMil"]
    step = float(mech["gridMil"])
    space = float(mech["bodyClearanceMil"])
    if step <= 0 or space < 0:
        raise ValueError("invalid mechanical spacing/grid")

    def envelope(p, xy):
        width, height = p["bodyMil"]
        if min(width, height) <= 0:
            raise ValueError("body dimensions must be positive")
        return (
            xy[0] - width / 2,
            xy[1] - height / 2,
            xy[0] + width / 2,
            xy[1] + height / 2,
        )

    occupied = list(mech.get("keepoutsMil", []))

    def fits(box):
        a, b, c, d = box
        return (
            a >= x0 + space
            and b >= y0 + space
            and c <= x1 - space
            and d <= y1 - space
            and not any(
                a < right + space
                and c > left - space
                and b < top + space
                and d > bottom - space
                for left, bottom, right, top in occupied
            )
        )

    for p in spec["components"]:
        if p["ref"] in planned:
            box = envelope(p, planned[p["ref"]])
            if not fits(box):
                raise ValueError(
                    "specified body overlaps boundary, component or exclusion: "
                    + p["ref"]
                )
            occupied.append(box)
    nets = [{ref for ref, pin in pads} for pads in spec["nets"].values()]
    while floating:

        def neighbors(p):
            return [
                planned[ref]
                for net in nets
                if p["ref"] in net
                for ref in sorted(net)
                if ref in planned
            ]

        p = max(floating, key=lambda p: len(neighbors(p)))
        floating.remove(p)
        if p.get("fixed") or components[p["ref"]]["fixed"]:
            raise ValueError("a fixed part needs its absolute placement")
        targets = neighbors(p) or [((x0 + x1) / 2, (y0 + y1) / 2)]
        candidates = []
        for i in range(math.ceil((x1 - x0) / step)):
            for j in range(math.ceil((y1 - y0) / step)):
                xy = [x0 + i * step, y0 + j * step]
                if not fits(envelope(p, xy)):
                    continue
                distance = sum(abs(xy[0] - x) + abs(xy[1] - y) for x, y in targets)
                candidates.append((distance, xy))
        if not candidates:
            raise ValueError("no feasible footprint position for " + p["ref"])
        _, xy = min(candidates)
        planned[p["ref"]] = xy
        occupied.append(envelope(p, xy))
    return planned


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cli", default="lceda-pro")
    p.add_argument("--session", required=True)
    p.add_argument("--spec", required=True, type=Path)
    p.add_argument(
        "--constraints",
        type=Path,
        help="Project net constraints JSON, same schema as repair-pcb",
    )
    p.add_argument("--out", required=True, type=Path)
    p.add_argument(
        "--apply", action="store_true", help="Apply in a dedicated working copy"
    )
    opts = p.parse_args()
    if opts.out.exists():
        raise FileExistsError(opts.out)
    spec = json.loads(opts.spec.read_text(encoding="utf-8"))
    before = invoke(opts, SNAPSHOT)
    nets = spec["nets"]
    expected = {n: sorted(pins) for n, pins in nets.items()}
    if memberships(before["comps"], nets) != expected:
        raise ValueError("PCB endpoint membership differs from the input netlist")
    components = {c["ref"]: c for c in before["comps"]}
    if len(components) != len(before["comps"]):
        raise ValueError("ambiguous references")
    planned = initial_placement(spec, components)
    changes = []
    anchors = {}
    for item in spec["components"]:
        comp = components[item["ref"]]
        if (
            "initialMil" in item
            and math.dist([comp["x"], comp["y"]], item["initialMil"]) > 0.001
        ):
            raise ValueError("placement baseline changed: " + comp["ref"])
        xy = planned[item["ref"]]
        if len(xy) != 2 or not all(math.isfinite(v) for v in xy):
            raise ValueError("invalid xy")
        if comp["fixed"] or item.get("fixed"):
            if math.dist([comp["x"], comp["y"]], xy) > 0.001:
                raise ValueError("locked anchor: " + comp["ref"])
            anchors[comp["ref"]] = (
                comp["x"],
                comp["y"],
                comp["rotation"],
                comp["layer"],
                comp["fixed"],
            )
        elif math.dist([comp["x"], comp["y"]], xy) > 0.001:
            changes.append(
                {
                    "id": comp["id"],
                    "ref": comp["ref"],
                    "from": [comp["x"], comp["y"]],
                    "to": xy,
                }
            )
    if not before["outline"]:
        raise ValueError("no polyline on Board Outline layer")
    if before["copperCount"] and changes:
        raise ValueError("existing routed copper: moving components needs an ECO")
    if not before["drc"]["failedItems"] == 0:
        raise ValueError("native DRC incomplete")
    route = spec["routing"]
    classes = route["classes"]
    eligible = [n for c in classes for n in c["nets"]]
    if (
        len(set(eligible)) != len(eligible)
        or set(eligible) != set(nets)
        or not eligible
    ):
        raise ValueError("routing classes must cover each designated ordinary net once")
    if any(not math.isfinite(c["width"]) or c["width"] <= 0 for c in classes):
        raise ValueError("invalid class width in mil")
    if not route["layers"] or any(
        l["id"] not in before["layerIds"] for l in route["layers"]
    ):
        raise ValueError("invalid routing layer")
    rules = before["rules"]
    project = spec.get("projectConstraints", {})
    if opts.constraints:
        external = json.loads(opts.constraints.read_text(encoding="utf-8"))
        for name, fields in external.items():
            if name in project and project[name] != fields:
                raise ValueError("conflicting constraints for " + name)
            project[name] = fields
    unknown = set(project) - set(before["nets"])
    if unknown:
        raise ValueError("constraints name unknown nets: " + str(sorted(unknown)))
    if rules["regions"] or rules["padGroups"] or any(rules["netToNet"].values()):
        raise ValueError(
            "region, pad-pair or net-to-net rules require a dedicated routing job"
        )
    protected = set()
    for pair in rules["pairs"]:
        protected.update((pair["positiveNet"], pair["negativeNet"]))
    for group in rules["lengthGroups"]:
        protected.update(group["nets"])
    for row in rules["bindings"]:
        members = row.get("sub") or [row]

        def custom_fields(values):
            return any(
                k not in ("name", "type", "color", "sub", "targetNet")
                and v not in ("default", None, "", False)
                for k, v in values.items()
            )

        for member in members:
            if custom_fields(row) or custom_fields(member):
                protected.add(member["name"])
    for name, fields in project.items():
        if not isinstance(fields, dict):
            raise ValueError("invalid constraint for " + name)
        for k, v in fields.items():
            if k == "preserve" and isinstance(v, bool):
                if v:
                    protected.add(name)
            elif (
                k
                in (
                    "minWidthMm",
                    "currentA",
                    "impedanceOhm",
                    "clearanceMm",
                    "maxSkewPs",
                )
                and type(v) in (int, float)
                and math.isfinite(v)
                and v > 0
            ):
                if k == "minWidthMm":
                    if any(
                        name in c["nets"] and c["width"] * 0.0254 + 0.00001 < v
                        for c in classes
                    ):
                        raise ValueError("routing width below project minimum: " + name)
                else:
                    protected.add(name)
            else:
                raise ValueError("unsupported constraint for " + name + ": " + k)
    if protected.intersection(eligible):
        raise ValueError(
            "protected networks require dedicated routing: "
            + str(sorted(protected.intersection(eligible)))
        )
    for change in changes:
        if any(p.get("net") in protected for p in components[change["ref"]]["pins"]):
            raise ValueError(
                "moving a component attached to a protected net requires review: "
                + change["ref"]
            )
    result = {
        "board": before["uuid"],
        "mode": "apply" if opts.apply else "preview",
        "unit": "mil",
        "protected": sorted(protected),
        "projectConstraints": project,
        "moves": changes,
        "fixed": anchors,
        "before": summarize(before),
        "classes": classes,
        "layers": route["layers"],
    }
    if opts.apply:
        job = invoke(
            opts,
            """
          const a=__CLI__.args;
          if ((await eda.dmt_SelectControl.getCurrentDocumentInfo()).uuid!==a.uuid) throw Error("文档已切换");
          for(const m of a.moves){
            const c=await eda.pcb_PrimitiveComponent.get(m.id);
            if(c.primitiveLock||c.designator!==m.ref||Math.hypot(c.x-m.from[0],c.y-m.from[1])>0.001)throw Error("布局已变化");
            await eda.pcb_PrimitiveComponent.modify(m.id,{x:m.to[0],y:m.to[1]});
          }
          return await eda.pcb_Document.startAutoRouting({optimization:2,existingPrimitiveMode:"keep",engineConfig:a.config});
        """,
            {
                "uuid": before["uuid"],
                "moves": changes,
                "config": {
                    "classes": classes,
                    "layers": route["layers"],
                    "skipNets": sorted(set(before["nets"]) - set(eligible)),
                },
            },
        )
        status = {"state": "queued"}
        deadline = time.monotonic() + 600
        while status["state"] not in ("completed", "failed", "cancelled", "canceled"):
            if time.monotonic() >= deadline:
                invoke(
                    opts,
                    "return await eda.pcb_Document.cancelAutoJob(__CLI__.args.jobId)",
                    job,
                )
                raise RuntimeError("router timed out in working copy")
            status = invoke(
                opts,
                "return await eda.pcb_Document.getAutoJobStatus(__CLI__.args.jobId)",
                job,
            )
            if status["state"] not in ("completed", "failed", "cancelled", "canceled"):
                time.sleep(0.75)
        result["router"] = status
        after = invoke(opts, SNAPSHOT)
        ac = {c["ref"]: c for c in after["comps"]}
        placed = all(
            math.dist([ac[e["ref"]]["x"], ac[e["ref"]]["y"]], planned[e["ref"]])
            <= 0.001
            for e in spec["components"]
        )
        fixed = all(
            tuple(ac[ref][key] for key in ("x", "y", "rotation", "layer", "fixed")) == a
            for ref, a in anchors.items()
        )
        pinmap = memberships(after["comps"], nets) == expected
        actual_widths = {
            n: sorted({p["width"] for p in after["lines"] if p["net"] == n})
            for n in nets
        }
        width_ok = all(
            actual_widths[n]
            and all(abs(v - c["width"]) < 0.02 for v in actual_widths[n])
            for c in classes
            for n in c["nets"]
        )
        result.update(
            after=summarize(after),
            placed=placed,
            anchorsUnchanged=fixed,
            netlistMatches=pinmap,
            widthsMil=actual_widths,
        )

        def drc_keys(snap):
            return collections.Counter(
                json.dumps(item, sort_keys=True) for item in snap["drc"]["items"]
            )

        added = drc_keys(after) - drc_keys(before)
        result["newDRC"] = [json.loads(key) for key in added.elements()]
        baseline = collections.Counter(before["drc"]["errors"])
        final = collections.Counter(after["drc"]["errors"])
        result["passed"] = (
            before["uuid"] == after["uuid"]
            and status["state"] == "completed"
            and not status.get("partial")
            and placed
            and fixed
            and pinmap
            and width_ok
            and after["drc"]["failedItems"] == 0
            and final["No Connection"] == 0
            and not added
            and not final - baseline
        )
        if result["passed"]:
            result["saved"] = invoke(
                opts,
                'if ((await eda.dmt_SelectControl.getCurrentDocumentInfo()).uuid!==__CLI__.args.uuid) throw Error("目标已切换");return await eda.pcb_Document.save()',
                {"uuid": after["uuid"]},
            )
            result["passed"] = result["saved"] is True
    with opts.out.open("x", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    print(json.dumps(result, ensure_ascii=False))
    return int(opts.apply and not result["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
