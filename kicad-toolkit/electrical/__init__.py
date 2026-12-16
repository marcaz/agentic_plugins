"""Read-only copper measurements and electrical constraints on exact net names."""

from collections import defaultdict
import math

from shapely import LineString, STRtree

from core import require


_NM = 1_000_000
_BUDGETS = {"max_added_length_mm", "max_added_vias"}
_PAIR = {"nets", "width_mm", "gap_mm", "max_skew_mm", "max_via_delta"}


def _nm(value):
    return round(value * _NM)


def _name(value):
    return isinstance(value, str) and bool(value.strip())


def _distance(value, key, *, positive=False):
    require(type(value) in (float, int) and value >= 0
            and (type(value) is int or math.isfinite(value * _NM))
            and (not positive or 0 < _nm(value) < 2**31), f"Invalid {key}")


def _count(value, key):
    require(type(value) is int and value >= 0, f"Invalid {key}")


def check_settings(limits):
    """Validate the trusted electrical subset without changing review inputs."""
    require(isinstance(limits, dict), "Expected electrical settings")
    per_net = limits.get("per_net", {})
    require(isinstance(per_net, dict), "Expected a per_net object")
    for name, budget in per_net.items():
        require(_name(name) and isinstance(budget, dict) and budget
                and budget.keys() <= _BUDGETS, f"Invalid per_net budget for {name}")
        if "max_added_length_mm" in budget:
            _distance(budget["max_added_length_mm"], "max_added_length_mm")
        if "max_added_vias" in budget:
            _count(budget["max_added_vias"], "max_added_vias")

    pairs = limits.get("differential_pairs", [])
    require(isinstance(pairs, list), "Expected a differential_pairs list")
    used = set()
    for pair in pairs:
        require(isinstance(pair, dict) and pair.keys() == _PAIR,
                "Expected differential pair nets, width_mm, gap_mm, max_skew_mm and max_via_delta")
        names = pair["nets"]
        require(isinstance(names, list) and len(names) == 2 and all(map(_name, names))
                and names[0] != names[1] and used.isdisjoint(names),
                "Expected two distinct exact nets, each in only one differential pair")
        used.update(names)
        _distance(pair["width_mm"], "width_mm", positive=True)
        _distance(pair["gap_mm"], "gap_mm", positive=True)
        _distance(pair["max_skew_mm"], "max_skew_mm")
        _count(pair["max_via_delta"], "max_via_delta")


def measure(board):
    """Measure all tracks, including arcs, with the validator's per-item nm rounding."""
    totals = defaultdict(lambda: dict(length_nm=0, tracks=0, vias=0))
    for item in board.GetTracks():
        row = totals[item.GetNetname()]
        if item.GetClass() == "PCB_VIA":
            row["vias"] += 1
        else:
            row["tracks"] += 1
            row["length_nm"] += round(item.GetLength())
    return dict(totals)


def _balances(limits, baseline, current):
    for name, budget in limits.get("per_net", {}).items():
        old, new = baseline.get(name, {}), current.get(name, {})
        for key, cap in budget.items():
            metric = "length_nm" if key == "max_added_length_mm" else "vias"
            growth = new.get(metric, 0) - old.get(metric, 0)
            balance = (_nm(cap) if metric == "length_nm" else cap) - max(0, growth)
            yield name, key, balance


def remaining_per_net(limits, baseline, current):
    """Return fresh branch budgets from original limits and two measure() snapshots."""
    check_settings(limits)
    remaining = {}
    for name, key, balance in _balances(limits, baseline, current):
        require(balance >= 0, f"Exceeded cumulative {key} for {name}")
        remaining.setdefault(name, {})[key] = balance / _NM if key == "max_added_length_mm" else balance
    return remaining


def _line(item):
    return LineString([tuple(item.GetStart()), tuple(item.GetEnd())])


def _matching_span(item, mate, pitch):
    """Return the mate's projected interval in dot-product units, or None.

    Compare centerline separation to nearest nm with integer cross products.
    Endpoints may be reversed and either side may be split into many tracks.
    """
    x, y = item.GetStart()
    u, v = item.GetEnd()
    dx, dy = u - x, v - y
    a, b = mate.GetStart()
    c, d = mate.GetEnd()
    if dx * (d - b) != dy * (c - a):
        return None
    squared = dx * dx + dy * dy
    cross = dx * (b - y) - dy * (a - x)
    if not (2 * pitch - 1)**2 * squared <= 4 * cross**2 < (2 * pitch + 1)**2 * squared:
        return None
    start = (a - x) * dx + (b - y) * dy
    end = (c - x) * dx + (d - y) * dy
    return max(0, min(start, end)), min(squared, max(start, end))


def _uncoupled(item, mates, pitch):
    """Length outside the union of parallel matching spans on the same layer."""
    spans = []
    for mate in mates:
        span = _matching_span(item, mate, pitch)
        if span and span[1] > span[0]:
            spans.append(span)
    covered = last = 0
    for start, end in sorted(spans):
        covered += max(0, end - max(last, start))
        last = max(last, end)
    x, y = item.GetStart()
    u, v = item.GetEnd()
    squared = (u - x)**2 + (v - y)**2
    if not squared:
        raise ValueError("Degenerate differential pair segment")
    # Round (squared - covered) / sqrt(squared) once to the nearest nm.
    return (math.isqrt(4 * (squared - covered)**2 // squared) + 1) // 2


def _pair_report(pair, totals, routes):
    names = pair["nets"]
    a, b = [totals.get(name, {}) for name in names]
    skew = abs(a.get("length_nm", 0) - b.get("length_nm", 0))
    delta = abs(a.get("vias", 0) - b.get("vias", 0))
    width, gap = _nm(pair["width_mm"]), _nm(pair["gap_mm"])
    problems = []
    result = dict(nets=names, skew_nm=skew, skew_mm=skew / _NM, via_delta=delta,
                  width_nm=width, gap_nm=gap, min_gap_nm=None, violations=problems)
    if skew > _nm(pair["max_skew_mm"]):
        problems.append("Excess length skew")
    if delta > pair["max_via_delta"]:
        problems.append("Excess via count delta")
    supported = True
    for name in names:
        tracks = routes[name]
        if not tracks:
            problems.append(f"Missing routed tracks for {name}")
            supported = False
        if any(t.GetClass() != "PCB_TRACK" for t in tracks):
            problems.append(f"Cannot verify curved pair gap for {name}")
            supported = False
        if any(t.GetWidth() != width for t in tracks):
            problems.append(f"Wrong differential width for {name}")
            supported = False
    if not supported:
        return result

    layers = defaultdict(list)
    for name in names:
        for item in routes[name]:
            layers[name, item.GetLayer()].append(item)
    trees = {key: STRtree([_line(item) for item in items]) for key, items in layers.items()}
    # Enforce the requested edge gap along both routes. A length difference can
    # leave that much unpaired tail, but cannot excuse both sides diverging.
    unpaired = {}
    minimum = None
    for name, other in (names, names[::-1]):
        unpaired[name] = 0
        for item in routes[name]:
            key = other, item.GetLayer()
            if key not in trees:
                unpaired[name] += round(item.GetLength())
                continue
            line, tree = _line(item), trees[key]
            close = tree.query(line, predicate="dwithin", distance=width + gap + 1)
            mates = (layers[key][i] for i in close)
            unpaired[name] += _uncoupled(item, mates, width + gap)
            if name == names[0]:
                distance = round(line.distance(tree.geometries[tree.nearest(line)])) - width
                minimum = distance if minimum is None else min(minimum, distance)
    result.update(min_gap_nm=minimum, uncoupled_nm=unpaired)
    if minimum is None or minimum < gap or sum(unpaired.values()) > skew:
        problems.append("Differential gap or same-layer coupling mismatch")
    return result


def _pairs(board, limits, totals, affected=None):
    pairs = [p for p in limits.get("differential_pairs", [])
             if affected is None or affected.intersection(p["nets"])]
    names = {name for pair in pairs for name in pair["nets"]}
    if not names:
        return []
    routes = defaultdict(list)
    for item in board.GetTracks():
        if item.GetNetname() in names and item.GetClass() != "PCB_VIA":
            routes[item.GetNetname()].append(item)
    return [_pair_report(pair, totals, routes) for pair in pairs]


def violations(board, limits, affected, baseline, current):
    """Check actual saved growth and all pair rules on affected nets."""
    check_settings(limits)
    if not limits.get("per_net") and not limits.get("differential_pairs"):
        return []
    reasons = []
    for name, key, balance in _balances(limits, baseline, current):
        if balance < 0:
            budget = "length" if key == "max_added_length_mm" else "via"
            reasons.append(f"Exceeded per-net {budget} budget for {name}")
    for pair in _pairs(board, limits, current, affected):
        for issue in pair["violations"]:
            reasons.append(f"Differential pair {' / '.join(pair['nets'])}: {issue}")
    return reasons


def _return_paths(board, selected):
    """Screen stored fill under complete centerlines, without refilling the user's board.

    A continuous adjacent fill is only a potential reference. Its suitability and
    the return path through layer transitions require engineering review.
    """
    from geometry import BoardGeometry

    geometry = BoardGeometry(board)
    layers = geometry.layers
    adjacent = {layer: layers[max(0, i - 1):i] + layers[i + 1:i + 2]
                for i, layer in enumerate(layers)}
    planes = defaultdict(list)
    nets = {z.GetNetname() for z in board.Zones() if not z.GetIsRuleArea() and z.GetNetname()}
    for layer in layers:
        for net in sorted(nets):
            for polygon in geometry.planes(net, layer):
                planes[layer].append((net, polygon))
    warnings = defaultdict(int)
    references = {}
    for item in board.GetTracks():
        net = item.GetNetname()
        if net not in selected:
            continue
        if item.GetClass() == "PCB_VIA":
            warnings[net, None, "Review reference continuity and stitching at layer transitions"] += 1
            continue
        layer = item.GetLayer()
        if item.GetClass() != "PCB_TRACK":
            warnings[net, layer, "Curved trace return path not verified"] += 1
            continue
        line = _line(item)
        available = {(ref, other) for ref in adjacent.get(layer, []) for other, fill in planes[ref]
                     if other != net and fill.covers(line)}
        if not available:
            warnings[net, layer, "No continuous adjacent stored zone fill under trace"] += 1
            continue
        # A trace split at a reference boundary may have complete coverage on
        # every individual segment but no common reference at the joint.
        for endpoint in (item.GetStart(), item.GetEnd()):
            key = net, layer, tuple(endpoint)
            references[key] = references.get(key, available) & available
    for (net, layer, _), common in references.items():
        if not common:
            warnings[net, layer, "Adjacent reference changes at trace joint"] += 1
    return [dict(net=net, layer=layer, count=warnings[net, layer, reason], reason=reason)
            for net, layer, reason in sorted(warnings, key=lambda row: (row[0], row[1] or 0, row[2]))]


def analyze(board, limits):
    """Return JSON-ready copper totals, pair conformance and advisory return paths."""
    check_settings(limits)
    totals = measure(board)
    known = {str(name) for name in board.GetNetsByName().keys()} - {""}
    selected = set(limits.get("nets", known)) | set(limits.get("per_net", {}))
    selected.update(limits.get("reroute_nets", []))
    pairs = _pairs(board, limits, totals)
    for pair in pairs:
        selected.update(pair["nets"])
    per_net = {}
    for name in sorted(selected):
        row = totals.get(name, dict(length_nm=0, tracks=0, vias=0))
        per_net[name] = dict(row, length_mm=row["length_nm"] / _NM,
                             limits=limits.get("per_net", {}).get(name, {}))
    return dict(per_net=per_net, differential_pairs=pairs, unknown_nets=sorted(selected - known),
                return_path_warnings=_return_paths(board, selected),
                return_path_method="Adjacent stored zone fill under straight track centerlines. "
                                   "Verify reference net, plane connections and stitching manually.")
