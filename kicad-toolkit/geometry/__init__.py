"""Read-only KiCad 10 routing geometry. All coordinates and distances are nm.

Pass the applicable net/rule clearance to the queries. This snapshot checks
physical geometry and board minima. It neither runs custom DRC nor refills
zones. Rebuild after board changes.
"""
from dataclasses import dataclass
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from itertools import chain

import pcbnew as k
import shapely as sh
from shapely.geometry import LineString, Point, Polygon


_ERROR = 100  # nm, maximum error requested for KiCad's curved copper
_routing_cache = ContextVar("routing_cache", default=None)


@contextmanager
def copper_search():
    """Scope spatial reuse to one project with immutable footprints, rules and outline."""
    token = _routing_cache.set([])
    try:
        yield
    finally:
        _routing_cache.reset(token)


def routing_snapshot(board):
    """Routing view excludes mutable pours. Always rebuild outside copper-only searches."""
    cache = _routing_cache.get()
    if cache is None:
        return BoardGeometry(board)
    if not cache:
        cache.append(BoardGeometry(board))
    else:
        cache[0] = cache[0].with_tracks(board)
    return cache[0]


def _ring(c):
    return [(v.x, v.y) for v in c.CPoints()]


def _polygon(ps):
    parts = []
    for i in range(ps.OutlineCount()):
        shell = _ring(ps.COutline(i))
        if len(shell) < 3:
            continue
        holes = [_ring(ps.CHole(i, j)) for j in range(ps.HoleCount(i))]
        p = Polygon(shell, holes)
        # Filled zones may have slits connecting holes to the exterior.
        parts.append(p if p.is_valid else p.buffer(0))
    if not parts:
        return Polygon()
    return parts[0] if len(parts) == 1 else sh.union_all(parts)


def _shape(item, layer):
    ps = k.SHAPE_POLY_SET()
    item.TransformShapeToPolygon(ps, layer, 0, _ERROR, k.ERROR_OUTSIDE)
    return _polygon(ps)


def _local(item):
    return item.GetLocalClearance() or 0


def _point(xy):
    return (isinstance(xy, (tuple, list)) and len(xy) == 2
            and all(type(v) is int and -(2**31) <= v < 2**31 for v in xy))


@dataclass(frozen=True, slots=True)
class _Feature:
    geom: sh.Geometry
    net: str
    kind: str
    gap: int = 0
    radius: int = 0
    bore: int = 0  # radius of the concentric via drill

    def blocks(self, net, via):
        if self.kind == "no_tracks":
            return not via
        if self.kind == "no_vias":
            return via
        if via and self.kind in ("pad", "hole", "via"):
            return True  # no via-in-pad or overlapping holes
        return not self.net or self.net != net


class _Layer:
    def __init__(self, features):
        self.features = features
        self.tree = sh.STRtree([f.geom for f in features])
        self.reach = max((max(f.radius, f.bore) + f.gap for f in features), default=0)

    def nearby(self, geom, margin):
        for i in self.tree.query(geom, predicate="dwithin", distance=margin + self.reach):
            yield self.features[i]


class BoardGeometry:
    """Snapshot in physical layer order. Missing or broken Edge.Cuts fail closed."""

    def __init__(self, board):
        self.layers: list[int] = list(board.GetEnabledLayers().CuStack())
        settings = board.GetDesignSettings()
        self._clearance = settings.m_MinClearance
        self._edge = max(0, settings.m_CopperEdgeClearance)
        self._edge_error = 0
        self._hole = settings.m_HoleClearance
        self._holes = settings.m_HoleToHoleMin
        self._width = settings.m_TrackMinWidth
        self._drill = settings.m_MinThroughDrill
        self._diameter = settings.m_ViasMinSize
        self._annular = settings.m_ViasMinAnnularWidth

        edges = k.SHAPE_POLY_SET()
        self.outline = (_polygon(edges) if board.GetBoardPolygonOutlines(edges, False)
                        else Polygon())
        self._boundary = self.outline.boundary
        sh.prepare(self.outline)
        features = {layer: [] for layer in self.layers}
        self._tracks(features, board)
        self._track_counts = {layer: len(items) for layer, items in features.items()}
        for fp in board.GetFootprints():
            self._pads(features, fp)
            for z in fp.Zones():
                self._zone(features, z)
            for item in chain(fp.GraphicalItems(), fp.GetFields()):
                self._drawing(features, item, settings.m_MaxError)
        for z in board.Zones():
            self._zone(features, z)
        for item in board.GetDrawings():
            self._drawing(features, item, settings.m_MaxError)
        self._index = {layer: _Layer(items) for layer, items in features.items()}

    def with_tracks(self, board):
        """Share static obstacles and unmodified layer trees across copper-only steps."""
        updated = copy(self)
        updated._index = self._index.copy()
        updated._track_counts = self._track_counts.copy()
        tracks = {layer: [] for layer in self.layers}
        self._tracks(tracks, board)
        for layer, items in tracks.items():
            saved = self._index[layer].features
            n = self._track_counts[layer]
            if items != saved[:n]:
                updated._index[layer] = _Layer(items + saved[n:])
                updated._track_counts[layer] = len(items)
        return updated

    def _tracks(self, features, board):
        for t in board.GetTracks():
            net = t.GetNetname()
            if isinstance(t, k.PCB_VIA):
                at = Point(tuple(t.GetPosition()))
                bore = (t.GetDrillValue() + 1) // 2
                for layer in self.layers:
                    if t.IsOnLayer(layer):
                        radius = (t.GetWidth(layer) + 1) // 2
                        features[layer].append(_Feature(at, net, "via", t.GetOwnClearance(layer),
                                                       radius, bore))
            elif t.GetLayer() in features:
                layer = t.GetLayer()
                if isinstance(t, k.PCB_ARC):
                    f = _Feature(_shape(t, layer), net, "track", t.GetOwnClearance(layer))
                else:
                    a, b = tuple(t.GetStart()), tuple(t.GetEnd())
                    f = _Feature(Point(a) if a == b else LineString([a, b]), net,
                                 "track", t.GetOwnClearance(layer), (t.GetWidth() + 1) // 2)
                features[layer].append(f)

    def _pads(self, features, fp):
        footprint_gap = _local(fp)
        for pad in fp.Pads():
            gap = max(footprint_gap, _local(pad))
            net = "" if pad.GetAttribute() == k.PAD_ATTRIB_NPTH else pad.GetNetname()
            for layer in self.layers:
                if pad.IsOnLayer(layer):
                    features[layer].append(_Feature(_shape(pad, layer), net, "pad",
                                                   max(gap, pad.GetOwnClearance(layer))))
            # HasDrilledHole excludes routed slots. HasHole includes both.
            if pad.HasHole():
                ps = k.SHAPE_POLY_SET()
                if pad.TransformHoleToPolygon(ps, 0, _ERROR, k.ERROR_OUTSIDE):
                    hole = _Feature(_polygon(ps), net, "hole", max(gap, self._hole))
                    for items in features.values():
                        items.append(hole)

    def _drawing(self, features, item, error):
        layer = item.GetLayer()
        if layer == k.Edge_Cuts and isinstance(item, k.PCB_SHAPE):
            if item.GetShape() in (k.SHAPE_T_ARC, k.SHAPE_T_CIRCLE, k.SHAPE_T_BEZIER):
                self._edge_error = error
        if layer in features and (not hasattr(item, "IsVisible") or item.IsVisible()):
            net = item.GetNetname() if hasattr(item, "GetNetname") else ""
            features[layer].append(_Feature(_shape(item, layer), net, "drawing"))

    @staticmethod
    def _zone(features, zone):
        for layer, items in features.items():
            if not zone.IsOnLayer(layer):
                continue
            if zone.GetIsRuleArea():
                tracks = zone.GetDoNotAllowTracks()
                vias = zone.GetDoNotAllowVias()
                if tracks or vias:
                    kind = "keepout" if tracks and vias else "no_tracks" if tracks else "no_vias"
                    items.append(_Feature(_polygon(zone.Outline()), "", kind))
                continue
            gap = max(_local(zone), zone.GetOwnClearance(layer))
            if zone.HasFilledPolysForLayer(layer):
                fill = _polygon(zone.GetFilledPolysList(layer))
                if not fill.is_empty:
                    items.append(_Feature(fill, zone.GetNetname(), "plane", gap))
                    continue
            if not zone.IsFilled():
                # KiCad can return an allocated but empty polygon set before fill.
                items.append(_Feature(_polygon(zone.Outline()), zone.GetNetname(), "unfilled", gap))

    def obstacles(self, net: str, layer: int, clearance: int) -> list[sh.Geometry]:
        """Track obstacles expanded by exactly the requested clearance in nm.

        Board containment is separate (outline). Via-only keepouts are checked
        by legal_via. Round offsets here are polygonal. The legality queries
        measure distances directly, including analytic track and via radii.
        """
        if type(clearance) is not int or clearance < 0:
            raise ValueError("Expected nonnegative clearance in nm")
        result = []
        for f in self._index[layer].features:
            if f.blocks(net, False) and not f.geom.is_empty:
                d = max(f.radius, f.bore) + clearance
                result.append(f.geom.buffer(d, quad_segs=64) if d else f.geom)
        return result

    def _inside(self, path, radius, gap):
        margin = radius + max(self._edge, gap) + self._edge_error
        return self.outline.covers(path) and self._boundary.distance(path) >= margin

    def _free(self, net, layer, path, radius, gap, drill=0):
        margin = radius + max(gap, self._hole, self._holes if drill else 0)
        for f in self._index[layer].nearby(path, margin):
            if not f.blocks(net, bool(drill)):
                continue
            # Compare the four possible copper/drill pairs independently.
            # Even with zero clearance, touching foreign copper is a short.
            minimum = radius + f.radius
            if f.net != net:
                minimum += max(1, gap, f.gap)
                if f.bore:
                    minimum = max(minimum, radius + f.bore + self._hole)
                if drill:
                    minimum = max(minimum, drill + f.radius + self._hole)
            if drill and (f.kind == "hole" or f.bore):
                minimum = max(minimum, drill + f.bore + self._holes)
            if path.distance(f.geom) < minimum:
                return False
        return True

    def legal_segment(self, net: str, layer: int, a, b, width: int, clearance: int) -> bool:
        """Check a nonzero round-ended track against the existing board."""
        if not (isinstance(net, str) and net and type(layer) is int and layer in self._index
                and _point(a) and _point(b) and tuple(a) != tuple(b)
                and type(width) is int and width >= max(1, self._width)
                and type(clearance) is int and clearance >= 0):
            return False
        path = LineString([a, b])
        radius, gap = (width + 1) // 2, max(clearance, self._clearance)
        return self._inside(path, radius, gap) and self._free(net, layer, path, radius, gap)

    def legal_via(self, net: str, at, diameter: int, drill: int, clearance: int) -> bool:
        """Check a through via across every enabled copper layer."""
        if not (isinstance(net, str) and net and _point(at)
                and type(diameter) is int and type(drill) is int
                and drill >= max(1, self._drill) and diameter >= self._diameter
                and diameter - drill >= max(1, 2 * self._annular)
                and type(clearance) is int and clearance >= 0):
            return False
        path = Point(at)
        radius, gap = (diameter + 1) // 2, max(clearance, self._clearance)
        return self._inside(path, radius, gap) and all(
            self._free(net, l, path, radius, gap, (drill + 1) // 2) for l in self.layers)

    def planes(self, net, layer):
        """Return stored filled zone shapes only, preserving islands and holes."""
        return [f.geom for f in self._index[layer].features if f.kind == "plane" and f.net == net]

    def copper_at(self, net, layer, at):
        """Whether the point hits this net's conductive footprint (including barrels)."""
        p = Point(at)
        return any(f.net == net and f.kind in ("track", "via", "pad", "drawing", "plane")
                   and p.distance(f.geom) <= f.radius for f in self._index[layer].nearby(p, 0))
