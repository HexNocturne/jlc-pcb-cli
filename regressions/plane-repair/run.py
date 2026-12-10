"""Forward-test proposed and approved plane repairs on new native four/six-layer projects."""

import argparse
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLANE = runpy.run_path(str(HERE.parent / "plane-power" / "run.py"))
CLI = PLANE["SEED"]["cli"]
REPAIR = HERE.parents[1] / "scripts" / "repair-plane-power.py"


def prepare(binary, folder, count):
    session, _ = PLANE["build"](binary, folder, count)
    try:
        if count == 6:
            ok = CLI(
                binary,
                "invoke",
                "--session",
                session,
                "--code-file",
                HERE / "prepare.js",
            )
            if not ok:
                raise RuntimeError("failed to save parallel-via lands")
        spec = PLANE["spec"]()
        # Thin barrel plating makes differences between one and two source barrels
        # observable. These are declared synthetic manufacturing conditions.
        if count == 6:
            spec["viaPlatingMm"] = 0.010
        spec["loads"][0]["minVoltageV"] = 3.260 if count == 4 else 3.270
        spec["loads"][1]["minVoltageV"] = 3.24
        PLANE["SEED"]["persist"](folder / "repair-spec.json", spec)
        return session, folder / "Integrity.eprj3", spec
    except BaseException:
        CLI(binary, "session", "close", "--session", session)
        raise


def inspect(binary, sid, folder, name):
    import base64
    import warnings

    data = CLI(binary, "invoke", "--session", sid, "--code-file", HERE / "inspect.js")
    archive = folder / (name + "-geometry.zip")
    ipc = folder / (name + "-points.356")
    archive.write_bytes(base64.b64decode(data.pop("gerber"), validate=True))
    ipc.write_text(data.pop("ipc"))
    from collections import defaultdict

    areas = defaultdict(dict)

    def measure(layer, islands):
        for net in ("VCC", "GND"):
            areas[layer][net] = sum(
                geo.area for geo, names in islands if names == (net,)
            )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        dfm = runpy.run_path(str(HERE.parents[1] / "scripts" / "production-dfm.py"))[
            "run"
        ](archive, ipc, inspect_copper=measure)
    assert all(
        "G90 header statement found after end of header" in str(w.message)
        for w in caught
        if not issubclass(w.category, DeprecationWarning)
    ), caught
    assert dfm["status"] == "passed", dfm
    data["camCoverage"] = dfm["coverage"]
    data["areaMm2"] = dict(areas)
    PLANE["SEED"]["persist"](folder / (name + "-native.json"), data)
    return data


def repair(binary, sid, project, mode, target, *args):
    proc = subprocess.run(
        [
            sys.executable,
            str(REPAIR),
            "--cli",
            binary,
            "--session",
            sid,
            mode,
            "--project",
            str(project),
            *map(str, args),
            "--out",
            str(target),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=900,
    )
    result = json.loads(target.read_text()) if target.exists() else {}
    return proc.returncode, result, (proc.stdout + "\n" + proc.stderr).strip()


def compare_native(before, after, strategy, selected):
    assert before["uuid"] == after["uuid"]
    assert (
        before["drc"] == after["drc"] == {"total": 0, "failedItems": 0, "items": []}
    ), (before["drc"], after["drc"])
    a, b = before["records"], after["records"]
    # Existing primitive identifiers, networks, pad positions, outline, and stackup survive publication.
    for key, value in a.items():
        assert key in b, key
        if strategy == "thermal" and key == "PAD:" + selected["padId"]:
            assert b[key]["spokeWidth"] > value["spokeWidth"]
            assert (
                abs(b[key]["spokeWidth"] * 0.0254 - selected["afterHeat"]["widthMm"])
                < 1e-4
            )
            assert {k: v for k, v in b[key].items() if k != "spokeWidth"} == {
                k: v for k, v in value.items() if k != "spokeWidth"
            }
        else:
            assert b[key] == value, (key, value, b[key])
    addition = sorted(set(b) - set(a))
    if strategy != "thermal":
        assert addition, (before, after)
    types = {key.split(":", 1)[0] for key in addition}
    if strategy == "via":
        assert "VIA" in types, addition
        assert (
            after["camCoverage"]["testPoints"] > before["camCoverage"]["testPoints"]
        ), addition
    elif strategy == "widen":
        assert "FILL" in types, addition
    if strategy in ("widen", "thermal"):
        net = selected["net"]
        measured = sum(
            after["areaMm2"][layer][net] - areas[net]
            for layer, areas in before["areaMm2"].items()
        )
        assert measured > 0.015, (strategy, measured)
    if strategy == "thermal":
        assert not addition, addition
    assert (
        after["camCoverage"]["testedNets"] == before["camCoverage"]["testedNets"] == 2
    )
    return addition


def live_loads(binary, sid, folder, name, specification):
    code, rep = PLANE["run_check"](binary, sid, folder, name, specification)
    assert code in (0, 1) and len(rep["loads"]) == len(specification["loads"]), (
        code,
        rep.get("error"),
        rep.get("findings"),
    )
    loads = {r["id"]: r["deliveredV"] for r in rep["loads"]}
    return loads, rep


def reopen(binary, project, uuid):
    import time

    sid = CLI(binary, "open", "--headless", "--path", project)["sessionId"]
    try:
        until = time.monotonic() + 40
        while True:
            boards = CLI(
                binary,
                "invoke",
                "--session",
                sid,
                "--code",
                "return (await eda.dmt_Pcb.getAllPcbsInfo())||[];",
            )
            if any(p["uuid"] == uuid for p in boards):
                break
            if time.monotonic() > until:
                raise RuntimeError("saved PCB did not reopen")
            time.sleep(0.4)
        script = "const tab=await eda.dmt_EditorControl.openDocument(__CLI__.args.uuid);return await eda.dmt_EditorControl.waitForDocumentReady(tab,20000);"
        assert CLI(
            binary,
            "invoke",
            "--session",
            sid,
            "--code",
            script,
            "--args",
            json.dumps({"uuid": uuid}),
        )
    except BaseException:
        CLI(binary, "session", "close", "--session", sid)
        raise
    return sid


def validate_options(envelope, baseline):
    # Each selectable action carries one voltage prediction per requested load.
    plan = envelope.get("plan", envelope)
    options = plan["options"]
    assert 1 <= len(options) <= 6 and len({o["id"] for o in options}) == len(options), (
        options
    )
    available = [o for o in options if o["available"]]
    assert available, options
    for option in available:
        estimates = option["estimates"]
        assert {e["id"] for e in estimates} == set(baseline), option
        for e in estimates:
            assert abs(e["beforeV"] - baseline[e["id"]]) < 2e-5, e
            assert (
                abs(1000 * (e["predictedV"] - e["beforeV"]) - e["improvementMv"]) < 0.02
            ), e
    return available


def geometry_unchanged(before, after):
    def topology(doc):
        result = {}
        for k, record in doc["records"].items():
            attrs = dict(record)
            # LCEDA reload encodes a fill without external references as either null or [null].
            if k.startswith("FILL:") and attrs.get("refs") in (None, [None]):
                attrs.pop("refs", None)
            result[k] = attrs
        return result

    assert topology(before) == topology(after) and before["drc"] == after["drc"]
    assert before["camCoverage"] == after["camCoverage"]
    assert set(before["areaMm2"]) == set(after["areaMm2"])
    for lid, areas in before["areaMm2"].items():
        for net, area in areas.items():
            assert abs(area - after["areaMm2"][lid][net]) < 1e-6, (
                lid,
                net,
                area,
                after["areaMm2"][lid],
            )


def validate_publication(
    before,
    after,
    strategy,
    selected,
    report,
    actual_before,
    actual_after,
):
    import math

    assert report["status"] == "saved" and report["optionId"] == selected["id"], report
    assert report["drc"]["beforeCount"] == report["drc"]["afterCount"] == 0, report[
        "drc"
    ]
    assert not report["drc"]["added"] and not report["drc"]["resolved"], report["drc"]
    assert {r["id"] for r in report["loads"]} == set(actual_after), report["loads"]
    new = compare_native(before, after, strategy, selected)
    expected = {e["id"]: e for e in selected["estimates"]}
    for load in report["loads"]:
        name = load["id"]
        assert math.isclose(load["beforeV"], actual_before[name], abs_tol=2e-5), load
        assert math.isclose(load["afterV"], actual_after[name], abs_tol=2e-5), load
        assert math.isclose(
            load["predictedV"], expected[name]["predictedV"], abs_tol=2e-5
        ), load
        assert (
            abs(
                load["improvementMv"]
                - 1000 * (actual_after[name] - actual_before[name])
            )
            < 0.03
        ), load
        assert actual_after[name] > actual_before[name], (name, load)
    return new


def make_thermal(binary, folder):
    import time

    project, _, uuid = PLANE["SEED"]["write_project"](folder, 4)
    sid = CLI(binary, "open", "--headless", "--path", project)["sessionId"]
    try:
        until = time.monotonic() + 40
        while True:
            boards = CLI(
                binary,
                "invoke",
                "--session",
                sid,
                "--code",
                "return (await eda.dmt_Pcb.getAllPcbsInfo())||[];",
            )
            if any(p["uuid"] == uuid for p in boards):
                break
            if time.monotonic() > until:
                raise RuntimeError("new thermal fixture did not load")
            time.sleep(0.4)
        assert CLI(
            binary,
            "invoke",
            "--session",
            sid,
            "--code-file",
            HERE / "thermal.js",
            "--args",
            json.dumps({"uuid": uuid}),
        )

        def contacts(x):
            def at(net, y):
                return {
                    "net": net,
                    "layer": 1,
                    "x": round(x * 0.0254, 6),
                    "y": round(y * 0.0254, 6),
                    "radiusMm": 0.35,
                }

            return {"positive": at("VCC", 115), "negative": at("GND", 330)}

        spec = {
            "source": {"voltageV": 3.3, **contacts(820)},
            "loads": [
                {
                    "id": "THERMAL_LOAD",
                    "currentA": 2.0,
                    "minVoltageV": 3.298,
                    **contacts(400),
                }
            ],
            "temperatureC": 20,
            "viaPlatingMm": 0.025,
            "meshMm": 0.20,
        }
        PLANE["SEED"]["persist"](folder / "repair-spec.json", spec)
        return sid, project, spec
    except BaseException:
        CLI(binary, "session", "close", "--session", sid)
        raise


def verify_parallel(selected, new, report, native, ipc):
    (added,) = [k.split(":", 1)[1] for k in new if k.startswith("VIA:")]
    import math

    from gerbonara.ipc356 import Netlist
    from gerbonara.utils import MM

    (trace,) = [k for k in new if k.startswith("LINE:")]
    assert len(new) == 2, new
    net = selected["net"]
    old = selected["geometryEvidence"]["originalViaId"]
    pad = native["records"]["VIA:" + added]
    bridge = native["records"][trace]
    original = native["records"]["VIA:" + old]
    assert pad["netName"] == bridge["netName"] == original["netName"] == net
    assert bridge["layerId"] == selected["geometryEvidence"]["entryLayer"]

    def point(obj, field):
        return [obj[field + "X"] * 0.0254, obj[field + "Y"] * 0.0254]

    new_xy, old_xy = point(pad, "center"), point(original, "center")
    assert math.dist(new_xy, [selected["xMm"], selected["yMm"]]) < 1e-4
    assert math.dist(old_xy, selected["geometryEvidence"]["originalViaAtMm"]) < 1e-4
    assert abs(pad["holeDiameter"] * 0.0254 - selected["holeMm"]) < 1e-4
    assert abs(pad["viaDiameter"] * 0.0254 - selected["diameterMm"]) < 1e-4
    ends = [point(bridge, "start"), point(bridge, "end")]
    assert (
        min(
            max(math.dist(ends[i], u) for i, u in enumerate(pair))
            for pair in ((new_xy, old_xy), (old_xy, new_xy))
        )
        < 1e-4
    )
    claim = selected["link"]
    assert abs(bridge["width"] * 0.0254 - claim["widthMm"]) < 1e-4
    assert claim["layer"] == bridge["layerId"] and claim["originalViaId"] == old
    assert (
        math.dist(claim["fromMm"], old_xy) < 1e-4
        and math.dist(claim["toMm"], new_xy) < 1e-4
    )
    points = Netlist.from_string(ipc.read_text(), filename=ipc).test_records
    matches = [
        rec
        for rec in points
        if rec.x is not None
        and rec.y is not None
        and math.dist(new_xy, (MM(rec.x, rec.unit), MM(rec.y, rec.unit))) < 0.003
    ]
    assert len(matches) == 1 and matches[0].net_name == net and matches[0].is_via, [
        (r.net_name, r.ref_des) for r in matches
    ]
    entered = selected["geometryEvidence"]["entryLayer"]
    target = selected["geometryEvidence"]["targetLayer"]
    assert entered != target

    def flow(ident):
        rows = [
            r
            for r in report["viaSegments"]
            if r["id"] == ident
            and r["net"] == net
            and entered in [r["fromLayer"], r["toLayer"]]
        ]
        assert rows, (ident, report["viaSegments"])
        return sum(
            r["currentA"] * (1 if r["fromLayer"] == entered else -1) for r in rows
        )

    a, b = flow(old), flow(added)
    assert a * b > 0 and min(abs(a), abs(b)) > 1e-5, (a, b)
    assert math.isclose(
        abs(a + b), selected["geometryEvidence"]["originalExchangeA"], abs_tol=1e-5
    ), (a, b)
    return {"originalViaId": old, "addedViaId": added, "currentsA": [a, b], "net": net}


def exercise(binary, folder, sid, project, spec, strategy):
    # This scope only runs against projects created by prepare() / make_thermal().
    before = inspect(binary, sid, folder, "before")
    base, _ = live_loads(binary, sid, folder, "before", spec)
    plan_file = folder / "plan.json"
    code, envelope, detail = repair(
        binary, sid, project, "plan", plan_file, "--spec", folder / "repair-spec.json"
    )
    assert code == 0, (code, envelope.get("error"), detail)
    geometry_unchanged(before, inspect(binary, sid, folder, "after-plan"))
    options = validate_options(envelope, base)
    candidates = [o for o in options if o["action"] == strategy]
    assert candidates, [
        (o["action"], o["net"], o["available"], o.get("reason"))
        for o in envelope.get("plan", envelope)["options"]
    ]
    chosen = max(
        candidates, key=lambda o: sum(e["improvementMv"] for e in o["estimates"])
    )
    digest = envelope["sha256"]
    assert len(digest) == 64
    common = ("--plan", plan_file, "--option", chosen["id"], "--confirm")
    code, rejection, detail = repair(
        binary, sid, project, "apply", folder / "wrong-digest.json", *common, "0" * 64
    )
    assert (
        code == 2 and "确认摘要不匹配" in detail and rejection.get("status") != "saved"
    ), (rejection, detail)
    (folder / "wrong-digest.log").write_text(detail + "\n")
    geometry_unchanged(before, inspect(binary, sid, folder, "after-wrong-digest"))
    code, report, detail = repair(
        binary, sid, project, "apply", folder / "applied.json", *common, digest
    )
    assert code == 0 and report.get("status") == "saved", (code, report, detail)
    after = inspect(binary, sid, folder, "after")
    value, actual_report = live_loads(binary, sid, folder, "after", spec)
    new = validate_publication(before, after, strategy, chosen, report, base, value)
    shared = (
        verify_parallel(chosen, new, actual_report, after, folder / "after-points.356")
        if strategy == "via"
        else None
    )
    if strategy == "widen":
        rail = next(r for r in report["loads"] if r["id"] == "LOAD_A")
        assert rail["beforeStatus"] == "issues" and rail["afterStatus"] == "passed", (
            rail
        )
    # The previous digest identifies geometry that was actually committed above.
    # A repeat of that approved plan must refuse to add another copy.
    code, rejection, detail = repair(
        binary, sid, project, "apply", folder / "stale.json", *common, digest
    )
    assert (
        code == 2 and "PCB 已改变" in detail and rejection.get("status") != "saved"
    ), (rejection, detail)
    (folder / "stale.log").write_text(detail + "\n")
    geometry_unchanged(after, inspect(binary, sid, folder, "after-stale"))
    summary = {
        "strategy": strategy,
        "candidateCount": len(envelope["plan"]["options"]),
        "optionId": chosen["id"],
        "choices": [o["id"] for o in options],
        "loads": report["loads"],
        "drc": report["drc"],
        "net": chosen["net"],
        "geometry": chosen["geometryEvidence"],
        "camCopperDeltaMm2": {
            layer: {
                net: round(after["areaMm2"][layer][net] - area, 6)
                for net, area in nets.items()
            }
            for layer, nets in before["areaMm2"].items()
        },
        "added": new,
        "viaSharing": shared,
        "wrongDigestRejected": True,
        "stalePlanRejected": True,
    }
    return after, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", default=os.environ.get("LCEDA_CLI", "lceda-pro"))
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="new evidence directory for native projects, DRC, CAM and voltage comparisons",
    )
    parser.add_argument(
        "--case",
        choices=("four-layer", "six-layer", "thermal"),
        help="run a single repair fixture",
    )
    opt = parser.parse_args()
    root = opt.out.resolve()
    root.mkdir(parents=True, exist_ok=False)
    summary = {}
    for label, count, strategy in [
        ("four-layer", 4, "widen"),
        ("six-layer", 6, "via"),
        ("thermal", 4, "thermal"),
    ]:
        if opt.case and label != opt.case:
            continue
        folder = root / label
        sid, project, spec = (
            make_thermal(opt.cli, folder)
            if strategy == "thermal"
            else prepare(opt.cli, folder, count)
        )
        try:
            expected, result = exercise(opt.cli, folder, sid, project, spec, strategy)
        finally:
            CLI(opt.cli, "session", "close", "--session", sid)
        reopened = reopen(opt.cli, project, expected["uuid"])
        try:
            saved = inspect(opt.cli, reopened, folder, "reopened")
            geometry_unchanged(expected, saved)
        finally:
            CLI(opt.cli, "session", "close", "--session", reopened)
        summary[label] = result
        PLANE["SEED"]["persist"](root / "verified.json", summary)
        print(label + " passed", flush=True)


if __name__ == "__main__":
    main()
