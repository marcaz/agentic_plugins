"""Read-only, DRC-driven copper proposals. All coordinates and sizes are in nm."""
from dataclasses import dataclass, replace
from functools import lru_cache
from heapq import heappop, heappush
from itertools import chain, count, pairwise, product
from math import hypot, inf

import pcbnew


_DIRECTIONS = ((1, 0), (1, 1), (0, 1), (-1, 1),
               (-1, 0), (-1, -1), (0, -1), (1, -1))
_MAX_EXPANSIONS = 5000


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
    net: str
    pairs: tuple
    starts: tuple
    ends: tuple
    clearance: int
    width: int


def _gaps(board, report, constraints, layers):
    # Descriptions are localized and positions can be rounded or point at
    # the far end of a track. The board is authoritative for both items.
    by_id = {i.m_Uuid.AsString(): i for i in chain(board.GetPads(), board.GetTracks())}
    settings = board.GetDesignSettings()
    seen = set()
    for entry in report.get("unconnected_items", ()):
        items = entry.get("items", ())
        if len(items) != 2:
            continue
        ids = tuple(sorted(i.get("uuid", "") for i in items))
        if ids in seen or ids[0] == ids[1] or not all(i in by_id for i in ids):
            continue
        seen.add(ids)
        a, b = map(by_id.get, ids)
        net = a.GetNetname()
        if not net or net != b.GetNetname() or net in constraints.get("protected_nets", ()):
            continue
        if "nets" in constraints and net not in constraints["nets"]:
            continue
        starts = tuple(l for l in layers if a.IsOnLayer(l))
        ends = tuple(l for l in layers if b.IsOnLayer(l))
        if not starts or not ends:
            continue
        pairs = tuple(sorted(product(_anchors(a), _anchors(b)), key=lambda p: _octile(*p)))
        widths = [i.GetWidth() for i in (a, b) if i.GetClass() in ("PCB_TRACK", "PCB_ARC")]
        width = min(widths, default=settings.GetCurrentTrackWidth())
        clearance = max(settings.m_MinClearance, a.GetOwnClearance(starts[0]),
                        b.GetOwnClearance(ends[0]))
        yield _Gap(net, pairs, starts, ends, clearance, max(settings.m_TrackMinWidth, width))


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
    def __init__(self, geometry, gap, layers, length, vias, diameter, drill):
        self.geometry, self.gap, self.layers = geometry, gap, layers
        self.length, self.vias = length, vias
        self.diameter, self.drill = diameter, drill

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
                        plan = self._plan([(p, layer) for p in points])
                        if plan:
                            return plan

    def search(self, step, reverse=False):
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

        for _ in range(_MAX_EXPANSIONS):
            if not queue:
                break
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


def propose(board, report: dict, constraints: dict):
    """Yield independent candidates against this board, shortest direct gaps first."""
    limit = constraints.get("max_candidates", 32)
    if limit <= 0 or not report.get("unconnected_items"):
        return
    from geometry import BoardGeometry

    geometry = BoardGeometry(_RoutingView(board))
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
    gaps = sorted(_gaps(board, report, constraints, layers),
                  key=lambda g: (_octile(*g.pairs[0]), g.net, g.pairs))
    pending = []
    for gap in gaps:
        if _octile(*gap.pairs[0]) > length:
            break
        router = _Router(geometry, gap, layers, length, vias, diameter, drill)
        plan = router.direct()
        if plan:
            yield plan
            limit -= 1
            if not limit:
                return
        else:
            pending.append(router)
    # Try all local detours first. A coarser lattice reaches longer bypasses
    # within the same expansion budget. Reverse it to shift the grid origin.
    for step, reverse in ((150_000, False), (300_000, False), (300_000, True),
                          (450_000, False), (450_000, True)):
        retry = []
        for router in pending:
            plan = router.search(step, reverse)
            if plan:
                yield plan
                limit -= 1
                if not limit:
                    return
            else:
                retry.append(router)
        pending = retry
