"""Read a live LCEDA-Pro four/six-layer PCB and screen controlled nets and DC rails."""

import argparse
import hashlib
import json
import math
import os
import runpy
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCALE = {"mil": 0.0254, "mm": 1, "um": 0.001, "µm": 0.001}
ASSUMPTIONS = {
    "impedance": "二维准静态均匀截面，以实际叠层 Dk、铜厚、线宽及实测边到边间距求解。参考平面按 Gerber 与 IPC 识别，并检查走线投影及横向一倍介质厚度的铜覆盖。模型采用理想矩形导体、无限延伸的平面和标称介质，忽略蚀刻梯形、粗糙度、频散、损耗、未配置的同层邻铜及过孔/焊盘的三维场。阻焊按各段记录的来源均匀覆盖。",
    "power": "单电源轨静态供电方向。恒定铜温、均匀矩形截面、电阻性直线和已声明孔壁厚度的贯通孔，同电位理想源与恒流负载，焊盘按理想连接点处理。电源源阻抗、地回路、接触电阻、温升和瞬态响应需另行建模。",
}


def rules(data):
    if not isinstance(data, dict) or set(data) - {"power", "impedance"}:
        raise ValueError("项目输入只接受 impedance 和 power 两组规格")
    result = {}
    for kind in ("power", "impedance"):
        rows = data.get(kind, [])
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError(kind + " 须为规则对象数组")
        result[kind] = rows
    if not any(result.values()):
        raise ValueError("需指定至少一个待检网络及目标")
    return result


def nets(spec):
    names = set()
    for row in spec:
        group = row.get("pair") or [row.get("net")]
        if not isinstance(group, list) or not all(
            isinstance(n, str) and n for n in group
        ):
            raise ValueError("网络名称或差分对无效")
        names.update(group)
    return sorted(names)


def pair_rule(rule, native):
    rule = dict(rule)
    if sum(key in rule for key in ("net", "pair", "nativePair")) != 1:
        raise ValueError("请选择单端网络、显式差分对或原生差分对名中的一种")
    pairs = {p["name"]: (p["positiveNet"], p["negativeNet"]) for p in native}
    if "nativePair" in rule:
        if rule["nativePair"] not in pairs:
            raise ValueError("原生差分对不存在")
        rule["pair"] = list(pairs[rule["nativePair"]])
    names = nets([rule])
    if rule.get("referenceNet") in names:
        raise ValueError("参考网络与信号网络相同")
    for name, members in pairs.items():
        if not set(members).intersection(names):
            continue
        if len(names) == 1:
            if rule.get("mode") != "singleEnded":
                raise ValueError(
                    f"该网络属于原生差分对 {name}，请使用差分对，或显式指定 mode=singleEnded"
                )
        elif set(names) != set(members):
            raise ValueError(f"所选网络与原生差分对 {name} 成员不一致")
    return rule


def terminals(rule, pads):
    result = dict(rule)
    for kind in ("sources", "loads"):
        pins = []
        for terminal in rule.get(kind, []):
            t = dict(terminal)
            if "ref" in t or "pin" in t:
                found = [
                    p
                    for p in pads
                    if p["net"] == rule["net"]
                    and p["ref"] == t.get("ref")
                    and str(p["pin"]) == str(t.get("pin"))
                ]
                if len(found) != 1:
                    raise ValueError(
                        "源或负载未唯一对应到该网络的焊盘 "
                        + str((t.get("ref"), t.get("pin")))
                    )
                pad = found[0]
                for k in ("x", "y", "layer"):
                    if k in t and not math.isclose(t[k], pad[k], abs_tol=1e-6):
                        raise ValueError("端口位置与焊盘不符 " + k)
                    t[k] = pad[k]
                t.setdefault("id", pad["id"])
            pins.append(t)
        result[kind] = pins
    return result


def inspect(options, report):
    raw = options.spec.read_bytes()

    def invalid_constant(value):
        raise ValueError(f"无效的 JSON 数值 {value}")

    spec = rules(json.loads(raw, parse_constant=invalid_constant))
    report["inputSpec"] = spec
    report["specSha256"] = hashlib.sha256(raw).hexdigest()
    power = nets(spec["power"])
    named = [r["nativePair"] for r in spec["impedance"] if "nativePair" in r]
    wanted = sorted(
        set(nets([r for r in spec["impedance"] if "nativePair" not in r]) + power)
    )
    snapshot = runpy.run_path(str(HERE / "repair-pcb.py"))["invoke"](
        options,
        (HERE / "read-integrity.js").read_text(encoding="utf-8"),
        {
            "nets": wanted,
            "powerNets": power,
            "needCam": bool(spec["impedance"]),
            "nativePairNames": named,
        },
    )
    stack = snapshot["stack"]
    scale = SCALE[stack["unit"]]
    copper = sorted(
        (r for r in stack["layers"] if r["kind"] == "copper"), key=lambda r: r["zIndex"]
    )
    report.update(
        documentUuid=snapshot["documentUuid"],
        stack=stack,
        layerCount=len(copper),
        copperLayers=[
            {
                "id": r["layerId"],
                "name": r["layerName"],
                "thicknessMm": r["thickness"] * scale
                if isinstance(r.get("thickness"), (int, float))
                else None,
            }
            for r in copper
        ],
        geometryCounts={
            k: len(snapshot[k]) for k in ("lines", "vias", "pads", "unsupported")
        },
    )
    if len(copper) not in (4, 6):
        raise ValueError("本检查支持 4 层和 6 层，当前铜层数 " + str(len(copper)))
    files = snapshot.pop("cam")
    if spec["impedance"]:
        valid = []
        for rule in spec["impedance"]:
            try:
                valid.append(pair_rule(rule, snapshot["nativePairs"]))
            except (KeyError, ValueError, TypeError) as exc:
                report["impedance"].append(
                    {
                        "status": "incomplete",
                        "rule": rule,
                        "reason": str(exc),
                        "sections": [],
                    }
                )
        report["nativePairs"] = snapshot["nativePairs"]
        error = snapshot["camError"]
        evidence = [{} for _ in valid]
        if files:
            try:
                checker = runpy.run_path(str(HERE / "integrity-reference.py"))[
                    "plane_checks"
                ]
                evidence, report["cam"] = checker(snapshot, valid, files)
            except (
                ImportError,
                ValueError,
                KeyError,
                RuntimeError,
                TypeError,
                ArithmeticError,
                OSError,
            ) as err:
                error = str(err)
        if error:
            report["camError"] = error
        solver = runpy.run_path(str(HERE / "integrity-impedance.py"))["analyze"]
        for rule, proof in zip(valid, evidence):
            snapshot["referenceEvidence"] = proof
            (group,) = solver(snapshot, [rule])
            group["referenceNet"] = rule.get("referenceNet")
            group["referenceEvidence"] = proof
            report["impedance"].append(group)
    if spec["power"]:
        solver = runpy.run_path(str(HERE / "integrity-power.py"))["analyze"]
        for row in spec["power"]:
            try:
                report["power"].extend(
                    solver(snapshot, [terminals(row, snapshot["pads"])])
                )
            except (ValueError, KeyError, TypeError) as e:
                report["power"].append(
                    {
                        "net": row.get("net"),
                        "status": "incomplete",
                        "findings": [{"code": "terminal", "message": str(e)}],
                    }
                )
    # Include both incomplete and out-of-budget locations even on a partially modeled net.
    pending = bool(report.get("camError"))
    issues = False
    for kind in ("impedance", "power"):
        for group in report[kind]:
            states = {group["status"]}
            if kind == "impedance":
                states.update(r["status"] for r in group["sections"])
            pending |= "incomplete" in states
            issues |= "issues" in states
    report["hasLimitViolations"] = issues
    report["hasIncompleteChecks"] = pending
    report["status"] = "incomplete" if pending else "issues" if issues else "passed"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cli", default=os.environ.get("LCEDA_CLI", "lceda-pro"))
    ap.add_argument("--session", required=True)
    ap.add_argument("--spec", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    opt = ap.parse_args()
    if opt.out.exists():
        raise FileExistsError(opt.out)
    report = {
        "status": "incomplete",
        "coordinateUnit": "mm",
        "impedance": [],
        "power": [],
        "assumptions": ASSUMPTIONS,
    }
    try:
        inspect(opt, report)
    except Exception as exc:
        report.update(status="incomplete", hasIncompleteChecks=True, error=str(exc))
    with opt.out.open("x", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False, allow_nan=False)
    print(
        json.dumps(
            {
                k: report[k]
                for k in (
                    "documentUuid",
                    "layerCount",
                    "status",
                    "hasLimitViolations",
                    "hasIncompleteChecks",
                    "error",
                )
                if k in report
            },
            ensure_ascii=False,
        )
    )
    return {"passed": 0, "issues": 1, "incomplete": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
