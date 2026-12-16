"""Locality of a non-placement v2 request, measured on the original board."""
from itertools import chain
from math import isfinite

from core import require


def anchors(item):
    if item.GetClass() in ("PCB_TRACK", "PCB_ARC"):
        return tuple(item.GetStart()), tuple(item.GetEnd())
    return (tuple(item.GetPosition()),)


def _point(point):
    require(isinstance(point, (list, tuple)) and len(point) == 2 and
            all(type(x) is int and abs(x) < 2**31 for x in point), "Invalid nm coordinate")
    return tuple(point)


def _copper(change, tracks):
    for uid, points in change.get("edits", {}).items():
        item = tracks.get(uid)
        require(item is not None and item.GetNetname() == change["net"], "Unknown reroute item")
        if item.GetClass() == "PCB_VIA":
            width = max(item.GetWidth(layer) for layer in item.GetLayerSet().CuStack())
        else:
            require(item.GetClass() == "PCB_TRACK", "Unsupported reroute edit")
            width = item.GetWidth()
        # Cover the original even for deletions and shortened replacements.
        for point in chain(anchors(item), points):
            yield _point(point), width
    for line in change.get("add", ()):
        for point in line["points"]:
            yield _point(point), line["width"]
    for via in change.get("vias", ()):
        yield _point(via["at"]), via["diameter"]


def check_geometry(tracks, existing, plan, limits):
    """Test full end caps in doubled nm. Convexity covers the intervening lines."""
    require(limits.get("strategy") == "reroute", "Rerouting requires explicit strategy")
    radius = limits.get("repair_radius_mm", 5)
    require(type(radius) in (float, int) and isfinite(radius) and radius > 0,
            "Invalid repair radius")
    diameter = 2 * round(radius * 1_000_000)
    primary = plan["net"]
    changes = plan["changes"]
    require(changes and changes[0]["net"] == primary, "Missing primary reroute")
    require(all(c["net"] in limits.get("reroute_nets", ()) for c in changes[1:]),
            "Unauthorized blocker net")
    original = list(_copper(changes[0], tracks))
    touched = {p for p, _ in original if p in existing}
    require(touched, "Reroute needs an existing primary anchor within the repair radius")
    xs, ys = zip(*touched)
    cx, cy = min(xs) + max(xs), min(ys) + max(ys)
    secondary = chain.from_iterable(_copper(c, tracks) for c in changes[1:])
    for (x, y), width in chain(original, secondary):
        require(type(width) is int and 0 < width <= diameter and
                (2*x - cx)**2 + (2*y - cy)**2 <= (diameter - width)**2,
                "Copper outside repair radius")


def check_scope(board, plan, limits):
    """Require one disk around the primary repair, independent of blocker edits.

    The centre is the bounding-box midpoint of touched, pre-existing primary
    anchors. Neither free bends nor secondary nets can extend the scope.
    """
    tracks = {t.m_Uuid.AsString(): t for t in board.GetTracks()}
    existing = {p for item in chain(tracks.values(), board.GetPads())
                if item.GetNetname() == plan["net"] for p in anchors(item)}
    check_geometry(tracks, existing, plan, limits)
