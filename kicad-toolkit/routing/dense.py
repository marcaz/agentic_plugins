"""Read-only island extraction and bounded two-front route search."""
from dataclasses import dataclass, replace
from functools import lru_cache
from heapq import heappop, heappush, nsmallest
from itertools import count
from math import inf
from time import perf_counter

import pcbnew as k
from geometry.rules import minimums

from . import (_DIRECTIONS, _Router, _anchors, _corners, _gaps,
               _items, _octile, _reported_pairs)

NM = 1_000_000


@dataclass(frozen=True)
class Link:
    ids: tuple
    net: str
    left: tuple
    right: tuple
    width: int
    minimum: int
    clearance: int
    diameter: int
    drill: int
    length: int
    vias: int
    netclass: str
    distance: int


def _island(board, item, layers, by_id, cache):
    uid = item.m_Uuid.AsString()
    if uid not in cache:
        members = {uid}
        for other in board.GetConnectivity().GetConnectedItems(item):
            key = other.m_Uuid.AsString()
            if key in by_id and other.GetNetname() == item.GetNetname():
                members.add(key)
        # A zone UUID can represent separate islands. Use only physical
        # copper reached in this traversal, never join components by zone ID.
        anchors = set()
        for key in members:
            t = by_id[key]
            for layer in layers:
                if t.IsOnLayer(layer):
                    anchors.update((p, layer) for p in _anchors(t))
        result = min(members), tuple(sorted(anchors))
        for key in members:
            cache[key] = result
    return cache[uid]


def _near(side, targets, radius):
    def rank(anchor):
        return min(_octile(anchor[0], p) for p, _ in targets)
    # Reserve room for other layers even on heavily routed power nets.
    chosen = []
    for layer in sorted({layer for _, layer in side}):
        options = nsmallest(6, (a for a in side if a[1] == layer), key=rank)
        chosen.extend(options)
    chosen.sort(key=rank)
    cutoff = rank(chosen[0]) + radius
    return tuple(a for a in chosen if rank(a) <= cutoff)


def _netclass(board, name):
    net = board.FindNet(name)
    rules = net.GetNetClassSlow() if net is not None else None
    if rules is None:
        raise ValueError(f"Cannot resolve netclass for {name!r}")
    return rules


def _refilled(board):
    """Rebuild connectivity after edits without refilling the caller's board."""
    if not any(not z.GetIsRuleArea() for z in board.Zones()):
        return board
    io = k.PCB_IO_KICAD_SEXPR()
    text = k.STRING_FORMATTER()
    io.FormatBoardToFormatter(text, board)
    parsed = io.Parse(text.GetString())
    if parsed is None or parsed.GetClass() != "BOARD":
        raise ValueError("Cannot copy board for zone refill")
    copy = parsed.Cast()
    copy.SetDesignSettings(board.GetDesignSettings())
    for net in copy.GetNetsByNetcode().values():
        name = net.GetNetname()
        if name:
            net.SetNetClass(_netclass(board, name))
    if not k.ZONE_FILLER(copy).Fill(copy.Zones()) or not copy.BuildConnectivity():
        raise ValueError("Cannot establish refilled island connectivity")
    return copy


def _links(board, report, limits, layers, deadline=inf):
    if not layers or not report.get("unconnected_items") or perf_counter() >= deadline:
        return []
    copper = _refilled(board)
    by_id, cache, seen = _items(copper), {}, set()
    settings = board.GetDesignSettings()
    radius = round(limits.get("repair_radius_mm", 5) * NM)
    links = []
    for ids, net, a, b in _reported_pairs(by_id, report, limits, deadline):
        first, left = _island(copper, a, layers, by_id, cache)
        last, right = _island(copper, b, layers, by_id, cache)
        key = tuple(sorted((first, last)))
        if not left or not right or first == last or key in seen:
            continue
        seen.add(key)
        left = _near(left, right, radius)
        right = _near(right, left, radius)
        nc = _netclass(board, net)
        width = min((i.GetWidth() for i in (a, b) if i.GetClass() in ("PCB_TRACK", "PCB_ARC")),
                    default=nc.GetTrackWidth() or settings.GetCurrentTrackWidth())
        floors = minimums(board, net)
        minimum = max(1, settings.m_TrackMinWidth, floors.get("track_width", 0))
        for pair in limits.get("differential_pairs", ()):
            if net in pair["nets"]:
                width = round(pair["width_mm"] * NM)
                minimum = max(minimum, width)
        clearance = max(settings.m_MinClearance, nc.GetClearance(), floors.get("clearance", 0),
                        *(t.GetOwnClearance(l) for t in (a, b) for l in layers if t.IsOnLayer(l)))
        drill = max(settings.m_MinThroughDrill, floors.get("hole_size", 0),
                    nc.GetViaDrill() or settings.GetCurrentViaDrill())
        diameter = max(settings.m_ViasMinSize, floors.get("via_diameter", 0),
                       nc.GetViaDiameter() or settings.GetCurrentViaSize(),
                       drill + max(1, 2 * settings.m_ViasMinAnnularWidth))
        local = limits.get("per_net", {}).get(net, {})
        length = round(min(limits.get("max_added_length_mm", 25),
                           local.get("max_added_length_mm", inf)) * NM)
        vias = min(2, limits.get("max_added_vias", 2), local.get("max_added_vias", 2))
        if not {k.F_Cu, k.B_Cu}.issubset(layers):
            vias = 0
        distance = _octile(left[0][0], right[0][0])
        links.append(Link(ids, net, left, right, max(minimum, width), minimum, clearance,
                          diameter, drill, length, vias, nc.GetName(), distance))
    return sorted(links, key=lambda g: (g.distance, g.net, g.left, g.right))


def diagnostics(report, limits, layers, links, budget):
    gaps = []
    for g in links:
        common = sorted({l for _, l in g.left} & {l for _, l in g.right})
        reason = None
        if g.distance > g.length:
            reason = "length budget"
        elif not common and not g.vias:
            reason = "no shared layer or allowed via"
        gaps.append(dict(net=g.net, netclass=g.netclass, width_nm=g.width,
                         expansions=budget.by_gap[g.ids],
                         clearance_nm=g.clearance, minimum_width_nm=g.minimum,
                         via_diameter_nm=g.diameter, via_drill_nm=g.drill,
                         anchors=[len(g.left), len(g.right)], common_layers=common,
                         distance_nm=g.distance, max_added_vias=g.vias,
                         max_added_length_nm=g.length, blocked_by=reason))
    return dict(budget.stats(), strategy=limits.get("strategy", "dense"), layers=layers,
                opens=len(report.get("unconnected_items") or ()), gaps=gaps)


class Search(_Router):
    def __init__(self, geometry, link, layers, budget):
        super().__init__(geometry, link, layers, link.length, link.vias, link.diameter, link.drill, budget)
        self.edge = lru_cache(maxsize=16384)(self._legal)
        self.via = lru_cache(maxsize=4096)(lambda p: geometry.legal_via(
            link.net, p, link.diameter, link.drill, link.clearance))

    def straight(self):
        pairs = sorted((_octile(a, b), l, a, b) for a, l in self.gap.left
                       for b, m in self.gap.right if m == l and a != b)
        for distance, layer, a, b in pairs[:24]:
            if distance > self.length:
                return
            for points in _corners(a, b):
                if not self.budget.take(self.gap.ids, "direct"):
                    return
                plan = self._plan([(p, layer) for p in points])
                if plan:
                    yield plan

    def bridge_partition(self):
        """Jump a full-layer keepout when both endpoints have just one escape layer."""
        if self.vias < 2 or len(self.gap.left) != 1 or len(self.gap.right) != 1:
            return None
        (a, layer), (b, other) = self.gap.left[0], self.gap.right[0]
        if layer != other or not (a[0] == b[0] or a[1] == b[1]):
            return None
        from shapely import Point, get_parts
        # A partial obstacle should still get the normal zero-via search.
        barriers = (f.geom for f in self.geometry._index[layer].features
                    if f.kind in ("no_tracks", "keepout"))
        for wall in barriers:
            parts = get_parts(self.geometry.outline.difference(wall))
            if len(parts) < 2 or any(p.covers(Point(a)) and p.covers(Point(b)) for p in parts):
                continue
            axis = int(a[0] == b[0])
            delta = b[axis] - a[axis]
            stride = max(self.diameter // 2, self.gap.clearance)
            for i in range(1, 13):
                if 2*i*stride >= abs(delta) or not self.budget.take(self.gap.ids, "direct"):
                    break
                v, w = list(a), list(b)
                step = i*stride if delta > 0 else -i*stride
                v[axis] += step
                w[axis] -= step
                v, w = tuple(v), tuple(w)
                if not self.via(v) or not self.via(w):
                    continue
                for bridge in self.layers:
                    if bridge != layer:
                        plan = self._plan([(a,layer),(v,layer),(v,bridge),
                                           (w,bridge),(w,layer),(b,layer)])
                        if plan:
                            return plan
        return None

    def route(self, step, vias, allowance, radius):
        """Grow alternating weighted A* fronts on a common lattice.

        Each front can use one through via. Check incoming edges lazily
        before settling a node, then splice any compatible opposite path.
        """
        sides = (self.gap.left, self.gap.right)
        layers = [{l for _, l in side} for side in sides]
        if not vias and layers[0].isdisjoint(layers[1]):
            return
        if vias == 1 and len(layers[0] | layers[1]) == 1:
            return
        queues = [[], []]
        visited = [{}, {}]
        serial = count()
        targets = [tuple(dict.fromkeys(p for p, _ in side)) for side in sides]
        points = targets[0] + targets[1]
        xmin, ymin = (min(p[i] for p in points) - radius for i in (0, 1))
        xmax, ymax = (max(p[i] for p in points) + radius for i in (0, 1))

        @lru_cache(maxsize=16384)
        def estimate(side, p):
            return min(_octile(p, q) for q in targets[1-side])

        def push(side, p, layer, used, heading, cost, length, prev):
            if (p, layer, used) in visited[side]:
                return
            h = estimate(side, p)
            needs = int(layer not in layers[1-side])
            if h + length > self.length or used + needs > vias:
                return
            rank = cost + h * 3 // 2 + needs * step
            heappush(queues[side], (rank, next(serial), p, layer, used, heading, cost, length, prev))

        def trace(node):
            path = []
            while node:
                p, layer, node = node
                path.append((p, layer))
            return path

        for side, anchors in enumerate(sides):
            for a, layer in anchors:
                if not vias and layer not in layers[1-side]:
                    continue
                snap = tuple((v + step // 2) // step * step for v in a)
                for path in _corners(a, snap):
                    prev = None
                    for p in path[:-1]:
                        prev = p, layer, prev
                    if len(path) < 3 or self.edge(layer, a, path[1]):
                        dist = _octile(a, snap)
                        push(side, snap, layer, 0, None, dist, dist, prev)
                        break

        side = 0
        while allowance and any(queues) and self.budget.available(self.gap.ids):
            # A fully exhausted front with no available transition cannot
            # reach the opposite component on this grid.
            if not vias and not all(queues):
                break
            if queues[1-side]:
                side = 1-side
            _, _, p, layer, used, heading, cost, length, prev = heappop(queues[side])
            key = p, layer, used
            if key in visited[side]:
                continue
            if prev:
                if layer == prev[1]:
                    if not self.edge(layer, *sorted((prev[0], p))):
                        continue
                elif not self.via(p):
                    continue
            if not self.budget.take(self.gap.ids, "dense"):
                return
            node = p, layer, prev
            visited[side][key] = node
            allowance -= 1
            for other_used in range(min(1, vias - used) + 1):
                other = visited[1-side].get((p, layer, other_used))
                if other:
                    plan = self._plan(trace(node)[::-1] + trace(other)[1:])
                    if plan:
                        return plan
            for direction, (dx, dy) in enumerate(_DIRECTIONS):
                turn = 0 if heading is None else abs(direction - heading)
                turn = min(turn, 8 - turn)
                if turn > 2:
                    continue
                q = p[0] + dx * step, p[1] + dy * step
                if xmin <= q[0] <= xmax and ymin <= q[1] <= ymax:
                    d = step if not dx or not dy else round(step * 2**0.5)
                    push(side, q, layer, used, direction, cost + d + turn * turn * step // 3,
                         length + d, node)
            if vias and not used:
                for other in self.layers:
                    if other != layer and (vias == 2 or other in layers[1-side]):
                        push(side, p, other, 1, None, cost + step, length, node)


def candidates(board, report, limits, geometry, budget, links=None):
    layers = tuple(l for l in geometry.layers if l in limits.get("layers", geometry.layers))
    if links is None:
        links = _links(board, report, limits, layers, budget.deadline)
    radius = round(limits.get("repair_radius_mm", 5) * NM)
    alternatives = []
    pending = []
    yielded = set()
    deferred = []
    for g in links:
        if budget.stopped():
            break
        if g.distance > g.length:
            continue
        search = Search(geometry, g, layers, budget)
        direct = search.straight()
        plan = next(direct, None) or search.bridge_partition()
        if plan:
            yielded.add(g.net)
            yield plan
            alternatives.append(direct)
        else:
            pending.append(g)
    for vias in range(3):
        for g in pending[:]:
            if budget.stopped():
                break
            if vias > g.vias or not budget.available(g.ids):
                continue
            step = min(200_000, max(100_000, (g.width + g.clearance) // 2))
            fine = min(100_000, max(50_000, (g.minimum + g.clearance + 10_000) // 2))
            for width, pitch in ((g.width, step), (g.minimum, fine)):
                if not budget.available(g.ids):
                    break
                search = Search(geometry, replace(g, width=width), layers, budget)
                plan = search.route(pitch, vias, budget.per_gap // 6, radius)
                if plan:
                    pending.remove(g)
                    if g.net in yielded:
                        deferred.append(plan)
                        break
                    yielded.add(g.net)
                    yield plan
                    break
    # An endpoint-centred lattice can find escapes missed by a snapped grid.
    # Prefer nets without any candidate before retrying potentially split pours.
    by_pair = {g.ids: g for g in pending if g.vias and budget.available(g.ids)}
    if by_pair:
        gaps = sorted(_gaps(board, report, limits, layers, budget.deadline),
                      key=lambda g: (g.net in yielded, _octile(*g.pairs[0]), g.net))
        for gap in gaps:
            if budget.stopped():
                break
            g = by_pair.get(gap.ids)
            if not g:
                continue
            gap = replace(gap, width=max(g.minimum, gap.width),
                          clearance=max(g.clearance, gap.clearance))
            router = _Router(geometry, gap, layers, g.length, g.vias, g.diameter, g.drill, budget)
            for step, reverse in ((300_000, True), (150_000, False), (450_000, False)):
                if not budget.available(g.ids):
                    break
                plan = router.search(step, reverse, budget.per_gap // 3)
                if plan and plan["vias"] and plan not in deferred:
                    yield plan
                    break
    for plan in deferred:
        if perf_counter() >= budget.deadline:
            return
        yield plan
    if limits.get("beam_width", 1) > 1 or limits.get("max_candidates", 1) > 1:
        for direct in alternatives:
            if budget.stopped():
                return
            plan = next(direct, None)
            if plan:
                yield plan
