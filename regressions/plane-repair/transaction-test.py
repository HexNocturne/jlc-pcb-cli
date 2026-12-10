"""Simulate a lost save response after an actual native write, then reopen and verify recovery."""

import argparse
import json
import runpy
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
FIXTURE = runpy.run_path(str(HERE / "run.py"))
REPAIR = runpy.run_path(str(HERE.parents[1] / "scripts/repair-plane-power.py"))
CLI = FIXTURE["CLI"]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cli", required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    folder = args.out.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    case = folder / "board"
    sid, project, spec = FIXTURE["make_thermal"](args.cli, case)
    try:
        before = FIXTURE["inspect"](args.cli, sid, case, "baseline")
        initial, _ = FIXTURE["live_loads"](args.cli, sid, case, "baseline", spec)
        plan_path = folder / "plan.json"
        code, envelope, detail = FIXTURE["repair"](
            args.cli,
            sid,
            project,
            "plan",
            plan_path,
            "--spec",
            case / "repair-spec.json",
        )
        assert code == 0, detail
        (option,) = [
            o
            for o in envelope["plan"]["options"]
            if o["available"] and o["action"] == "thermal"
        ]
        opt = SimpleNamespace(
            cli=args.cli,
            session=sid,
            project=project.resolve(),
            plan=plan_path,
            confirm=envelope["sha256"],
            option=option["id"],
            out=folder / "rollback.json",
            map=None,
        )
        native = REPAIR["mutation"]
        saves = []

        def lose_first_save_reply(opts, request):
            result = native(opts, request)
            if request["op"] == "save":
                assert result["ok"], result
                saves.append(True)
                if len(saves) == 1:
                    raise RuntimeError("Injected loss of a successful save reply")
            return result

        REPAIR["apply"].__globals__["mutation"] = lose_first_save_reply
        try:
            REPAIR["apply"](opt)
        except RuntimeError as error:
            assert str(error) == "Injected loss of a successful save reply", str(error)
        else:
            raise AssertionError("An unacknowledged save must initiate recovery")
        finally:
            REPAIR["apply"].__globals__["mutation"] = native
        journal = json.loads(opt.out.read_text())
        assert journal["status"] == "rolled-back" and len(saves) == 2, journal
        FIXTURE["geometry_unchanged"](
            before, FIXTURE["inspect"](args.cli, sid, case, "restored")
        )
    finally:
        CLI(args.cli, "session", "close", "--session", sid)
    sid = FIXTURE["reopen"](args.cli, project, before["uuid"])
    try:
        FIXTURE["geometry_unchanged"](
            before, FIXTURE["inspect"](args.cli, sid, case, "reopened")
        )
        final, _ = FIXTURE["live_loads"](args.cli, sid, case, "reopened", spec)
        for name, baseline in initial.items():
            assert abs(final[name] - baseline) <= 0.00002, (initial, final)
    finally:
        CLI(args.cli, "session", "close", "--session", sid)
    REPAIR["store"](
        folder / "verified.json",
        dict(
            status=journal["status"],
            nativeSaves=len(saves),
            beforeV=initial,
            reopenedV=final,
            drc=before["drc"]["total"],
        ),
    )
    print(
        "Saved edit recovered after simulated reply loss; native CAM, DRC and load voltage verified."
    )


if __name__ == "__main__":
    main()
