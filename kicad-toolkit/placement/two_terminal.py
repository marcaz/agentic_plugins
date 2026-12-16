"""Joint local search for a pair of independently anchored terminals."""
from dataclasses import dataclass
from itertools import pairwise, product
from time import perf_counter

import pcbnew as k
from shapely import LineString, Point, box

from geometry import BoardGeometry
from geometry.rules import minimums
from . import _distance, _fits, _fixed, _paths, _uid


_MM = 1_000_000
_VIA_PENALTY = 2 * _MM  # equivalent added trace length in the ranking only


class _Stationary:
    """Snapshot without the moving part and the two traces being replaced."""

    def __init__(self, board, fp, edits):
        self.board = board
        self.ref = fp.GetReference()
        self.tracks = [t for t in board.GetTracks() if _uid(t) not in edits]

    def __getattr__(self, key):
        return getattr(self.board, key)

    def GetTracks(self):
        return self.tracks

    def GetFootprints(self):
        return (f for f in self.board.GetFootprints() if f.GetReference() != self.ref)


@dataclass
class _Lead:
    net: str
    target: tuple
    layer: int
    end_layer: int
    width: int
    gap: int
    rules: dict
    track: object = None


@dataclass
class _Route:
    change: dict
    shapes: list
    growth: int
    congestion: int


def _lead(board, pad, attached, gaps, unique, layers):
    net = pad.GetNetname()
    rules = minimums(board, net)
    settings = board.GetDesignSettings()
    wires = [t for p, t in attached if p is pad]
    start = tuple(pad.GetPosition())
    track = None
    if wires:
        track = other = wires[0]
        if (len(wires) != 1 or _fixed(track) or _uid(track) not in unique
                or track.GetClass() != "PCB_TRACK" or track.GetLayer() not in layers):
            return
        a, b = tuple(track.GetStart()), tuple(track.GetEnd())
        if start not in (a, b) or a == b:
            return
        target = b if start == a else a
        layer = end_layer = track.GetLayer()
        width = track.GetWidth()
        # A tap halfway along this trace would be stranded by replacing it.
        excluded = {_uid(track), _uid(pad)}
        for uid, item in unique.items():
            if (uid not in excluded and item.GetNetname() == net
                    and item.IsOnLayer(layer) and track.HitTest(item.GetBoundingBox(), False)
                    and not item.HitTest(k.VECTOR2I(*target))):
                return
    else:
        neighbors = {_uid(i): i for i in gaps[_uid(pad)]}
        if len(neighbors) != 1:
            return
        other, = neighbors.values()
        source = [l for l in layers if pad.IsOnLayer(l)]
        dest = [l for l in layers if other.IsOnLayer(l)]
        if not source or not dest:
            return
        layer = next((l for l in source if l in dest), source[0])
        end_layer = layer if layer in dest else dest[0]
        if layer != end_layer and not {k.F_Cu, k.B_Cu} <= set(layers):
            return
        width = settings.GetCurrentTrackWidth()
        if other.GetClass() in ("PCB_TRACK", "PCB_ARC"):
            target = min((tuple(other.GetStart()), tuple(other.GetEnd())),
                         key=lambda p: _distance(start, p))
            width = other.GetWidth()
        else:
            target = tuple(other.GetPosition())
        width = max(width, settings.m_TrackMinWidth, rules.get("track_width", 0))
    gap = max(1, settings.m_MinClearance, rules.get("clearance", 0),
              pad.GetOwnClearance(layer), other.GetOwnClearance(end_layer))
    return _Lead(net, target, layer, end_layer, width, gap, rules, track)


def _poses(fp, leads, radius):
    # Rotate a detached copy so KiCad handles off-centre and back-side pads.
    origin = tuple(fp.GetPosition())
    for turn in (0, 90, -90, 180):
        trial = k.FOOTPRINT(fp)
        trial.SetOrientationDegrees(fp.GetOrientationDegrees() + turn)
        pads = {p.GetNetname(): p for p in trial.Pads()}
        shifts = [tuple(b-a for a, b in zip(pads[l.net].GetPosition(), l.target))
                  for l in leads]
        mean = tuple((a+b)//2 for a, b in zip(*shifts))
        offsets = dict.fromkeys([(0, 0)] if turn else [])
        for vector in (mean, *shifts):
            span = max(1, radius, _distance(vector, (0, 0)))
            for step in (4, 3, 2, 1):
                # Round toward zero to stay within the radius in all quadrants.
                delta = tuple((1 if v >= 0 else -1) * (abs(v)*radius*step//(4*span))
                              for v in vector)
                offsets[delta] = None
        for delta in offsets:
            if (not turn and delta == (0, 0)) or _distance(delta, (0, 0)) > radius:
                continue
            pos = tuple(a+b for a, b in zip(origin, delta))
            if max(map(abs, pos)) >= 2**31:
                continue
            trial.SetPosition(k.VECTOR2I(*pos))
            yield trial, [pads[l.net] for l in leads]


def _bounds(pad):
    b = pad.GetBoundingBox()
    return box(b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom())


def _routes(lead, pad, foreign, geometry, settings, limits):
    start, target = tuple(pad.GetPosition()), lead.target
    if start == target:
        return
    net, width, gap = lead.net, lead.width, lead.gap
    caps = limits.get("per_net", {}).get(net, {})
    vias = []
    spans = [(lead.layer, start, target)]
    if lead.layer != lead.end_layer:
        if not limits.get("max_added_vias", 2) or not caps.get("max_added_vias", 1):
            return
        at = tuple((a+b)//2 for a, b in zip(start, target))
        drill = max(settings.GetCurrentViaDrill(), settings.m_MinThroughDrill,
                    lead.rules.get("hole_size", 0))
        diameter = max(settings.GetCurrentViaSize(), settings.m_ViasMinSize,
                       drill + 2*settings.m_ViasMinAnnularWidth, lead.rules.get("via_diameter", 0))
        if (not geometry.legal_via(net, at, diameter, drill, gap)
                or _bounds(pad).distance(Point(at)) <= (diameter+1)//2):
            return
        vias.append(dict(at=list(at), diameter=diameter, drill=drill))
        spans = [(lead.layer, start, at), (lead.end_layer, at, target)]

    for paths in product(*(_paths(a, b) for _, a, b in spans)):
        segments = [(layer, a, b) for (layer, _, _), path in zip(spans, paths)
                    for a, b in pairwise(path)]
        growth = sum(_distance(a, b) for _, a, b in segments)
        if lead.track:
            growth -= round(lead.track.GetLength())
        if ("max_added_length_mm" in caps and growth > round(caps["max_added_length_mm"]*_MM)
                or not all(geometry.legal_segment(net, l, a, b, width, gap)
                           for l, a, b in segments)):
            continue
        # Charge one trace width per segment without a spare routing lane.
        congestion = sum(width for l, a, b in segments
                         if not geometry.legal_segment(net, l, a, b, width, gap+width))
        shapes = [(l, LineString(path), (width+1)//2)
                  for (l, _, _), path in zip(spans, paths)]
        if vias:
            shapes.append((None, Point(at), (diameter+1)//2))
        if any((l is None or foreign.IsOnLayer(l)) and g.distance(_bounds(foreign)) < r+gap
               for l, g, r in shapes):
            continue
        change = dict(net=net, edits={}, add=[], vias=vias)
        if lead.track:
            points = list(map(list, paths[0]))
            if tuple(lead.track.GetStart()) == target:
                points.reverse()
            change["edits"][_uid(lead.track)] = points
        else:
            change["add"] = [dict(layer=l, width=width, points=list(map(list, path)))
                             for (l, _, _), path in zip(spans, paths)]
        yield _Route(change, shapes, growth, congestion)


def paired_moves(board, fp, pads, attached, gaps, unique, obstacles, objective, limits,
                 deadline, expansions):
    names = limits.get("nets", [])
    if (not isinstance(names, list) or len({p.GetNetname() for p in pads}) != 2
            or any(not p.GetNetname() or p.GetNetname() not in names for p in pads)):
        return
    stack = list(board.GetEnabledLayers().CuStack())
    layers = [layer for layer in stack if layer in limits.get("layers", stack)]
    leads = [_lead(board, p, attached, gaps, unique, layers) for p in pads]
    if not all(leads):
        return
    has_open = any(lead.track is None for lead in leads)
    if has_open != (objective == "opens"):
        return
    leads.sort(key=lambda l: (l.track is not None, names.index(l.net)))
    view = _Stationary(board, fp, {_uid(l.track) for l in leads if l.track})
    geometry = BoardGeometry(view)
    settings = board.GetDesignSettings()
    radius = round(limits.get("repair_radius_mm", 5)*_MM)
    budget = round(limits.get("max_added_length_mm", 25)*_MM)
    gap = max(l.gap for l in leads)
    ranked = []
    for trial, moved in _poses(fp, leads, radius):
        if next(expansions, None) is None or (deadline and perf_counter() >= deadline):
            break
        if not _fits(trial, moved, k.VECTOR2I(0, 0), obstacles, view.tracks, geometry, settings):
            continue
        options = [_routes(l, p, other, geometry, settings, limits)
                   for l, p, other in zip(leads, moved, reversed(moved))]
        best = None
        for left, right in product(*options):
            growth = left.growth + right.growth
            vias = len(left.change["vias"]) + len(right.change["vias"])
            if (growth > budget or (objective == "length" and growth >= 0)
                    or vias > limits.get("max_added_vias", 2)):
                continue
            if any((a is None or b is None or a == b) and x.distance(y) < r+s+gap
                   for a, x, r in left.shapes for b, y, s in right.shapes):
                continue
            score = growth + left.congestion + right.congestion + vias * _VIA_PENALTY
            if best is None or score < best[0]:
                move = [*trial.GetPosition(), trial.GetOrientationDegrees()]
                best = score, dict(version=2, net=leads[0].net, objective=objective,
                                   changes=[left.change, right.change], moves={fp.GetReference(): move})
        if best:
            ranked.append(best)
    for _, plan in sorted(ranked, key=lambda pair: pair[0]):
        yield plan
