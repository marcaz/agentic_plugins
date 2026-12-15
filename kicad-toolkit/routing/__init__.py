"""Read-only, DRC-driven copper proposals. All coordinates and sizes are in nm."""
from collections import Counter
from dataclasses import dataclass, replace
from functools import lru_cache
from heapq import heappop, heappush
from itertools import chain, count, pairwise, product
from math import hypot, inf
from time import perf_counter

import pcbnew


_DIRECTIONS = ((1, 0), (1, 1), (0, 1), (-1, 1),
               (-1, 0), (-1, -1), (0, -1), (1, -1))
_DEFAULT_EXPANSIONS = 100_000
_PER_GAP = 5_000


class _Budget:
    """One counter for the entire iterator, including retries after a yield.

    An expansion checks a direct path or settles a search state. Discarding a
    duplicate queue entry or an impassable incoming edge expands no state.
    """

    def __init__(self, limits):
        seconds = limits.get("max_seconds", 0)
        self.deadline = perf_counter() + seconds if seconds else inf
        self.maximum = limits.get("max_expansions", _DEFAULT_EXPANSIONS)
        self.per_gap = limits.get("max_expansions_per_gap", _PER_GAP)
        self.used = 0
        self.by_gap = Counter()
        self.by_method = dict(direct=0, dense=0, classic=0)
        self.candidates = 0
        self.cap = limits.get("max_candidates", 32)

    def stopped(self):
        if self.used >= self.maximum:
            return "max_expansions"
        if self.candidates >= self.cap:
            return "max_candidates"
        if perf_counter() >= self.deadline:
            return "max_seconds"
        return None

    def available(self, ids):
        return self.by_gap[ids] < self.per_gap and not self.stopped()

    def take(self, ids, method):
        if not self.available(ids):
            return False
        self.by_gap[ids] += 1
        self.by_method[method] += 1
        self.used += 1
        return True

    def stats(self):
        return dict(expansions=self.used, max_expansions=self.maximum,
                    max_expansions_per_gap=self.per_gap, expansions_by_method=dict(self.by_method),
                    candidates=self.candidates, stopped=self.stopped())


class _RoutingView:
    """Keep rule areas, omit stale pour shapes that validation will refill."""

    def __init__(self, board):
        self.board = board

    def __getattr__(self, name):
        return getattr(self.board, name)

    def Zones(self):
        return (z for z in self.board.Zones() if z.GetIsRuleArea())


def _distance(a, b):
    return round(hypot(a[0] - b[0], a[1] - b[1]))


def _octile(a, b):
    short, long = sorted((abs(a[0] - b[0]), abs(a[1] - b[1])))
    return long + round(short * (2**0.5 - 1))


def _corners(a, b):
    """Shortest axis/diagonal paths in both orders, with exact off-grid ends."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    d = min(abs(dx), abs(dy))
    if not d or abs(dx) == abs(dy):
        yield (a, b) if a != b else (a,)
        return
    x, y = d if dx > 0 else -d, d if dy > 0 else -d
    yield a, (a[0] + x, a[1] + y), b
    yield a, (b[0] - x, b[1] - y), b


def _anchors(item):
    if item.GetClass() in ("PCB_TRACK", "PCB_ARC"):
        return tuple(item.GetStart()), tuple(item.GetEnd())
    return (tuple(item.GetPosition()),)


@dataclass(frozen=True)
class _Gap:
    ids: tuple
    net: str
    pairs: tuple
    starts: tuple
    ends: tuple
    clearance: int
    width: int


def _items(board):
    # Descriptions are localized and positions can be rounded or point at
    # the far end of a track. The board is authoritative for both items.
    by_id = {}
    for item in chain(board.GetPads(), board.GetTracks()):
        uid = item.m_Uuid.AsString()
        by_id[uid] = item if uid not in by_id else None
    return {uid: item for uid, item in by_id.items() if item is not None}


def _reported_pairs(by_id, report, constraints, deadline):
    seen = set()
    for entry in report.get("unconnected_items", ()):
        if perf_counter() >= deadline:
            break
        items = entry.get("items") if isinstance(entry, dict) else None
        if not isinstance(items, (list, tuple)) or len(items) != 2:
            continue
        if not all(isinstance(i, dict) and isinstance(i.get("uuid"), str) for i in items):
            continue
        ids = tuple(sorted(i["uuid"] for i in items))
        if ids in seen or ids[0] == ids[1] or not all(i in by_id for i in ids):
            continue
        seen.add(ids)
        a, b = map(by_id.get, ids)
        net = a.GetNetname()
        if not net or net != b.GetNetname() or net in constraints.get("protected_nets", ()):
            continue
        if "nets" in constraints and net not in constraints["nets"]:
            continue
        yield ids, net, a, b


def _gaps(board, report, constraints, layers, deadline=inf):
    settings = board.GetDesignSettings()
    for ids, net, a, b in _reported_pairs(_items(board), report, constraints, deadline):
        starts = tuple(l for l in layers if a.IsOnLayer(l))
        ends = tuple(l for l in layers if b.IsOnLayer(l))
        if not starts or not ends:
            continue
        pairs = tuple(sorted(product(_anchors(a), _anchors(b)), key=lambda p: _octile(*p)))
        widths = [i.GetWidth() for i in (a, b) if i.GetClass() in ("PCB_TRACK", "PCB_ARC")]
        width = min(widths, default=settings.GetCurrentTrackWidth())
        clearance = max(settings.m_MinClearance, a.GetOwnClearance(starts[0]),
                        b.GetOwnClearance(ends[0]))
        yield _Gap(ids, net, pairs, starts, ends, clearance, max(settings.m_TrackMinWidth, width))


def _simplify(points):
    result = []
    for x, y in points:
        if len(result) >= 2:
            (ax, ay), (bx, by) = result[-2:]
            if (bx - ax) * (y - by) == (by - ay) * (x - bx):
                result.pop()
        result.append([x, y])
    return result


class _Router:
    def __init__(self, geometry, gap, layers, length, vias, diameter, drill, budget):
        self.geometry, self.gap, self.layers = geometry, gap, layers
        self.length, self.vias = length, vias
        self.diameter, self.drill = diameter, drill
        self.budget = budget

    def _legal(self, layer, a, b):
        return self.geometry.legal_segment(self.gap.net, layer, a, b,
                                           self.gap.width, self.gap.clearance)

    def _plan(self, path):
        """Split at layer changes, recheck merged runs, and emit plain JSON data."""
        lines, vias = [], []
        run = [path[0][0]]
        length = 0
        for (a, layer), (b, next_layer) in pairwise(path + [(None, None)]):
            if layer == next_layer:
                run.append(b)
                continue
            if len(run) > 1:
                points = _simplify(run)
                for u, v in pairwise(points):
                    if u == v or not self._legal(layer, tuple(u), tuple(v)):
                        return None
                    length += _distance(u, v)
                lines.append(dict(layer=layer, points=points, width=self.gap.width))
            if b is not None:
                # The snapshot has no knowledge of the other proposed via.
                if any(_distance(v["at"], a) < self.diameter for v in vias):
                    return None
                vias.append(dict(at=list(a), diameter=self.diameter, drill=self.drill))
                run = [b]
        if length <= self.length and (lines or vias):
            return dict(net=self.gap.net, objective="opens", add=lines, vias=vias)

    def direct(self):
        for a, b in self.gap.pairs:
            if a == b or _octile(a, b) > self.length:
                continue
            for layer in self.gap.starts:
                if layer in self.gap.ends:
                    for points in _corners(a, b):
                        if not self.budget.take(self.gap.ids, "direct"):
                            return
                        plan = self._plan([(p, layer) for p in points])
                        if plan:
                            return plan

    def search(self, step, reverse, allowance):
        """Bounded weighted A*. Keep incoming direction in the state for bend cost."""
        gap = self.gap
        if not self.vias and set(gap.starts).isdisjoint(gap.ends):
            return
        if reverse:
            gap = replace(gap, starts=gap.ends, ends=gap.starts,
                          pairs=tuple((b, a) for a, b in gap.pairs))
        goals = {b for _, b in gap.pairs}
        queue, best, parent = [], {}, {}
        serial = count()
        via_cost = 2_000_000
        # Per-search caches only. Different headings share collision checks.
        edge = lru_cache(maxsize=16384)(self._legal)

        @lru_cache(maxsize=4096)
        def via_ok(at):
            return self.geometry.legal_via(gap.net, at, self.diameter, self.drill, gap.clearance)

        def push(previous, state, length, cost):
            at, layer, _, used = state
            if cost >= best.get(state, inf):
                return
            h = min(_octile(at, g) for g in goals)
            if length + h > self.length or (layer not in gap.ends and used >= self.vias):
                return
            best[state] = cost
            parent[state] = previous
            rank = cost + 165 * h // 100 + (layer not in gap.ends) * via_cost
            heappush(queue, (rank, next(serial), cost, length, state))

        for a, _ in gap.pairs:
            for layer in gap.starts:
                push(None, (a, layer, None, 0), 0, 0)

        while queue and allowance and self.budget.available(gap.ids):
            _, _, cost, length, state = heappop(queue)
            if best[state] < cost:
                continue
            at, layer, heading, used = state
            # Each heading fixes the incoming edge. Defer expensive geometry
            # checks until that edge reaches the front of the queue.
            if heading is not None:
                if not edge(layer, *sorted((parent[state][0], at))):
                    continue
            elif used and not via_ok(at):
                continue
            if not self.budget.take(gap.ids, "classic"):
                return
            allowance -= 1
            if layer in gap.ends:
                for goal in sorted(goals, key=lambda g: (_octile(at, g), g)):
                    if _octile(at, goal) > 4 * step:
                        continue
                    for tail in _corners(at, goal):
                        if not all(edge(layer, a, b) for a, b in pairwise(tail)):
                            continue
                        back, node = [], state
                        while node is not None:
                            back.append(node[:2])
                            node = parent[node]
                        plan = self._plan(back[::-1] + [(p, layer) for p in tail[1:]])
                        if plan:
                            return plan
            for direction, (dx, dy) in enumerate(_DIRECTIONS):
                turn = 0 if heading is None else abs(direction - heading)
                turn = min(turn, 8 - turn)
                if turn > 2:
                    continue
                to = at[0] + dx * step, at[1] + dy * step
                dist = _distance(at, to)
                push(state, (to, layer, direction, used), length + dist,
                     cost + dist + turn * turn * step // 2)
            if used < self.vias and (heading is not None or not used):
                for other in self.layers:
                    if other != layer and (used + 1 < self.vias or other in gap.ends):
                        push(state, (at, other, None, used + 1), length, cost + via_cost)


def _run(board, report, constraints, budget, links=None):
    if budget.stopped() or not report.get("unconnected_items"):
        return
    import geometry
    from .dense import candidates

    snapshot = geometry.routing_snapshot(_RoutingView(board))
    if constraints.get("strategy") == "classic":
        plans = _classic(board, report, constraints, snapshot, budget)
    else:
        plans = candidates(board, report, constraints, snapshot, budget, links)
    for plan in plans:
        budget.candidates += 1
        yield plan
        if budget.candidates >= budget.cap:
            break


def propose(board, report: dict, constraints: dict, *, stats=None):
    """Yield independent plans. Optional stats reflect this iterator's own work."""
    budget = _Budget(constraints)
    for plan in _run(board, report, constraints, budget):
        if stats is not None:
            stats.update(budget.stats())
        yield plan
    if stats is not None:
        stats.update(budget.stats())


def analyze(board, report, limits):
    """Describe islands and count work from one bounded, unvalidated search."""
    from .dense import _links, diagnostics
    budget = _Budget(limits)
    layers = [i for i in board.GetEnabledLayers().CuStack()
              if "layers" not in limits or i in limits["layers"]]
    links = _links(board, report, limits, layers, budget.deadline)
    for _ in _run(board, report, limits, budget, links):
        pass
    return diagnostics(report, limits, layers, links, budget)


def _classic(board, report, constraints, geometry, budget):
    layers = tuple(l for l in geometry.layers if l in constraints.get("layers", geometry.layers))
    length = (round(constraints["max_added_length_mm"] * 1_000_000)
              if "max_added_length_mm" in constraints else inf)
    vias = min(2, constraints.get("max_added_vias", 2))
    if not {pcbnew.F_Cu, pcbnew.B_Cu}.issubset(layers):
        vias = 0
    settings = board.GetDesignSettings()
    drill = max(settings.m_MinThroughDrill, settings.GetCurrentViaDrill())
    diameter = max(settings.m_ViasMinSize, settings.GetCurrentViaSize(),
                   drill + 2 * settings.m_ViasMinAnnularWidth)
    gaps = sorted(_gaps(board, report, constraints, layers, budget.deadline),
                  key=lambda g: (_octile(*g.pairs[0]), g.net, g.pairs))
    pending = []
    for gap in gaps:
        if budget.stopped() or _octile(*gap.pairs[0]) > length:
            break
        local = constraints.get("per_net", {}).get(gap.net, {})
        cap = min(vias, local.get("max_added_vias", vias))
        available = length
        if "max_added_length_mm" in local:
            available = min(length, round(local["max_added_length_mm"] * 1_000_000))
        if _octile(*gap.pairs[0]) > available:
            continue
        router = _Router(geometry, gap, layers, available, cap, diameter, drill, budget)
        plan = router.direct()
        if plan:
            yield plan
        else:
            pending.append(router)
    # Try all local detours first. A coarser lattice reaches longer bypasses
    # within the same expansion budget. Reverse it to shift the grid origin.
    attempts = ((150_000, False), (300_000, False), (300_000, True),
                (450_000, False), (450_000, True))
    for step, reverse in attempts:
        retry = []
        for router in pending:
            if budget.stopped():
                return
            plan = router.search(step, reverse, budget.per_gap // len(attempts))
            if plan:
                yield plan
            else:
                retry.append(router)
        pending = retry
