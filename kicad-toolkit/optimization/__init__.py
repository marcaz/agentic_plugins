"""Deterministic bounded search over disposable, validated project snapshots."""
from collections import defaultdict
from contextvars import ContextVar
from concurrent.futures import ThreadPoolExecutor
from itertools import chain, islice
from pathlib import Path
import tempfile
import time

from core import copy_project, digest, fingerprint, geometry_hash, load, require
from optimization.settings import settings
from .evaluation import Search, Snapshot


_route_log = ContextVar("route_log", default=None)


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
    deadline = time.perf_counter() + limits["max_seconds"] if limits["max_seconds"] else None

    def run(planner, **kwargs):
        # A later generator may start after other plans have already had DRC.
        current = limits
        if deadline is not None:
            left = deadline - time.perf_counter()
            if left <= 0:
                return
            current = dict(limits, max_seconds=left)
        yield from planner(board, report, current, **kwargs)

    placement = ()
    if limits["movable"]:
        from placement import propose
        placement = run(propose)
    objective = limits.get("objective")
    if report["unconnected_items"] and objective in (None, "opens"):
        from routing import propose
        logs = _route_log.get()
        stats = {}
        if logs is not None:
            logs.append(stats)
        direct = chain(placement, run(propose, stats=stats))
    else:
        direct = chain(placement, run(cleanup))
    if limits["strategy"] != "reroute" or objective in ("vias", "violations"):
        yield from direct
        return

    # Reserve one slot even when the ordinary planner can fill the whole cap.
    # With a single slot prefer the explicitly requested reroute if available.
    from rerouting import propose as reroute
    cap = limits["max_candidates"]
    first = islice(direct, cap - 1)
    yield from islice(chain(first, run(reroute), direct), cap)


def score(m):
    return (m["opens"], m["violations"], m["vias"], m["length_mm"], m["tracks"])


def review_hash(plan, limits):
    return digest([dict((k,v) for k,v in plan.items() if k != "review_hash"), settings(limits)])


def _remaining(limits, initial, parent, board):
    if parent is initial:
        return limits
    remaining = dict(limits, objective=parent.history[-1]["plan"]["objective"])
    for key, field, scale in (("max_added_length_mm", "length_mm", 1_000_000),
                              ("max_added_vias", "vias", 1)):
        used = round(parent.metrics[field] * scale) - round(initial.metrics[field] * scale)
        left = max(0, round(limits[key] * scale) - max(0, used))
        remaining[key] = left / scale if scale != 1 else left
    if limits.get("per_net"):
        from electrical import measure, remaining_per_net
        remaining["per_net"] = remaining_per_net(limits, initial.copper, measure(board))
    return remaining


def _rank(state):
    # Stable ties retain the original parent and trial order, never worker order.
    objective = state.history[0]["plan"]["objective"]
    field = "length_mm" if objective == "length" else objective
    return (state.metrics[field], score(state.metrics))


def _round(search, initial, parent, plans, slots):
    """Expand one beam member. Keep path metadata out of the public history."""
    start = time.perf_counter()
    parent.verify()
    board = load(parent.path)
    limits = _remaining(search.limits, initial, parent, board)
    if parent is not initial:
        search.profile["cache_hits"] += 1  # Already checked when this snapshot won.
        limits["max_candidates"] = slots
    candidates = plans
    if plans is None:
        planner_limits = limits
        if search.deadline is not None:
            planner_limits = dict(limits, max_seconds=max(0, search.deadline - time.perf_counter()))
        candidates = proposals(board, parent.report, planner_limits)
    trials = []
    step = dict(source_hash=parent.key, before=parent.metrics, trials=trials)
    children = []
    keep = limits["beam_width"] if search.multi else 1
    rank = _rank if search.multi else lambda s: score(s.metrics)
    for trial, plan, snapshot in search.evaluate(parent, limits, candidates, trials):
        if any(s.key == snapshot.key for s in children):
            search.discard(snapshot.path)
            continue
        selected = dict(plan, source_hash=parent.key)
        if not search.multi and selected.get("version", 1) == 1:
            selected["review_hash"] = review_hash(selected, limits)
        else:
            selected.pop("review_hash", None)
        win = dict(step, status="accepted", after=snapshot.metrics, selected=trial["index"],
                   plan=selected, geometry_hash=snapshot.signature)
        snapshot.history = parent.history + [win]
        children.append(snapshot)
        if search.greedy:
            break
        # Bound disk and report memory while processing a large candidate set.
        children.sort(key=rank)
        if len(children) > keep:
            search.discard(children.pop().path)

    parent.verify()
    search.expired()
    elapsed = round(time.perf_counter() - start, 3)
    if children:
        for child in children:
            child.history[-1]["seconds"] = elapsed
        return dict(candidate=children[0].path, children=children)
    reason = "No passing improvement" if trials else "No supported proposal within scope"
    if search.profile["timed_out"]:
        reason = "Search time budget exhausted"
    return dict(children=[], rejected=dict(step, status="rejected", reason=reason, plan=None,
                                          after=parent.metrics, geometry_hash=parent.signature,
                                          seconds=elapsed))


def _search(search, initial, plans):
    frontier = [initial]
    best = None
    for _ in range(search.rounds):
        children = []
        search.profile["rounds"] += 1
        # max_candidates is a round-wide cap. Share it in beam order and
        # offer unused slots from dead ends to the remaining parents.
        available = search.limits["max_candidates"]
        for index, parent in enumerate(frontier):
            if search.expired() and parent is not initial:
                break
            parents_left = len(frontier) - index
            slots = (available + parents_left - 1) // parents_left
            previous = search.profile["generated"]
            expansion = _round(search, initial, parent, plans, slots)
            available -= search.profile["generated"] - previous
            if expansion["children"]:
                children.extend(expansion["children"])
            elif parent is initial:
                return expansion["rejected"], None
            elif parent is best:
                # Preserve the final unsuccessful attempt in the winning history.
                best.history.append(expansion["rejected"])
        if not children:
            break
        # Identical projects reached by different edit sequences share one slot.
        unique = {}
        for child in children:
            unique.setdefault(child.key, child)
        frontier = list(unique.values())
        if search.multi:
            frontier.sort(key=_rank)
        frontier = frontier[:search.limits["beam_width"]]
        for state in frontier:
            state.verify()
        if best is None or _rank(frontier[0]) < _rank(best):
            best = frontier[0]
        search.prune([*frontier, best])
        if search.expired() or (best.history[0]["plan"]["objective"] == "opens"
                                and not best.metrics["opens"]):
            break
    best.verify()
    if not search.multi:
        return best.history[0], best
    return dict(status="accepted", source_hash=initial.key, before=initial.metrics,
                after=best.metrics, geometry_hash=best.signature, rounds=best.history,
                plan=None), best


def optimize(source, constraints, out=None, plans=None):
    """Compare explicit plans once, or replan independently on each beam member."""
    start = time.perf_counter()
    limits = settings(constraints)
    source = Path(source).resolve(strict=True)
    expected = fingerprint(source)
    if out:
        out = Path(out).resolve()
        require(not out.exists() and not out.is_relative_to(source.parent),
                "Output must be a new directory outside the source project")
    with tempfile.TemporaryDirectory(prefix="ki-search-") as root, \
            ThreadPoolExecutor(max_workers=limits["workers"]) as pool:
        search = Search(Path(root), pool, limits, start, plans is not None)
        base = copy_project(source, Path(root) / "base")
        require(fingerprint(base) == expected, "Source changed while copying")
        board = load(base)
        initial = Snapshot(base, expected, geometry_hash(board))
        if limits.get("per_net") and search.multi:
            from electrical import measure
            initial.copper = measure(board)
        if search.expired():
            result = dict(status="rejected", source_hash=expected, plan=None, trials=[],
                          before={}, after={}, geometry_hash=initial.signature,
                          reason="Search time budget exhausted before baseline check")
            best = None
        else:
            search.baseline(initial)
            route_log = []
            token = _route_log.set(route_log)
            try:
                result, best = _search(search, initial, plans)
            finally:
                _route_log.reset(token)
            search.profile["routing"] = [row for row in route_log if row]
            search.profile["expansions"] = sum(row.get("expansions", 0) for row in route_log)
        require(fingerprint(source) == expected, "Source changed during search")
        if best and out:
            exported = copy_project(best.path, out)
            require(fingerprint(exported) == best.key, "Export verification failed")
            result["candidate"] = str(exported)
    result["seconds"] = round(time.perf_counter() - start, 3)
    result["profile"] = search.summary()
    return result
