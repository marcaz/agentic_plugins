"""Read-only, same-side placement proposals for isolated pads and trace ends.

The footprint envelope is conservative. As with routing, only validation on a
refilled candidate can establish connectivity, clearances and rule compliance.
"""
from collections import Counter, defaultdict
from itertools import chain, pairwise
from math import isqrt
from time import perf_counter

import pcbnew as k
from shapely import box

from geometry import BoardGeometry


def _uid(item):
    return item.m_Uuid.AsString()


def _distance(a, b):
    squared = (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2
    root = isqrt(squared)
    return root + (squared - root * root > root)


def _paths(a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    d = min(abs(dx), abs(dy))
    if not d or abs(dx) == abs(dy):
        yield [a, b]
    else:
        x, y = d if dx > 0 else -d, d if dy > 0 else -d
        yield [a, (a[0] + x, a[1] + y), b]
        yield [a, (b[0] - x, b[1] - y), b]


def _fixed(item):
    return item.IsLocked() or item.GetParentGroup() is not None


def _targets(fp, pads, attached, gaps, objective):
    if attached:
        if objective != "length" or len(attached) != 1:
            return
        pad, t = attached[0]
        if t.GetClass() != "PCB_TRACK" or _fixed(t):
            return
        a, b = tuple(t.GetStart()), tuple(t.GetEnd())
        if tuple(pad.GetPosition()) in (a, b):
            yield pad, t, b if tuple(pad.GetPosition()) == a else a
    elif objective == "opens":
        for pad in pads:
            for other in gaps[_uid(pad)]:
                if other.GetClass() == "PAD" and _uid(other.GetParentFootprint()) == _uid(fp):
                    continue
                if other.GetClass() in ("PCB_TRACK", "PCB_ARC"):
                    ends = (tuple(other.GetStart()), tuple(other.GetEnd()))
                    for end in sorted(ends, key=lambda p: _distance(tuple(pad.GetPosition()), p)):
                        yield pad, other, end
                else:
                    yield pad, other, tuple(other.GetPosition())


def _fits(fp, pads, delta, obstacles, tracks, geometry, settings):
    # Test the whole body against cutouts, fixed parts and placement keepouts.
    bounds = fp.GetBoundingBox(False, False).GetWithOffset(delta)
    margin = max(0, settings.m_CopperEdgeClearance, settings.m_MinClearance)
    outer = bounds.GetInflated(margin)
    if not geometry.outline.covers(box(outer.GetLeft(), outer.GetTop(),
                                       outer.GetRight(), outer.GetBottom())):
        return False
    if any(bounds.Intersects(obstacle) for obstacle in obstacles):
        return False
    for pad in pads:
        moved = pad.GetBoundingBox().GetWithOffset(delta)
        for t in tracks:
            if t.GetNetname() and t.GetNetname() == pad.GetNetname():
                continue
            if (t.HitTest(moved, False, max(1, settings.m_MinClearance))
                    and any(pad.IsOnLayer(l) and t.IsOnLayer(l) for l in geometry.layers)):
                return False
    return True


def _reconnect(pad, other, start, end, target, layer, geometry, settings, objective, budget):
    net = pad.GetNetname()
    width = (other.GetWidth() if other.GetClass() in ("PCB_TRACK", "PCB_ARC")
             else settings.GetCurrentTrackWidth())
    clearance = max(pad.GetOwnClearance(layer), other.GetOwnClearance(layer))
    if objective == "length":
        budget = _distance(start, target) - 1
    else:
        width = max(width, settings.m_TrackMinWidth)
    for path in _paths(end, target):
        if budget is not None and sum(_distance(a, b) for a, b in pairwise(path)) > budget:
            continue
        if not all(geometry.legal_segment(net, layer, a, b, width, clearance)
                   for a, b in pairwise(path)):
            continue
        points = list(map(list, path))
        if objective == "length":
            if tuple(other.GetStart()) == target:
                points.reverse()
            return dict(edits={_uid(other): points})
        return dict(add=[dict(layer=layer, width=width, points=points)])


def _translations(start, target):
    # Try successively smaller translations. Keep exact off-grid endpoints.
    for fraction in (3, 2, 1):
        dx, dy = ((b - a) * fraction // 4 for a, b in zip(start, target))
        end = start[0] + dx, start[1] + dy
        if end not in (start, target) and max(abs(dx), abs(dy)) < 2**31:
            yield end, k.VECTOR2I(dx, dy)


def propose(board, report, limits):
    """Reconnect selected parts toward airwire or trace endpoints."""
    from .two_terminal import paired_moves
    deadline = perf_counter() + limits["max_seconds"] if limits.get("max_seconds") else None
    movable = limits.get("movable", ())
    remaining = limits.get("max_candidates", 3)
    if not movable or isinstance(movable, str) or remaining <= 0:
        return
    expansions = iter(range(limits.get("max_expansions", 5000)))
    opens = report.get("unconnected_items", ())
    objective = limits.get("objective") or ("opens" if opens else "length")
    if objective not in ("opens", "length"):
        return
    footprints = list(board.GetFootprints())
    refs = Counter(f.GetReference() for f in footprints)
    tracks = list(board.GetTracks())
    items = [*board.GetPads(), *tracks]
    counts = Counter(map(_uid, items))
    unique = {_uid(i): i for i in items if counts[_uid(i)] == 1}
    gaps = defaultdict(list)
    for finding in opens:
        ids = [i.get("uuid") for i in finding.get("items", ())]
        if len(ids) == 2 and ids[0] != ids[1] and all(i in unique for i in ids):
            a, b = map(unique.get, ids)
            if a.GetNetname() == b.GetNetname():
                gaps[ids[0]].append(b)
                gaps[ids[1]].append(a)

    settings = board.GetDesignSettings()
    layers = list(board.GetEnabledLayers().CuStack())
    allowed = set(limits.get("layers", layers))
    budget = limits.get("max_added_length_mm")
    budget_nm = None if budget is None else round(budget * 1_000_000)
    geometry = None
    seen = set()
    for fp in sorted(footprints, key=lambda f: f.GetReference()):
        if deadline and perf_counter() >= deadline:
            return
        ref = fp.GetReference()
        if not ref or ref not in movable or refs[ref] != 1 or _fixed(fp):
            continue
        pads = list(fp.Pads())
        if (any(_fixed(i) for i in chain(pads, fp.GraphicalItems(), fp.GetFields()))
                or any(fp.Zones()) or any(i.GetLayer() == k.Edge_Cuts for i in fp.GraphicalItems())
                or any(_uid(p) not in unique or p.GetNetname() in limits.get("protected_nets", ())
                       for p in pads)):
            continue
        obstacles = [f.GetBoundingBox(False, False).GetInflated(settings.m_MinClearance)
                     for f in footprints if f.GetReference() != ref]
        obstacles.extend(z.GetBoundingBox() for z in board.Zones()
                         if z.GetIsRuleArea() and (z.GetDoNotAllowFootprints() or z.GetDoNotAllowPads()))
        attached = [(pad, t) for pad in pads for t in tracks
                    if t.GetNetname() == pad.GetNetname()
                    and any(pad.IsOnLayer(l) and t.IsOnLayer(l) for l in layers)
                    and t.HitTest(pad.GetBoundingBox(), False)]
        if len(pads) == 2 and all(gaps[_uid(p)] or any(a is p for a, _ in attached)
                                  for p in pads):
            # Never fall back to moving just one of two known leads.
            for plan in paired_moves(board, fp, pads, attached, gaps, unique, obstacles,
                                     objective, limits, deadline, expansions):
                yield plan
                remaining -= 1
                if not remaining:
                    return
            continue
        for pad, other, target in _targets(fp, pads, attached, gaps, objective):
            net = pad.GetNetname()
            if not net or ("nets" in limits and net not in limits["nets"]) or _uid(other) not in unique:
                continue
            common = [l for l in layers if l in allowed and pad.IsOnLayer(l) and other.IsOnLayer(l)]
            if not common:
                continue
            if geometry is None:
                geometry = BoardGeometry(board)
            start = tuple(pad.GetPosition())
            pos = fp.GetPosition()
            for end, delta in _translations(start, target):
                if next(expansions, None) is None or (deadline and perf_counter() >= deadline):
                    return
                move = [pos.x + delta.x, pos.y + delta.y, fp.GetOrientationDegrees()]
                if max(abs(move[0]), abs(move[1])) >= 2**31:
                    continue
                if not _fits(fp, pads, delta, obstacles, tracks, geometry, settings):
                    continue
                for layer in common:
                    key = ref, end, _uid(pad), target, layer
                    if key in seen:
                        continue
                    copper = _reconnect(pad, other, start, end, target, layer, geometry,
                                        settings, objective, budget_nm)
                    if not copper:
                        continue
                    seen.add(key)
                    yield dict(net=net, objective=objective, moves={ref: move}, **copper)
                    remaining -= 1
                    if not remaining:
                        return
