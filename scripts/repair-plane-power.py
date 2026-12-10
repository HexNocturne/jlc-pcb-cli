"""Preview additive supply/return repairs on isolated LCEDA boards and apply a confirmed option."""

import argparse
import json
import os
import runpy
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
PCB = runpy.run_path(str(HERE / "repair-pcb.py"))
POWER = runpy.run_path(str(HERE / "check-plane-power.py"))
digest = PCB["digest"]
invoke = PCB["invoke"]
INSPECT = (HERE / "plane-repair-inspect.js").read_text()
EDIT = (HERE / "plane-repair-edit.js").read_text()


def cli(binary, *args):
    proc = subprocess.run(
        [binary, *map(str, args)], capture_output=True, text=True, check=False
    )
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip() or proc.stdout[:1500])
    result = json.loads(proc.stdout)
    if not result["ok"]:
        raise RuntimeError(str(result.get("error")))
    return result["value"]


def verify_session(opt):
    sessions = cli(opt.cli, "session", "list")
    if not any(
        s["sessionId"] == opt.session
        and s.get("status") == "alive"
        and s.get("path")
        and Path(s["path"]).resolve() == opt.project
        for s in sessions
    ):
        raise ValueError("活动会话与指定工程路径不一致")


def source_hash(source):
    records = []
    for line in source.splitlines():
        if line.strip():
            head, body = map(json.loads, line.rstrip("|").split("||", 1))
            if head["type"] == "DOCHEAD":
                for field in ("client", "updateTime", "version"):
                    body.pop(field, None)
            records.append([head, body])
    if not records:
        raise ValueError("空 PCB 源")
    return digest(records)


def mutation(opt, args):
    # Large PCB source may exceed the OS argv limit. Put guarded arguments in
    # the local temporary code file that invoke() already creates.
    code = (
        "return await (async (__CLI__) => {\n"
        + EDIT
        + "\n})({args:"
        + PCB["canonical"](args)
        + "});"
    )
    return invoke(opt, code)


def require_ok(result):
    if result.get("ok") is not True:
        raise RuntimeError(result.get("error", "原生操作失败"))
    return result


def measure(opt, meta=None):
    meta = meta or invoke(opt, INSPECT)
    geometry = {}
    report = dict(loads=[], bottlenecks=[], status="incomplete")
    try:
        POWER["inspect"](opt, report, geometry)
    except ValueError as exc:
        issues = report.get("coverage", {}).get("camIssuesOnRequestedNets", [])
        if issues:
            raise ValueError(
                f"{exc} · {json.dumps(issues, ensure_ascii=False)}"
            ) from exc
        raise
    tail = invoke(opt, INSPECT, {"documentUuid": meta["documentUuid"]})
    if (
        source_hash(meta["source"]) != source_hash(tail["source"])
        or drc_diff(meta["drc"], tail["drc"])["added"]
        or drc_diff(meta["drc"], tail["drc"])["resolved"]
    ):
        raise ValueError("测量期间 PCB 或 DRC 已改变")
    if report["status"] not in ("passed", "issues") or not report["loads"]:
        raise ValueError("压降求解未完整收敛 " + str(report.get("findings")))
    if report["documentUuid"] != meta["documentUuid"]:
        raise ValueError("分析期间活动文档已切换")
    meta.update(cam=geometry)
    return meta, report


def changes(old, new, key):
    a, b = Counter(key(x) for x in old), Counter(key(x) for x in new)
    lookup = {key(x): x for x in [*old, *new]}
    return {
        label: [lookup[k] for k in sorted(c) for _ in range(c[k])]
        for label, c in (("added", b - a), ("resolved", a - b))
    }


def drc_diff(before, after):
    for d in (before, after):
        if d.get("failedItems") != 0 or d.get("state") not in ("passed", "failed"):
            raise ValueError("原生 DRC 未完成全部检查")
        if d.get("totalCount") != len(d["violations"]):
            raise ValueError("DRC 返回的明细不完整")
    return dict(
        beforeCount=before["totalCount"],
        afterCount=after["totalCount"],
        **changes(before["violations"], after["violations"], lambda v: v["key"]),
    )


def electrical(before, after, predictions=None):
    by_id = {l["id"]: l for l in after["loads"]}
    if set(by_id) != {l["id"] for l in before["loads"]}:
        raise ValueError("负载集合不一致")
    rows = []
    for old in before["loads"]:
        new = by_id[old["id"]]
        gain = 1000 * (new["deliveredV"] - old["deliveredV"])
        sensitivity = old["meshSensitivityMv"] + new["meshSensitivityMv"]
        pred = predictions[old["id"]] if predictions is not None else new["deliveredV"]
        row = dict(
            id=old["id"],
            beforeV=old["deliveredV"],
            predictedV=pred,
            improvementMv=gain,
            meshSensitivitySumMv=sensitivity,
            aboveMeshSensitivity=gain > sensitivity,
            beforeStatus=old["status"],
            afterStatus=new["status"],
            beforeSupplyDropMv=old["supplyDropMv"],
            afterSupplyDropMv=new["supplyDropMv"],
            beforeReturnRiseMv=old["returnRiseMv"],
            afterReturnRiseMv=new["returnRiseMv"],
            minVoltageV=old["minVoltageV"],
        )
        if predictions is not None:
            row.update(
                afterV=new["deliveredV"],
                estimateErrorMv=1000 * (new["deliveredV"] - pred),
            )
        rows.append(row)
    return rows


def brief(meta, report):
    return dict(
        drc=meta["drc"],
        loads=report["loads"],
        status=report["status"],
        layerCount=report["coverage"]["layerCount"],
        copperLayers=report["coverage"]["copperLayers"],
        camIssues=meta["cam"]["dfmIssues"],
        kclResidualA=report["kclResidualA"],
    )


def same_stack(left, right):
    # The native source stores layer thickness to 0.001 mil on serialization.
    scale = {"mil": 1, "mm": 0.0254, "um": 25.4}.get(left["unit"])
    if scale is None or left.keys() != right.keys():
        return False
    if any(left[k] != right[k] for k in left if k not in ("layers", "totalThickness")):
        return False
    layers = left["layers"]
    tolerance = 0.000501 * scale
    if len(layers) != len(right["layers"]) or abs(
        left["totalThickness"] - right["totalThickness"]
    ) > tolerance * len(layers):
        return False
    for a, b in zip(layers, right["layers"]):
        if a.keys() != b.keys() or any(a[k] != b[k] for k in a if k != "thickness"):
            return False
        if abs(a["thickness"] - b["thickness"]) > tolerance:
            return False
    return True


def verify_replica(base, replica):
    # EDA can change polygon vertex order when reopening its own document.
    # Compare final copper on every layer, drills, outline, DRC and terminal voltages.
    a, ar = base
    b, br = replica
    if ar["resolvedSpec"] != br["resolvedSpec"] or not same_stack(
        ar["stack"], br["stack"]
    ):
        raise ValueError("副本端口或叠层不一致")
    for name in ("copper", "occupied"):
        left, right = a["cam"][name], b["cam"][name]
        if left.keys() != right.keys() or any(
            left[k].symmetric_difference(right[k]).area > 1e-6 for k in left
        ):
            raise ValueError("副本铜形不一致 " + name)
    for k in ("drills", "board"):
        if a["cam"][k].symmetric_difference(b["cam"][k]).area > 1e-6:
            raise ValueError("副本板框或孔形不一致")
    delta = drc_diff(a["drc"], b["drc"])
    if (
        delta["added"]
        or delta["resolved"]
        or any(abs(r["improvementMv"]) > 0.02 for r in electrical(ar, br))
    ):
        raise ValueError("副本基线与当前板的 DRC 或负载电压不同")


@contextmanager
def replica(opt, meta):
    with tempfile.TemporaryDirectory(prefix="jlc-repair-trial-") as temp:
        root = Path(temp)
        marker = root / "Trial.eprj3"
        marker.write_text(
            json.dumps(
                dict(
                    name="Trial",
                    uuid=uuid.uuid4().hex,
                    format="folder",
                    boards=[],
                    config={},
                )
            )
        )
        (root / "pcb").mkdir()
        (root / "pcb/Active.epcb2").write_text(meta["source"], encoding="utf-8")
        sid = cli(opt.cli, "open", "--headless", "--path", marker)["sessionId"]
        try:
            local = SimpleNamespace(cli=opt.cli, session=sid, spec=opt.spec, map=None)
            deadline = time.monotonic() + 40
            while not any(
                p["uuid"] == meta["documentUuid"]
                for p in invoke(
                    local, "return await eda.dmt_Pcb.getAllPcbsInfo() || [];"
                )
            ):
                if time.monotonic() > deadline:
                    raise RuntimeError("预演副本无法加载当前 PCB")
                time.sleep(0.3)
            ready = invoke(
                local,
                "const t=await eda.dmt_EditorControl.openDocument(__CLI__.args.id);"
                "return await eda.dmt_EditorControl.waitForDocumentReady(t,20000);",
                dict(id=meta["documentUuid"]),
            )
            if not ready:
                raise RuntimeError("预演文档未就绪")
            yield local
        finally:
            cli(opt.cli, "session", "close", "--session", sid)


def edit_args(option, source):
    return {**option, "op": option["action"], "expectedSource": source}


def foreign_copper_changes(left, right, net):
    from shapely.geometry import GeometryCollection

    changes = []
    empty = GeometryCollection()
    for layer in left["occupied"]:
        a = left["occupied"][layer].difference(left["copper"].get((net, layer), empty))
        b = right["occupied"][layer].difference(
            right["copper"].get((net, layer), empty)
        )
        area = a.symmetric_difference(b).area
        if area > 0.00001:
            changes.append(dict(layer=layer, changedAreaMm2=area))
    return changes


def assess(base, changed, net, predictions=None):
    meta, before = base
    next_meta, after = changed
    drc = drc_diff(meta["drc"], next_meta["drc"])
    cam = changes(
        meta["cam"]["dfmIssues"], next_meta["cam"]["dfmIssues"], PCB["canonical"]
    )
    rows = electrical(before, after, predictions)
    foreign = foreign_copper_changes(meta["cam"], next_meta["cam"], net)
    reasons = []
    if foreign:
        reasons.append("修改使其他网络或未标记铜的生产铜形发生变化")
    if drc["added"] or cam["added"]:
        reasons.append("出现新的原生 DRC 或生产 DFM 问题")
    if not any(r["improvementMv"] > 0.001 for r in rows):
        reasons.append("负载实得电压未见改善")
    for r in rows:
        if r["improvementMv"] < -max(0.001, r["meshSensitivitySumMv"]) or (
            r["beforeStatus"] == "passed" and r["afterStatus"] != "passed"
        ):
            reasons.append(r["id"] + " 电压下降或跨过门限")
        if predictions is not None and abs(r["estimateErrorMv"]) > max(
            0.02, r["meshSensitivitySumMv"]
        ):
            reasons.append(r["id"] + " 复验电压与确认的预演不符")
    return dict(
        drc=drc, dfm=cam, loads=rows, foreignCopperChanges=foreign, reasons=reasons
    )


def trial_option(opt, base, candidate):
    alternatives = candidate.pop("alternativeEdits", [])
    attempts = []
    for variant in [candidate, *alternatives]:
        option = dict(variant, available=False)
        try:
            with replica(opt, base[0]) as local:
                trial = measure(local)
                verify_replica(base, trial)
                edit = require_ok(
                    mutation(local, edit_args(variant, trial[0]["source"]))
                )
                checked = assess(base, measure(local), variant["net"])
                option.update(
                    available=not checked["reasons"],
                    estimates=checked["loads"],
                    trialDrc=checked["drc"],
                    ipcViaNet=edit.get("ipcViaNet"),
                    trialDfm=checked["dfm"],
                    foreignCopperChanges=checked["foreignCopperChanges"],
                    reasons=checked["reasons"],
                )
        except (ValueError, OSError, KeyError, RuntimeError) as exc:
            option["reasons"] = [str(exc)]
        if option["available"]:
            break
        attempts.append(
            {
                k: option[k]
                for k in ("id", "xMm", "yMm", "reasons", "trialDrc", "estimates")
                if k in option
            }
        )
    option["rejectedTrials"] = attempts
    return option


def plan(opt):
    base = measure(opt)
    meta, report = base
    candidates = runpy.run_path(str(HERE / "plane-repair-options.py"))["candidates"](
        report, meta
    )
    options = [trial_option(opt, base, candidate) for candidate in candidates]
    if source_hash(invoke(opt, INSPECT)["source"]) != source_hash(meta["source"]):
        raise ValueError("制作方案期间原 PCB 已改变，请重新预演")
    missing = [
        {
            "net": net,
            "action": action,
            "reason": "未找到有足够几何证据且可安全编辑的位置",
        }
        for net in POWER["validate"](report["inputSpec"])
        for action in ("widen", "thermal", "via")
        if not any(o["net"] == net and o["action"] == action for o in options)
    ]
    data = dict(
        schemaVersion=1,
        projectPath=str(opt.project),
        documentUuid=meta["documentUuid"],
        sourceSha256=source_hash(meta["source"]),
        spec=report["inputSpec"],
        baseline=brief(*base),
        assumptions=POWER["ASSUMPTIONS"],
        options=options,
        unavailable=missing,
        byLoad={
            load["id"]: [
                dict(
                    optionId=o["id"], action=o["action"], available=o["available"], **r
                )
                for o in options
                for r in o.get("estimates", [])
                if r["id"] == load["id"]
            ]
            for load in report["loads"]
        },
    )
    return dict(sha256=digest(data), plan=data)


def store(path, data, exclusive=False):
    payload = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False)
    if exclusive:
        with path.open("x", encoding="utf-8") as file:
            file.write(payload + "\n")
    else:
        with tempfile.NamedTemporaryFile(
            "w", dir=path.parent, delete=False, encoding="utf-8"
        ) as file:
            file.write(payload + "\n")
        os.replace(file.name, path)


def apply(opt):
    envelope = json.loads(opt.plan.read_text())
    data = envelope["plan"]
    if (
        digest(data) != opt.confirm
        or opt.confirm != envelope.get("sha256")
        or data.get("schemaVersion") != 1
    ):
        raise ValueError("确认摘要不匹配")
    option = next(
        (o for o in data["options"] if o["id"] == opt.option and o["available"]), None
    )
    if not option or str(opt.project) != data["projectPath"]:
        raise ValueError("选项不可用或目标工程不同")
    with tempfile.TemporaryDirectory() as tmp:
        opt.spec = Path(tmp) / "case.json"
        store(opt.spec, data["spec"])
        base = measure(opt)
        meta, _ = base
        if (
            meta["documentUuid"] != data["documentUuid"]
            or source_hash(meta["source"]) != data["sourceSha256"]
        ):
            raise ValueError("PCB 已改变或活动文档不同，请重新预演")
        delta = drc_diff(data["baseline"]["drc"], meta["drc"])
        if (
            delta["added"]
            or delta["resolved"]
            or any(
                abs(x["improvementMv"]) > 0.02
                for x in electrical(data["baseline"], base[1])
            )
        ):
            raise ValueError("当前 DRC 或电气基线与预演不符")
        record = dict(
            status="starting",
            optionId=option["id"],
            documentUuid=meta["documentUuid"],
            confirm=opt.confirm,
        )
        store(opt.out, record, True)
        backup = opt.out.with_name(opt.out.name + ".before.epcb2")
        with backup.open("x", encoding="utf-8") as file:
            file.write(meta["source"])
        record.update(backup=backup.name, status="editing")
        store(opt.out, record)
        undo = None
        save_attempted = False
        try:
            result = mutation(opt, edit_args(option, meta["source"]))
            undo = result.get("undo")
            record["undo"] = undo
            record["ipcViaNet"] = result.get("ipcViaNet")
            record["rebuild"] = result.get("rebuild")
            store(opt.out, record)
            require_ok(result)
            if not undo:
                raise ValueError("编辑器未返回可撤销的修改记录")
            after = measure(opt)
            predictions = {r["id"]: r["predictedV"] for r in option["estimates"]}
            check = assess(base, after, option["net"], predictions)
            record.update(**check, before=brief(*base), after=brief(*after))
            if check["reasons"]:
                raise ValueError("；".join(check["reasons"]))
            save_attempted = True
            require_ok(
                mutation(
                    opt,
                    dict(
                        op="save",
                        documentUuid=meta["documentUuid"],
                        expectedSource=after[0]["source"],
                    ),
                )
            )
            record["status"] = "saved"
        except (RuntimeError, ValueError, OSError, KeyError) as exc:
            record.update(error=str(exc), status="recovery-required")
            try:
                if undo:
                    require_ok(
                        mutation(
                            opt,
                            dict(
                                op="rollback",
                                documentUuid=meta["documentUuid"],
                                undo=undo,
                            ),
                        )
                    )
                restored = measure(opt)
                verify_replica(base, restored)
                if save_attempted:
                    require_ok(
                        mutation(
                            opt,
                            dict(
                                op="save",
                                documentUuid=meta["documentUuid"],
                                expectedSource=restored[0]["source"],
                            ),
                        )
                    )
                record["status"] = "rolled-back"
            except (RuntimeError, ValueError, OSError, KeyError) as recovery:
                record["rollbackError"] = str(recovery)
            store(opt.out, record)
            raise
        store(opt.out, record)
        return record


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cli", default=os.environ.get("LCEDA_CLI", "lceda-pro"))
    ap.add_argument("--session", required=True)
    modes = ap.add_subparsers(dest="mode", required=True)
    preview, commit = modes.add_parser("plan"), modes.add_parser("apply")
    for cmd in (preview, commit):
        cmd.add_argument("--project", type=Path, required=True)
        cmd.add_argument("--out", type=Path, required=True)
    preview.add_argument("--spec", type=Path, required=True)
    commit.add_argument("--plan", type=Path, required=True)
    commit.add_argument("--option", required=True)
    commit.add_argument("--confirm", required=True)
    opt = ap.parse_args()
    opt.map = None
    opt.project = opt.project.resolve(strict=True)
    try:
        if opt.out.exists():
            raise ValueError("请选择新的输出文件名")
        verify_session(opt)
        if opt.mode == "plan":
            result = plan(opt)
            store(opt.out, result, True)
            print(result["sha256"], len(result["plan"]["options"]), str(opt.out))
        else:
            result = apply(opt)
            print(result["status"], str(opt.out))
    except (RuntimeError, ValueError, OSError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
