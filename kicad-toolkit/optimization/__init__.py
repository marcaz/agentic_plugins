"""Generate and evaluate independent alternatives against an immutable baseline."""
from collections import defaultdict
from itertools import islice
import math
from pathlib import Path
import tempfile
import time

from core import copy_project, digest, fingerprint, geometry_hash, load, require, stage


def settings(options):
    require(isinstance(options, dict), "Constraints must be an object")
    unknown = options.keys() - {"nets","protected_nets","movable","layers","objective",
                                "max_candidates","max_rounds","max_added_length_mm","max_added_vias"}
    require(not unknown, f"Unknown constraints {sorted(unknown)}")
    limits = {"max_candidates": 3, "max_added_length_mm": 25, "max_added_vias": 2,
              "protected_nets": [], "movable": [], **options}
    require(type(limits["max_candidates"]) is int and 1 <= limits["max_candidates"] <= 100,
            "Choose 1 to 100 candidates")
    rounds = limits.get("max_rounds", 1)
    require(type(rounds) is int and 1 <= rounds <= 32, "Choose 1 to 32 rounds")
    require(limits.get("objective") in (None,"opens","violations","vias","length","tracks"),
            "Unknown objective")
    length = limits["max_added_length_mm"]
    require(type(length) in (float,int) and math.isfinite(length) and length >= 0,
            "Expected a nonnegative length budget")
    require(type(limits["max_added_vias"]) is int and limits["max_added_vias"] >= 0,
            "Expected a nonnegative via count")
    if "layers" in limits:
        require(isinstance(limits["layers"],list) and limits["layers"]
                and all(type(n) is int for n in limits["layers"]), "Expected copper layer IDs")
    for key in ("nets", "protected_nets", "movable"):
        if key in limits:
            require(isinstance(limits[key],list) and all(isinstance(n,str) and n.strip() for n in limits[key]),
                    f"Expected a list of exact names for {key}")
    require("nets" not in limits or limits["nets"], "Empty net selection")
    require(not set(limits.get("nets", [])) & set(limits["protected_nets"]), "Protected net requested")
    return limits


def usable(net, limits):
    return net and net not in limits["protected_nets"] and ("nets" not in limits or net in limits["nets"])


def cleanup(board, report, limits):
    """Propose exact straight merges first. Offer bounded shortcuts only on selected nets."""
    ends = defaultdict(list)
    by_id = {}
    anchors = set()
    for fp in board.GetFootprints():
        anchors.update(tuple(p.GetPosition()) for p in fp.Pads())
    for item in board.GetTracks():
        if item.GetClass() == "PCB_VIA":
            anchors.add(tuple(item.GetPosition()))
        name = item.GetNetname()
        if not usable(name, limits) or item.IsLocked() or item.GetParentGroup():
            continue
        uid = item.m_Uuid.AsString()
        by_id[uid] = item
        if item.GetClass() != "PCB_TRACK":
            continue
        if "layers" in limits and item.GetLayer() not in limits["layers"]:
            continue
        a, b = tuple(item.GetStart()), tuple(item.GetEnd())
        if a != b:
            for x,y in ((a,b),(b,a)):
                ends[name,item.GetLayer(),x].append((uid,y,item.GetWidth()))
    objective = limits.get("objective")
    if objective in ("vias", "violations") and "nets" in limits:
        for v in report["violations"]:
            if v["type"] not in ("via_dangling", "track_dangling"):
                continue
            for i in v["items"]:
                item = by_id.get(i["uuid"])
                if item and (objective != "vias" or item.GetClass() == "PCB_VIA"):
                    yield dict(net=item.GetNetname(), objective=objective, edits={i["uuid"]:[]})
    for (net,layer,p), connections in sorted(ends.items()):
        if len(connections) != 2 or p in anchors:
            continue
        (u,a,w), (v,b,w2) = sorted(connections)
        if w != w2 or u == v or a == b:
            continue
        x,y = a[0]-p[0], a[1]-p[1]
        r,s = b[0]-p[0], b[1]-p[1]
        if x*s == y*r and x*r+y*s < 0 and objective in (None, "tracks"):
            yield dict(net=net, objective="tracks", edits={u:[list(a),list(b)], v:[]})
        elif objective == "length" and "nets" in limits and x*s != y*r:
            dx,dy = abs(b[0]-a[0]),abs(b[1]-a[1])
            if not dx or not dy or dx == dy:
                yield dict(net=net, objective="length", edits={u:[list(a),list(b)], v:[]})


def proposals(board, report, constraints):
    limits = settings(constraints)
    objective = limits.get("objective")
    require(objective in (None,"opens","violations","vias","length","tracks"), "Unknown objective")
    if limits.get("movable"):
        from placement import propose
        yield from propose(board,report,limits)
    if report["unconnected_items"] and objective in (None, "opens"):
        from routing import propose
        yield from propose(board,report,limits)
        return
    yield from cleanup(board,report,limits)


def score(m):
    return (m["opens"],m["violations"],m["vias"],m["length_mm"],m["tracks"])


def review_hash(plan, limits):
    return digest([dict((k,v) for k,v in plan.items() if k != "review_hash"), settings(limits)])


def optimize(source, constraints, out=None, plans=None):
    """Replan after each accepted change. Never apply a stale batch to a board."""
    limits = settings(constraints)
    rounds = limits.get("max_rounds", 1)
    if rounds == 1 or plans is not None:
        return _round(source, limits, out, plans)
    start = time.perf_counter()
    source = Path(source).resolve(strict=True)
    expected = fingerprint(source)
    if out:
        out = Path(out).resolve()
        require(not out.exists() and not out.is_relative_to(source.parent),
                "Output must be a new directory outside the source project")
    with tempfile.TemporaryDirectory(prefix="ki-rounds-") as root:
        current = source
        steps = []
        remaining = dict(limits)
        cached = {"hash":expected}
        for i in range(rounds):
            step = _round(current, remaining, Path(root)/str(i), None, cached)
            if not steps:
                before = step["before"]
            steps.append(step)
            if step["status"] != "accepted":
                break
            current = Path(step.pop("candidate"))
            after = step["after"]
            for key, metric in (("max_added_length_mm","length_mm"),("max_added_vias","vias")):
                remaining[key] = max(0, limits[key] - max(0, after[metric] - before[metric]))
            remaining["objective"] = step["plan"]["objective"]
            if remaining["objective"] == "opens" and not after["opens"]:
                break
        require(fingerprint(source) == expected, "Source changed during search")
        if current == source:
            return steps[0]
        require(fingerprint(current) == cached["hash"], "Validated intermediate project changed")
        result = dict(status="accepted", before=before, after=steps[-1]["after"],
                      source_hash=expected, geometry_hash=steps[-1]["geometry_hash"],
                      rounds=steps, plan=None, seconds=round(time.perf_counter()-start,3))
        if out:
            exported = copy_project(current,out)
            require(fingerprint(exported) == cached["hash"], "Export verification failed")
            result["candidate"] = str(exported)
        return result


def _round(source, constraints, out, plans, cached=None):
    """One bounded search round. Only the winning validated copy may be exported."""
    from validation import check, metrics, validate
    start = time.perf_counter()
    source = Path(source).resolve(strict=True)
    limits = settings(constraints)
    expected = fingerprint(source)
    if out:
        out = Path(out).resolve()
        require(not out.exists() and not out.is_relative_to(source.parent),
                "Output must be a new directory outside the source project")
    with tempfile.TemporaryDirectory(prefix="ki-repair-") as root:
        base = copy_project(source, Path(root)/"base")
        require(fingerprint(base) == expected, "Source changed while copying")
        require(cached is None or cached["hash"] == expected, "Validated intermediate project changed")
        report = cached["report"] if cached and "report" in cached else check(base)
        board = load(base)
        before = metrics(base, report)
        candidates = plans if plans is not None else proposals(board,report,limits)
        trials, seen, best = [],set(),None
        for plan in islice(candidates, limits["max_candidates"]):
            identity = digest(plan)
            if identity in seen:
                continue
            seen.add(identity)
            index = len(trials)
            trial = dict(index=index, net=plan["net"], objective=plan["objective"], accepted=False)
            trials.append(trial)
            if plan.get("source_hash",expected) != expected:
                trial["reasons"] = ["Stale project"]
                continue
            target = copy_project(base,Path(root)/str(index))
            try:
                signature = stage(target,plan,limits)
            except (ValueError, KeyError) as error:
                trial["reasons"] = [str(error)]
                continue
            checked_hash = fingerprint(target)
            after_report = check(target)
            verdict = validate(base,target,report,after_report,plan,limits)
            trial.update(accepted=verdict["accepted"], reasons=verdict["reasons"], after=verdict["after"])
            if trial["accepted"]:
                rank = score(trial["after"])
                if best is None or rank < best[0]:
                    best = (rank, target, trial, plan, signature, after_report, checked_hash)
                    if cached is not None:
                        break
        require(fingerprint(source) == expected, "Source changed during search")
        result = dict(status="rejected", source_hash=expected, trials=trials, plan=None,
                      before=before, after=before, geometry_hash=geometry_hash(board))
        if best:
            _, target, trial, plan, signature, after_report, checked_hash = best
            require(fingerprint(target) == checked_hash, "Validated project changed")
            if cached is not None:
                cached.update(hash=checked_hash, report=after_report)
            result.update(status="accepted", after=trial["after"], selected=trial["index"],
                          plan=dict(plan,source_hash=expected), geometry_hash=signature)
            if cached is None:
                result["plan"]["review_hash"] = review_hash(result["plan"], limits)
            if out:
                exported = copy_project(target,out)
                require(fingerprint(exported) == checked_hash, "Export verification failed")
                result["candidate"] = str(exported)
        else:
            result["reason"] = "No passing improvement" if trials else "No supported proposal within scope"
        result["seconds"] = round(time.perf_counter()-start,3)
        return result
