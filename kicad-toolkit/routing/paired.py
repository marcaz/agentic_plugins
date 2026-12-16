"""Bounded offline routing of explicit pairs and their companion signals.

All dimensions are integer nm. A raster is only a search accelerator. Recheck
merged segments and drills with BoardGeometry, then validate the whole plan.
"""

from dataclasses import replace
from heapq import heappop, heappush
from itertools import pairwise, product
from time import perf_counter

import numpy as np
import pcbnew as k
import shapely as sh

import core
from geometry import BoardGeometry

from . import _DIRECTIONS, _Budget, _corners, _distance, _RoutingView
from .dense import Search, _links


def _mask(geometry, link, xs, ys, layer, via=False):
    """Rasterize nearby buffered features in their own bounding boxes."""
    radius = ((link.diameter if via else link.width) + 1) // 2
    drill = (link.drill + 1) // 2 if via else 0
    gap = max(link.clearance, geometry._clearance)
    box = sh.box(xs[0], ys[0], xs[-1], ys[-1])
    mask = np.zeros((len(xs), len(ys)), dtype=bool)
    margin = radius + max(geometry._hole, geometry._holes, gap)
    for f in geometry._index[layer].nearby(box, margin):
        if not f.blocks(link.net, via):
            continue
        d = radius + f.radius
        if link.net != f.net:
            d += max(1, gap, f.gap)
            if f.bore:
                d = max(d, radius + f.bore + geometry._hole)
            if via:
                d = max(d, drill + f.radius + geometry._hole)
        if via and (f.bore or f.kind == "hole"):
            d = max(d, drill + f.bore + geometry._holes)
        x, y, u, v = f.geom.bounds
        i, j = xs.searchsorted([x - d, u + d + 1])
        a, b = ys.searchsorted([y - d, v + d + 1])
        if i < j and a < b:
            shape = f.geom.buffer(d + 1000, quad_segs=12)
            sh.prepare(shape)
            mask[i:j, a:b] |= sh.intersects_xy(shape, xs[i:j, None], ys[None, a:b])
    return mask


def _grid(geo, link, layers, pitch, budget, penalties):
    search = Search(geo, link, layers, budget)
    direct = next(search.straight(), None)
    if direct:
        return direct
    left, right = link.left, link.right
    coords = [p for p, _ in left + right]
    bounds = [(min(axis) // pitch - 100, max(axis) // pitch + 101) for axis in zip(*coords)]
    if not bounds or any(hi - lo > 1500 for lo, hi in bounds):
        return None
    xs, ys = (np.arange(lo, hi, dtype=np.int64) * pitch for lo, hi in bounds)

    def cell(p, layer):
        return (
            (p[0] + pitch // 2) // pitch - bounds[0][0],
            (p[1] + pitch // 2) // pitch - bounds[1][0],
            layer,
        )

    def point(x, y, layer):
        return (int(xs[x]), int(ys[y])), layer

    starts = {cell(p, l): p for p, l in left}
    ends = {cell(p, l): p for p, l in right}
    if not starts or not ends:
        return None
    blocked = {l: _mask(geo, link, xs, ys, l) for l in layers}
    vias = None
    target = list(ends)

    def estimate(x, y, l):
        if len(target) == 1:
            a, b, m = target[0]
            dx, dy = abs(x - a), abs(y - b)
            return 10 * max(dx, dy) + 4 * min(dx, dy) + (90 if m != l else 0)
        return min(
            10 * max(abs(x - a), abs(y - b))
            + 4 * min(abs(x - a), abs(y - b))
            + (90 if m != l else 0)
            for a, b, m in target
        )

    queue, best, parent = [], {}, {}
    settled = set()

    def push(node, cost, direction, prev):
        if node in settled or cost >= best.get(node, 10**12):
            return
        best[node] = cost
        parent[node] = prev
        heappush(queue, (5 * cost + 8 * estimate(*node[:3]), cost, node, direction))

    for pos in starts:
        push((*pos, 0), 0, -1, None)
    while queue and not budget.stopped():
        _, cost, node, heading = heappop(queue)
        if node in settled or best[node] != cost:
            continue
        settled.add(node)
        if not budget.take(link.ids, "dense"):
            return None
        x, y, l, used = node
        if (x, y, l) in ends:
            chain = []
            key = node
            while key is not None:
                chain.append(point(*key[:3]))
                key = parent[key]
            chain.reverse()
            start = starts[cell(*chain[0])]
            end = ends[x, y, l]
            for first, last in product(_corners(start, chain[0][0]), _corners(chain[-1][0], end)):
                path = [(p, chain[0][1]) for p in first[:-1]] + chain + [(p, l) for p in last[1:]]
                plan = search._plan(path)
                if plan and all(search.via(tuple(v["at"])) for v in plan["vias"]):
                    return plan
            continue
        mask = blocked[l]
        for direction, (dx, dy) in enumerate(_DIRECTIONS):
            a, b = x + dx, y + dy
            if not (0 <= a < len(xs) and 0 <= b < len(ys)) or mask[a, b]:
                continue
            if dx and dy and mask[x, b] and mask[a, y]:
                continue
            bend = 0 if heading in (-1, direction) else 18
            push(
                (a, b, l, used),
                cost + (14 if dx and dy else 10) + bend + penalties.get(l, 0),
                direction,
                node,
            )
        if used < link.vias and heading != -1:
            if vias is None:
                vias = np.logical_or.reduce([_mask(geo, link, xs, ys, m, True) for m in geo.layers])
            if not vias[x, y]:
                for m in layers:
                    if m != l and (used + 1 < link.vias or any(t[2] == m for t in ends)):
                        push((x, y, m, used + 1), cost + 90, -1, node)


def _shared(geo, high, low, gap):
    """Search common straight trunks with 45-degree fanouts on both ends."""
    (a, l), (b, m) = high.left[0], high.right[0]
    (c, n), (d, o) = low.left[0], low.right[0]
    if len({l, m, n, o}) != 1:
        return
    if _distance(a, c) + _distance(b, d) > _distance(a, d) + _distance(b, c):
        c, d = d, c
    pitch = (high.width + low.width + 1) // 2 + gap
    for axis in (0, 1):
        cross = 1 - axis
        sign = 1 if b[axis] > a[axis] else -1
        start = max(sign * p[axis] for p in (a, c))
        stop = min(sign * p[axis] for p in (b, d))
        if stop - start < 2 * pitch:
            continue
        center = sum(p[cross] for p in (a, b, c, d)) // 4
        for offset in (0, 1, -1, 2, -2, 3, -3, 4, -4):
            mid = center + offset * pitch // 2
            for polarity in (1, -1):
                paths = []
                for p, q, side, link in ((a, b, polarity, high), (c, d, -polarity, low)):
                    lane = mid + side * ((pitch + 1) // 2)
                    u = sign * p[axis] + abs(p[cross] - lane)
                    v = sign * q[axis] - abs(q[cross] - lane)
                    if u >= v:
                        break
                    points = [
                        p,
                        (sign * u, lane)[:: sign_axis(axis)],
                        (sign * v, lane)[:: sign_axis(axis)],
                        q,
                    ]
                    points = [p for i, p in enumerate(points) if not i or points[i - 1] != p]
                    if not all(
                        geo.legal_segment(link.net, l, x, y, link.width, link.clearance)
                        for x, y in pairwise(points)
                    ):
                        break
                    paths.append((points, u, v))
                if len(paths) != 2 or min(x[2] for x in paths) - max(x[1] for x in paths) < pitch:
                    continue
                if sh.LineString(paths[0][0]).distance(sh.LineString(paths[1][0])) < pitch - 0.1:
                    continue
                return [
                    {
                        "net": g.net,
                        "add": [{"layer": l, "width": g.width, "points": [list(p) for p in path]}],
                        "vias": [],
                    }
                    for g, (path, _, _) in zip((high, low), paths)
                ]


def sign_axis(axis):
    return 1 if axis == 0 else -1


def check_terminals(board, names):
    """Reject missing and off-board pad centers before either engine searches."""
    geo = BoardGeometry(_RoutingView(board))
    outline = geo.outline
    for name in names:
        pads = [p for p in board.GetPads() if p.GetNetname() == name]
        core.require(len(pads) >= 2, f"Insufficient terminals on {name}")
        for pad in pads:
            ref = pad.GetParentFootprint().GetReference()
            core.require(
                outline.covers(sh.Point(tuple(pad.GetPosition()))),
                f"Off-board terminal on {name} at {ref}.{pad.GetNumber()}",
            )

    return geo


def _trim(plan, tree):
    """End a branch at its first contact with a previous path to the same pad."""
    for reverse in (False, True):
        line = plan["add"][-1 if reverse else 0]
        points = line["points"][::-1] if reverse else line["points"]
        for old in tree:
            if old["layer"] != line["layer"] or points[0] not in (
                old["points"][0],
                old["points"][-1],
            ):
                continue
            path = sh.LineString(old["points"])
            # Only cut at integral points on both segments. Never move a via.
            for j in range(len(points) - 1, 0, -1):
                edge = sh.LineString([points[j], points[j - 1]])
                contact = path.intersection(edge)
                if contact.is_empty:
                    continue
                x, y = min(sh.get_coordinates(contact), key=lambda p: _distance(p, points[j]))
                if x != round(x) or y != round(y):
                    continue
                cut = [int(x), int(y)]
                suffix = points[j:] if cut == points[j] else [cut] + points[j:]
                if len(suffix) >= 2:
                    line["points"] = suffix[::-1] if reverse else suffix
                    points = suffix
                break


def route_group(board, report, limits, pair, *, width, gap, diameter, drill, pitch=50000):
    """Use only on a fresh disposable board. Return decisions, never a live edit."""
    names = limits["nets"]
    if len(pair) != 2 or pair[0] == pair[1] or not set(pair) <= set(names):
        raise ValueError("An explicit pair of selected nets is required")
    if any(type(x) is not int or x <= 0 for x in (width, gap, diameter, drill, pitch)):
        raise ValueError("Expected positive integer nanometres")
    layers = limits["layers"]
    budget = _Budget(limits)
    geo = check_terminals(board, names)
    links = _links(board, report, limits, layers)
    settings = board.GetDesignSettings()
    from geometry.rules import minimums

    def configure(g):
        floors = minimums(board, g.net)
        hole = max(drill, settings.m_MinThroughDrill, floors.get("hole_size", 0))
        size = max(
            diameter,
            settings.m_ViasMinSize,
            floors.get("via_diameter", 0),
            hole + 2 * settings.m_ViasMinAnnularWidth,
        )
        return replace(g, width=max(width, g.minimum), diameter=size, drill=hole)

    links = list(map(configure, links))
    refs = {p.m_Uuid.AsString(): p.GetParentFootprint().GetReference() for p in board.GetPads()}

    def ends(g):
        return frozenset(refs.get(i, i) for i in g.ids)

    tree = {name: [] for name in names}
    done, failed = set(), []
    shared = []
    attempts = 0
    for g in links:
        if g.net != pair[0]:
            continue
        mate = next(
            (h for h in links if h.net == pair[1] and h.ids not in done and ends(g) == ends(h)),
            None,
        )
        if not mate:
            continue
        attempts += 1
        plans = _shared(geo, g, mate, max(gap, g.clearance, mate.clearance))
        if plans:
            for plan in plans:
                core.apply(board, plan, limits)
                tree[plan["net"]].extend(plan["add"])
            geo = geo.with_tracks(board)
            done.update((g.ids, mate.ids))
            shared.append(plans)
    start = perf_counter()
    for g in sorted(links, key=lambda g: (g.net not in pair, g.distance)):
        if g.ids in done:
            continue
        if g.net not in pair and {k.F_Cu, k.B_Cu} <= set(layers):
            g = replace(
                g,
                vias=min(
                    3,
                    limits.get("max_added_vias", 2),
                    limits.get("per_net", {}).get(g.net, {}).get("max_added_vias", 3),
                ),
            )
        if g.distance > 6000000:
            g = replace(g, left=g.right, right=g.left)
        plan = _grid(geo, g, layers, pitch, budget, limits.get("layer_penalties", {}))
        if plan is None:
            failed.append(g.net)
            continue
        if plan["add"]:
            _trim(plan, tree[g.net])
        core.apply(board, plan, limits)
        tree[g.net].extend(plan["add"])
        geo = geo.with_tracks(board)
    unpaired = [g.net for g in links if g.net in pair and g.ids not in done]
    return {
        "mode": "coupled" if shared and not unpaired else "independent",
        "unpaired": unpaired,
        "paired_legs": len(shared),
        "attempted_legs": attempts,
        "shared": shared,
        "failed": failed,
        "independent_seconds": perf_counter() - start,
        "expansions": budget.used,
    }
