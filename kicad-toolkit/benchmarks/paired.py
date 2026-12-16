"""Offline batch benchmark. Run with KiCad Python from the toolkit root."""

import argparse
import json
import subprocess
from collections import Counter
from pathlib import Path
from statistics import median
from time import perf_counter

import pcbnew as k

import core
import electrical
import geometry
import routing
import validation
from routing.dense import _links, candidates
from routing.paired import check_terminals, route_group


def _copper(t):
    if t.GetClass() == "PCB_VIA":
        return t.GetNetname(), tuple(t.GetPosition()), t.GetWidth(k.F_Cu), t.GetDrillValue()
    return t.GetNetname(), tuple(t.GetStart()), tuple(t.GetEnd()), t.GetWidth(), int(t.GetLayer())


def additions(before, after, nets):
    original = Counter(map(_copper, before.GetTracks()))
    changes = {n: {"net": n, "add": [], "vias": []} for n in nets}
    for t in after.GetTracks():
        s = _copper(t)
        if original[s]:
            original[s] -= 1
            continue
        core.require(s[0] in changes, "Unexpected net")
        c = changes[s[0]]
        if len(s) == 4:
            c["vias"].append({"at": list(s[1]), "diameter": s[2], "drill": s[3]})
        else:
            c["add"].append({"points": [list(s[1]), list(s[2])], "width": s[3], "layer": s[4]})
    core.require(not +original, "Missing existing copper")
    return [c for c in changes.values() if c["add"] or c["vias"]]


def _pilot(config, path, root, board, baseline):
    request = dict(config["pilot_settings"], path=str(path), nets=config["nets"], baseline=baseline)
    script = Path(config["fork"]) / "tools" / "paired_offline.py"
    with (root / "pilot.log").open("w") as log:
        subprocess.run(
            [config["pilot_python"], "-B", str(script.resolve())],
            input=json.dumps(request),
            text=True,
            cwd=root,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=config.get("timeout", 120),
            check=True,
        )
    data = json.loads((root / "routes.json").read_text())
    rows = data.pop("routes")
    core.require([r["net"] for r in rows] == config["nets"], "Missing or unexpected Pilot net")

    def nm(mm):
        return round(mm * 1_000_000)

    changes = []
    for row in rows:
        net = row["net"]
        if not row.get("ok"):
            data.setdefault("failed", []).append(net)
            continue
        add, vias = [], []
        for t in row["segments"]:
            core.require(t["net"] == net, "Unexpected segment net")
            add.append(
                {
                    "points": [list(map(nm, t[key])) for key in ("start_mm", "end_mm")],
                    "width": nm(t["width_mm"]),
                    "layer": board.GetLayerID(t["layer"]),
                }
            )
        for v in row["vias"]:
            core.require(v["net"] == net, "Unexpected via net")
            vias.append(
                {
                    "at": [nm(v["x_mm"]), nm(v["y_mm"])],
                    "diameter": nm(v["size_mm"]),
                    "drill": nm(v["drill_mm"]),
                }
            )
        if add or vias:
            changes.append({"net": net, "add": add, "vias": vias})
    return changes, data


def complete(board, report, nets):
    """Check all pad islands, plus dangling copper reported by KiCad."""
    components = validation._components(board)
    repeated = validation._repeated_pads(board)
    pads = list(board.GetPads())
    for name in nets:
        group = [
            components[validation._identity(p, repeated)] for p in pads if p.GetNetname() == name
        ]
        if len(group) < 2 or len(set(group)) != 1:
            return False
    return not any(
        f"[{n}]" in item["description"]
        for u in report["unconnected_items"]
        for item in u["items"]
        for n in nets
    )


def trial(config, engine, root, baseline=False):
    nets = config["nets"]
    core.require(len(nets) >= 2 and len(nets) == len(set(nets)), "Expected distinct nets")
    path = core.copy_project(config["path"], root / "input")
    snapshot = config["hash"]
    core.require(core.fingerprint(path) == snapshot, "Stale fixture")
    limits = dict(config["limits"], nets=nets, strategy="reroute", reroute_nets=nets)
    limits["layer_penalties"] = {int(l): v for l, v in limits.get("layer_penalties", {}).items()}
    before = validation.check(path)
    board = core.load(path)
    start = perf_counter()
    if engine == "pilot":
        if not baseline:
            check_terminals(board, nets)
        changes, details = _pilot(config, path, root, board, baseline)
    else:
        out = core.load(path)
        if baseline:
            links = _links(out, before, limits, limits["layers"])
            budget = routing._Budget(limits)
            with geometry.copper_search():
                for link in links:
                    geo = geometry.routing_snapshot(routing._RoutingView(out))
                    plan = next(candidates(out, before, limits, geo, budget, [link]), None)
                    if plan:
                        core.apply(out, plan, limits)
            details = {"mode": "independent"}
        else:
            details = route_group(out, before, limits, nets[:2], **config["dimensions"])
        changes = additions(board, out, nets)
    row = {
        "status": "failed",
        "route": perf_counter() - start,
        "details": details,
        "hash": snapshot,
    }
    if changes:
        plan = {
            "version": 2,
            "net": changes[0]["net"],
            "changes": changes,
            "objective": "opens",
            "source_hash": snapshot,
        }
        (root / "plan.json").write_text(json.dumps(plan, indent=2))
        dest = core.copy_project(path, root / "candidate")
        core.stage(dest, plan, limits)
        after = validation.check(dest)
        (root / "check.json").write_text(json.dumps(after))
        review = validation.validate(path, dest, before, after, plan, limits)
        row["review"] = review
        new = core.load(dest)
        connected = complete(new, after, nets)
        row["electrical"] = electrical.analyze(new, {"nets": nets})
        if review["accepted"] and connected and not details.get("failed"):
            row["status"] = "paired" if details["mode"] == "coupled" else "degraded"
    core.require(core.fingerprint(config["path"]) == snapshot, "Fixture changed during run")
    row["total"] = perf_counter() - start
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("engine", choices=["pilot", "toolkit"])
    parser.add_argument("output", type=Path)
    parser.add_argument("--baseline", action="store_true")
    args = parser.parse_args()
    config = json.loads(args.fixture.read_text(encoding="utf-8-sig"))
    args.output.mkdir(parents=True, exist_ok=False)
    rows = []
    for i in range(6):
        root = args.output / str(i)
        root.mkdir()
        started = perf_counter()
        try:
            row = trial(config, args.engine, root, args.baseline)
        except (
            ValueError,
            KeyError,
            TypeError,
            OSError,
            RuntimeError,
            subprocess.SubprocessError,
        ) as exc:
            row = {
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
                "elapsed": perf_counter() - started,
            }
        (root / "result.json").write_text(json.dumps(row, indent=2))
        if i:
            rows.append(row)
    paired = [r for r in rows if r["status"] == "paired"]
    print(
        json.dumps(
            {
                "counts": Counter(r["status"] for r in rows),
                "paired_median": median(r["route"] for r in paired) if paired else None,
            }
        )
    )
    if len(paired) != len(rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
