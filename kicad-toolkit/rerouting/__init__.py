"""Read-only local rip-up and reconnection proposals. Refill and DRC are external."""
from collections import Counter, defaultdict
from copy import deepcopy
from itertools import chain, pairwise, product
from math import isqrt
from time import perf_counter

import pcbnew as k
from shapely import LineString, Point, STRtree

from core import digest
from geometry import routing_snapshot
from geometry.rules import minimums
from .scope import anchors, check_geometry, check_scope


__all__ = ["analyze", "check_scope", "propose"]


_MM = 1_000_000


def _uid(item):
    return item.m_Uuid.AsString()


def _distance(a, b):
    square = (a[0]-b[0])**2 + (a[1]-b[1])**2
    root = isqrt(square)
    return root + (square - root*root > root)


def _length(path):
    return sum(_distance(a, b) for a, b in pairwise(path))


def _paths(a, b):
    """Both shortest octilinear paths."""
    dx, dy = b[0]-a[0], b[1]-a[1]
    d = min(abs(dx), abs(dy))
    if a == b:
        return
    if not d or abs(dx) == abs(dy):
        yield (a, b)
    else:
        x, y = d if dx > 0 else -d, d if dy > 0 else -d
        yield a, (a[0]+x, a[1]+y), b
        yield a, (b[0]-x, b[1]-y), b


def _detours(a, b, step, radius, reserved=()):
    """Sweep both sides of the route, including lanes just beyond the new trace."""
    choices = set()
    for axis in (0, 1):
        cross = 1-axis
        span = abs(a[cross]-b[cross])
        if not span:
            continue
        for sign in (-1, 1):
            edge = max(sign*a[axis], sign*b[axis])
            offsets = {step*i for i in range(1, 17)}
            offsets.update(2*radius*i//16 for i in range(1, 17))
            if reserved:
                offsets.add(max(sign*p[axis] for p in reserved) - edge + step)
            for offset in offsets:
                if offset <= 0 or offset > 2*radius:
                    continue
                lane = sign*(edge+offset)
                for bevel in (span//3, 0):
                    sides = []
                    for start, end in ((a, b), (b, a)):
                        p = list(start)
                        d = min(bevel, abs(lane-start[axis]))
                        p[axis] = lane - sign*d
                        side = [start]
                        if d and p[axis] != start[axis]:
                            side.append(tuple(p))
                        p[axis] = lane
                        p[cross] += d if end[cross] > start[cross] else -d
                        side.append(tuple(p))
                        sides.append(side)
                    choices.add((*sides[0], *reversed(sides[1])))
    yield from sorted(choices, key=lambda p: (_length(p), p))


class _View:
    """Ignore stale zone fills. Keep all rule areas and unmoved obstacles."""

    def __init__(self, board, excluded=()):
        self.board = board
        self.excluded = excluded

    def __getattr__(self, key):
        return getattr(self.board, key)

    def Zones(self):
        return (z for z in self.board.Zones() if z.GetIsRuleArea())

    def GetTracks(self):
        return (t for t in self.board.GetTracks() if _uid(t) not in self.excluded)


def _change(net, edits=None, add=None, vias=None):
    return dict(net=net, edits=edits or {}, add=add or [], vias=vias or [])


def _line(layer, width, path):
    return dict(layer=layer, width=width, points=list(map(list, path)))


class _Search:
    def __init__(self, board, report, limits):
        self.started = perf_counter()
        self.board, self.limits, self.report = board, limits, report
        self.radius = round(limits.get("repair_radius_mm", 5)*_MM)
        self.settings = board.GetDesignSettings()
        stack = list(board.GetEnabledLayers().CuStack())
        self.layers = [l for l in stack if l in limits.get("layers", stack)]
        self.stats = dict(gaps=0, expansions=0, candidates=0, stopped=None)
        self.blockers = {}
        self.skipped = Counter()
        items = [*board.GetTracks(), *board.GetPads()]
        counts = Counter(map(_uid, items))
        self.by_id = {_uid(t): t for t in items if counts[_uid(t)] == 1}
        self.by_net = defaultdict(list)
        self.existing = {}
        self.floors = {}
        self.pair_widths = {net: round(pair["width_mm"]*_MM)
                            for pair in limits.get("differential_pairs", ()) for net in pair["nets"]}
        for item in items:
            self.by_net[item.GetNetname()].append(item)
        self.tracks = [t for t in self.by_id.values()
                       if t.GetClass() == "PCB_TRACK" and t.GetLayer() in self.layers
                       and not t.IsLocked() and not t.GetParentGroup()
                       and t.GetNetname() and t.GetNetname() not in limits.get("protected_nets", ())
                       and t.GetStart() != t.GetEnd()]
        self.editable = set(map(_uid, self.tracks))
        self.foreign = {_uid(t) for t in self.tracks if t.GetNetname() in limits.get("reroute_nets", ())}
        self.straights = [t for t in items if t.GetClass() == "PCB_TRACK"
                          and t.GetLayer() in self.layers and t.GetStart() != t.GetEnd()]
        self.index = STRtree([LineString(anchors(t)) for t in self.straights])
        self.reach = max(((t.GetWidth()+1)//2 + t.GetOwnClearance(t.GetLayer())
                          for t in self.straights), default=0)
        self.geometry = self.fixed = None
        self.seen = set()

    def selected(self, net):
        return (net and net not in self.limits.get("protected_nets", ())
                and ("nets" not in self.limits or net in self.limits["nets"]))

    def rules(self, net):
        if net not in self.floors:
            self.floors[net] = minimums(self.board, net)
        return self.floors[net]

    def snapshot(self):
        if self.geometry is None:
            self.geometry = routing_snapshot(_View(self.board))
        return self.geometry

    def expired(self):
        seconds = self.limits.get("max_seconds", 0)
        if seconds and perf_counter()-self.started >= seconds:
            self.stats["stopped"] = "max_seconds"
            return True
        return False

    def advance(self):
        if self.expired():
            return False
        if self.stats["expansions"] >= self.limits.get("max_expansions", 5000):
            self.stats["stopped"] = "max_expansions"
        if self.stats["stopped"]:
            return False
        self.stats["expansions"] += 1
        return True

    def detachable(self, track, ends, ignore=()):
        """Only retract a free tip. Reject possible intermediate taps and branches."""
        for other in self.by_net[track.GetNetname()]:
            if (_uid(other) == _uid(track) or _uid(other) in ignore
                    or not other.IsOnLayer(track.GetLayer())):
                continue
            if not track.HitTest(other.GetBoundingBox(), False):
                continue
            if not any(other.HitTest(k.VECTOR2I(*p)) for p in ends):
                return False
        return True

    def within_budget(self, changes):
        length = vias = 0
        for change in changes:
            growth = sum(_length(line["points"]) for line in change["add"])
            for uid, points in change["edits"].items():
                growth += _length(points) - round(self.by_id[uid].GetLength())
            count = len(change["vias"])
            caps = self.limits.get("per_net", {}).get(change["net"], {})
            if (("max_added_length_mm" in caps and growth > round(caps["max_added_length_mm"]*_MM))
                    or count > caps.get("max_added_vias", count)):
                return False
            length += growth
            vias += count
        return (length <= round(self.limits.get("max_added_length_mm", 25)*_MM)
                and vias <= self.limits.get("max_added_vias", 2))

    def candidate(self, *changes):
        if self.expired():
            return
        if not self.within_budget(changes):
            self.skipped["budget"] += 1
            return
        net = changes[0]["net"]
        plan = dict(version=2, net=net, objective=self.objective,
                    changes=list(changes), moves={})
        if net not in self.existing:
            self.existing[net] = {point for item in self.by_net[net] for point in anchors(item)}
        try:
            check_geometry(self.by_id, self.existing[net], plan, self.limits)
        except ValueError:
            self.skipped["scope"] += 1
            return
        identity = digest(plan)
        if identity not in self.seen:
            self.seen.add(identity)
            self.stats["candidates"] += 1
            # Several alternatives can share a primary path and via locations.
            yield deepcopy(plan)

    def legal(self, net, layer, width, clearance, path):
        floors = self.rules(net)
        if width < floors.get("track_width", 0) or width != self.pair_widths.get(net, width):
            return False
        clearance = max(clearance, floors.get("clearance", 0))
        geometry = self.snapshot()
        return all(geometry.legal_segment(net, layer, a, b, width, clearance)
                   for a, b in pairwise(path))

    def gaps(self):
        found = []
        seen = set()
        for finding in self.report.get("unconnected_items", ()):
            ids = tuple(sorted(i.get("uuid", "") for i in finding.get("items", ())))
            if (len(ids) != 2 or ids[0] == ids[1] or ids in seen
                    or not all(i in self.by_id for i in ids)):
                continue
            seen.add(ids)
            left, right = map(self.by_id.get, ids)
            net = left.GetNetname()
            if not self.selected(net) or right.GetNetname() != net:
                continue
            self.stats["gaps"] += 1
            a, b = min(product(anchors(left), anchors(right)), key=lambda p: (_distance(*p), p))
            for layer in self.layers:
                if a != b and left.IsOnLayer(layer) and right.IsOnLayer(layer):
                    found.append((_distance(a, b), net, a, b, layer, *ids))
        return sorted(found)

    def crossings(self, net, layer, width, clearance, path):
        """Find all straight copper collisions, including ineligible blockers."""
        line = LineString(path)
        hits = []
        radius = (width+1)//2
        indices = self.index.query(line, predicate="dwithin",
                                   distance=radius + self.reach + max(1, clearance))
        for i in indices:
            track = self.straights[i]
            name, uid = track.GetNetname(), _uid(track)
            if track.GetLayer() != layer or name == net:
                continue
            margin = radius + (track.GetWidth()+1)//2 + max(1, clearance, track.GetOwnClearance(layer))
            if line.distance(self.index.geometries[i]) >= margin:
                continue
            hits.append(track)
            self.blockers[net, uid] = dict(
                primary=net, net=name, uuid=uid, layer=layer, width_nm=track.GetWidth(),
                locked=track.IsLocked(), grouped=bool(track.GetParentGroup()),
                protected=name in self.limits.get("protected_nets", ()),
                editable=uid in self.editable,
                authorized=uid in self.foreign and self.limits.get("strategy") == "reroute")
        return hits

    def scan(self):
        for distance, net, a, b, layer, u, v in self.gaps():
            if distance > 2*self.radius:
                self.skipped["scope"] += 1
                continue
            pair = self.by_id[u], self.by_id[v]
            floors = self.rules(net)
            nc = pair[0].GetNet().GetNetClassSlow()
            widths = [item.GetWidth() for item in pair if item.GetClass() in ("PCB_TRACK", "PCB_ARC")]
            default = nc.GetTrackWidth() or self.settings.GetCurrentTrackWidth()
            width = max(self.settings.m_TrackMinWidth, floors.get("track_width", 0),
                        self.pair_widths.get(net, min(widths, default=default)))
            clearance = max(self.settings.m_MinClearance, floors.get("clearance", 0),
                            nc.GetClearance(), *(t.GetOwnClearance(layer) for t in pair))
            for path in _paths(a, b):
                if not self.advance():
                    return
                hits = self.crossings(net, layer, width, clearance, path)
                yield pair, net, layer, width, clearance, path, hits

    def bypass(self, tracks, ends, reserved, primary_radius, spacing, clearance):
        """Optionally bridge on another layer, retaining the original endpoints."""
        if (self.limits.get("max_added_vias", 2) < 2
                or not {k.F_Cu, k.B_Cu}.issubset(self.layers)):
            return
        settings = self.settings
        a, b = ends
        track = tracks[0]
        net, width = track.GetNetname(), track.GetWidth()
        nc = track.GetNet().GetNetClassSlow()
        floors = self.rules(net)
        drill = max(settings.m_MinThroughDrill, floors.get("hole_size", 0),
                    nc.GetViaDrill() or settings.GetCurrentViaDrill())
        diameter = max(settings.m_ViasMinSize, floors.get("via_diameter", 0),
                       nc.GetViaDiameter() or settings.GetCurrentViaSize(),
                       drill + max(1, 2*settings.m_ViasMinAnnularWidth))
        if _distance(a, b) < max(diameter, drill + settings.m_HoleToHoleMin):
            return
        geometry = self.snapshot()
        margin = max(spacing + (diameter+1)//2,
                     primary_radius + (drill+1)//2 + settings.m_HoleClearance)
        for p in (a, b):
            if (reserved.distance(Point(p)) < margin
                    or not geometry.legal_via(net, p, diameter, drill, clearance)):
                return
        vias = [dict(at=list(p), diameter=diameter, drill=drill) for p in (a, b)]
        for other in self.layers:
            if other == track.GetLayer():
                continue
            for path in _paths(a, b):
                if not self.advance():
                    return
                if self.legal(net, other, width, clearance, path):
                    yield _change(net, {_uid(t): [] for t in tracks}, [_line(other, width, path)], vias)

    def span(self, hits):
        """Find the two external contacts of one short unbranched obstacle."""
        if any(_uid(t) not in self.foreign for t in hits):
            self.skipped["fixed_or_unauthorized"] += 1
            return
        if len(hits) > 4 or len({(t.GetNetname(), t.GetWidth()) for t in hits}) != 1:
            self.skipped["multiple_blockers"] += 1
            return
        contacts = defaultdict(list)
        for t in hits:
            a, b = anchors(t)
            contacts[a].append(b)
            contacts[b].append(a)
        ends = [p for p, neighbors in contacts.items() if len(neighbors) == 1]
        if len(ends) != 2 or any(len(group) > 2 for group in contacts.values()):
            self.skipped["multiple_blockers"] += 1
            return
        # A separate cycle also has zero external contacts.
        visited = set()
        current = ends[0]
        while current is not None:
            visited.add(current)
            current = next((p for p in contacts[current] if p not in visited), None)
        if len(visited) != len(contacts):
            self.skipped["multiple_blockers"] += 1
            return
        ids = set(map(_uid, hits))
        if any(not self.detachable(t, set(anchors(t)).intersection(ends), ids) for t in hits):
            self.skipped["possible_tap"] += 1
            return
        return ends

    def displace(self, net, layer, width, clearance, path, hits):
        hits = sorted(hits, key=_uid)
        ends = self.span(hits)
        if not ends:
            return
        track = hits[0]
        name = track.GetNetname()
        # All omitted straight tracks were tested by crossings(). Pads, arcs,
        # vias, rule areas and fixed traces still apply to the primary trace.
        if self.fixed is None:
            self.fixed = self.snapshot().with_tracks(_View(self.board, self.foreign))
        if not all(self.fixed.legal_segment(net, layer, a, b, width, clearance)
                   for a, b in pairwise(path)):
            self.skipped["fixed_obstacle"] += 1
            return
        primary = _change(net, add=[_line(layer, width, path)])
        reserved = LineString(path)
        gap = max(1, self.settings.m_MinClearance, self.rules(name).get("clearance", 0),
                  *(t.GetOwnClearance(layer) for t in hits))
        spacing = (width+1)//2 + max(clearance, gap)
        margin = spacing + (track.GetWidth()+1)//2
        a, b = ends
        routes = chain(_paths(a, b), _detours(a, b, margin, self.radius, path))
        for route in routes:
            if not self.advance():
                return
            if (reserved.distance(LineString(route)) >= margin
                    and self.legal(name, layer, track.GetWidth(), gap, route)):
                edits = {_uid(t): [] for t in hits}
                edits[_uid(track)] = list(map(list, route))
                secondary = _change(name, edits)
                yield from self.candidate(primary, secondary)
        for secondary in self.bypass(hits, ends, reserved, (width+1)//2, spacing, gap):
            yield from self.candidate(primary, secondary)

    def reconnect(self, track, tip, target, clearance):
        if _uid(track) not in self.editable:
            return
        a, b = anchors(track)
        fixed = b if a == tip else a
        if fixed == target or not self.detachable(track, [fixed]):
            return
        net, width, layer = track.GetNetname(), track.GetWidth(), track.GetLayer()
        routes = chain(_paths(fixed, target),
                       _detours(fixed, target, width+clearance, self.radius))
        for path in routes:
            if not self.advance():
                return
            if not self.legal(net, layer, width, clearance, path):
                continue
            points = list(map(list, path))
            if fixed == b:
                points.reverse()
            yield from self.candidate(_change(net, {_uid(track): points}))

    def opens(self, crossings):
        pending = {}
        for pair, net, layer, width, clearance, path, hits in crossings:
            if self.stats["stopped"] or self.expired():
                return
            if hits:
                yield from self.displace(net, layer, width, clearance, path, hits)
            for item, tip, target in zip(pair, (path[0], path[-1]), (path[-1], path[0])):
                if _uid(item) in self.editable:
                    pending[_uid(item), tip, target] = clearance
        for (uid, tip, target), clearance in pending.items():
            if self.stats["stopped"]:
                return
            yield from self.reconnect(self.by_id[uid], tip, target, clearance)

    def shortcuts(self):
        """Replace an unbranched two-segment elbow between fixed anchors."""
        joints = defaultdict(list)
        for track in self.tracks:
            net = track.GetNetname()
            if self.selected(net):
                a, b = anchors(track)
                for tip, far in ((a, b), (b, a)):
                    joints[net, track.GetLayer(), tip].append((_uid(track), far))
        for (net, layer, tip), entries in sorted(joints.items()):
            if len(entries) != 2:
                continue
            if not self.advance():
                return
            (u, a), (v, b) = sorted(entries)
            left, right = self.by_id[u], self.by_id[v]
            if (left.GetWidth() != right.GetWidth() or a == b
                    or not self.detachable(left, [a], [v]) or not self.detachable(right, [b], [u])):
                continue
            clearance = max(left.GetOwnClearance(layer), right.GetOwnClearance(layer))
            for path in _paths(a, b):
                if self.objective == "tracks" and len(path) >= 3:
                    continue
                if self.objective == "length" and _length(path) >= _length((a, tip, b)):
                    continue
                if self.legal(net, layer, left.GetWidth(), clearance, path):
                    yield from self.candidate(_change(net, {u: list(map(list, path)), v: []}))

    def run(self, crossings=None):
        self.objective = self.limits.get("objective") or "opens"
        cap = self.limits.get("max_candidates", 3)
        if self.limits.get("strategy") != "reroute" or cap <= 0 or not self.layers:
            return
        if self.objective == "opens":
            plans = self.opens(self.scan() if crossings is None else crossings)
        elif self.objective in ("length", "tracks"):
            plans = self.shortcuts()
        else:
            return
        for plan in plans:
            yield plan
            if self.stats["candidates"] >= cap:
                self.stats["stopped"] = "max_candidates"
                return


def propose(board, report, limits):
    """Yield independent, unvalidated v2 reroutes against one immutable snapshot."""
    if limits.get("strategy") != "reroute":
        return
    yield from _Search(board, report, limits).run()


def analyze(board, report, limits):
    """Identify straight blockers even when replacement is disabled."""
    search = _Search(board, report, limits)
    # Complete the diagnostic scan before an early proposal can consume the cap.
    crossings = list(search.scan())
    if limits.get("strategy") == "reroute":
        for _ in search.run(crossings):
            pass
    return dict(search.stats, blockers=[search.blockers[key] for key in sorted(search.blockers)],
                skipped=dict(search.skipped), repair_radius_mm=limits.get("repair_radius_mm", 5),
                validated=False)
