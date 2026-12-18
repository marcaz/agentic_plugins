"""Offline, deterministic schematic geometry and exact pin-intent checks."""
from collections import Counter, defaultdict
from copy import deepcopy
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from heapq import heappop, heappush
from html import escape
import json
import re


def _json(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _require(test, why):
    if not test:
        raise ValueError(why)


def _text(value):
    _require(isinstance(value, str) and value.strip(), "missing or blank identifier")
    return value


def _array(value):
    _require(isinstance(value, list), "missing or malformed collection")
    return value


def _number(value):
    _require(type(value) in (int, float) and abs(value) <= 2**53-1, "invalid coordinate")
    return value


def _add(a, b):
    # Native coordinates may be fractional. Avoid drifting off pins during translation.
    if type(a) is int and type(b) is int:
        return _number(a+b)
    total = Decimal(str(a)) + Decimal(str(b))
    result = _number(float(total))
    _require(Decimal(str(result)) == total, "coordinate precision loss")
    return result


def _xy(obj):
    return _number(obj.get("x")), _number(obj.get("y"))


def _bounds(value):
    _require(len(_array(value)) == 4, "expected rectangular bounds")
    x, y, u, v = map(_number, value)
    _require(x <= u and y <= v, "reversed bounds")
    return x, y, u, v


def _box(a, b):
    return min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])


def _segments(wire):
    line = _array(wire.get("line"))
    _require(line, "empty wire")
    for path in (line if isinstance(line[0], list) else [line]):
        _require(len(_array(path)) >= 4 and len(path) % 2 == 0, "malformed wire")
        values = list(map(_number, path))
        points = list(zip(values[::2], values[1::2]))
        # EasyEDA packs flat readbacks as independent endpoint pairs. Generated
        # routes have no primitive ID and always use a strict continuous path.
        observed = "id" in wire
        packed = (observed and path is line and len(points) % 2 == 0
                  and all(a != b for a, b in zip(points[::2], points[1::2])))
        if observed and len(set(points)) == 1:
            yield _box(points[0], points[0])
        for a, b in zip(points[::2] if packed else points, points[1::2] if packed else points[1:]):
            if observed and a == b:
                continue
            _require((a[0] == b[0]) != (a[1] == b[1]), "expected nonzero orthogonal segment")
            yield _box(a, b)


def _index(rows, field):
    result = {}
    for row in _array(rows):
        _require(isinstance(row, dict), "expected an object")
        key = _text(row.get(field))
        _require(key not in result, f"duplicate {field} {key}")
        result[key] = row
    return result


def _component(c, local=False):
    _text(c.get("ref"))
    _bounds(c.get("bounds"))
    if not local:
        _xy(c)
    pins = _index(c.get("pins"), "number")
    _require(pins, "device has no pin geometry")
    for pin in pins.values():
        _xy(pin)
        _require(isinstance(pin.get("name"), str) and type(pin.get("nc", False if local else None)) is bool,
                 "missing pin name or NC information")
        if local:
            _require(pin.get("net", "") == "", "specify nets via connections")
        else:
            _require(isinstance(pin.get("net"), str), "missing pin membership")
    return pins


def validate(snapshot):
    """Check normalized geometry and return the input pages keyed by stable ID."""
    _require(isinstance(snapshot, dict), "missing snapshot")
    _json(snapshot)
    _text(snapshot.get("project"))
    pages = _index(snapshot.get("pages"), "id")
    _require(pages, "no pages")
    for item in [snapshot, *pages.values()]:
        _require(item.get("complete", True) is True and item.get("outcome") != "incomplete"
                 and item.get("coverage", "complete") == "complete",
                 "incomplete snapshot")
    for page in pages.values():
        _text(page.get("schematic"))
        _text(page.get("name"))
        if "bounds" in page:
            _bounds(page["bounds"])
        for bounds in _array(page.get("obstacles")):
            _bounds(bounds)
        for kind in ("ports", "flags"):
            for marker in _array(page.get(kind, [])):
                _require(isinstance(marker, dict), "malformed marker")
                _text(marker.get("net"))
                _xy(marker)
        components = _index(page.get("components"), "id")
        _index(page["components"], "ref")
        for c in components.values():
            _component(c)
        wires = _index(page.get("wires"), "id")
        _require(components.keys().isdisjoint(wires), "duplicate primitive ID")
        for wire in wires.values():
            _require(isinstance(wire.get("net"), str), "missing wire net")
            list(_segments(wire))
    return pages


def _inside(box, limit):
    return not limit or (limit[0] <= box[0] and limit[1] <= box[1]
                         and limit[2] >= box[2] and limit[3] >= box[3])


def _intersection(a, b):
    x, y = max(a[0], b[0]), max(a[1], b[1])
    u, v = min(a[2], b[2]), min(a[3], b[3])
    if x <= u and y <= v:
        return x, y, u, v


def _scene(page):
    # A contact is legal only at a requested pin or an explicit same-net vertex.
    for rect in page["obstacles"]:
        yield tuple(rect), None
    for kind in ("ports", "flags"):
        for marker in _array(page.get(kind, [])):
            yield _xy(marker)*2, None
    for component in page["components"]:
        yield tuple(component["bounds"]), component
        for pin in component["pins"]:
            yield _xy(pin)*2, pin
    for wire in page["wires"]:
        for segment in _segments(wire):
            yield segment, wire


def _sites(part, page, grid):
    if "x" in part or "y" in part:
        yield _xy(part)
        return
    limit = page.get("bounds")
    if limit:
        x, y = (limit[0]+limit[2])//2, (limit[1]+limit[3])//2
    else:
        x, y = _xy(page["components"][0]) if page["components"] else (0, 0)
    x, y = x//grid*grid, y//grid*grid
    yield x, y
    for r in range(1, 101):
        for i in range(-r+1, r+1):
            for dx, dy in ((r, i), (-i, r), (-r, -i), (i, -r)):
                yield x + grid*dx, y + grid*dy


def _place(part, page, grid):
    pins = _component(part, local=True)
    angle, mirror = part.get("rotation", 0), part.get("mirror", False)
    _require(type(angle) is int and angle in (0, 90, 180, 270) and type(mirror) is bool,
             "invalid orientation")
    step = dict(page=page["id"], action="place", designator=part["ref"],
                libraryUuid=_text(part.get("libraryUuid")), uuid=_text(part.get("uuid")),
                rotation=angle, mirror=mirror)
    for field in ("subPart", "symbol", "footprint"):
        if part.get(field) is not None:
            step[field] = _text(part[field])
    if "device" in part:
        device = part["device"]
        _require(isinstance(device, dict) and isinstance(device.get("footprint"), dict),
                 "missing device associations")
        symbols = [s for s in _array(device.get("symbols"))
                   if isinstance(s, dict) and s.get("subPartName", "") == part.get("subPart", "")]
        _require(len(symbols) == 1, "ambiguous symbol association")
        for field, item in (("symbol", symbols[0]), ("footprint", device["footprint"])):
            uuid = _text(item.get("uuid"))
            _require(step.setdefault(field, uuid) == uuid, f"conflicting {field} association")

    def transform(x, y):
        if mirror:
            x = -x
        for _ in range(angle//90):
            x, y = -y, x
        return x, y

    a, b, u, v = _bounds(part["bounds"])
    body = _box(transform(a, b), transform(u, v))
    coords = [transform(*_xy(pin)) for pin in pins.values()]
    left, top = map(min, zip(body[:2], *coords))
    right, bottom = map(max, zip(body[2:], *coords))
    occupied = [rect for rect, _ in _scene(page)]
    for x, y in _sites(part, page, grid):
        extent = _add(left, x), _add(top, y), _add(right, x), _add(bottom, y)
        gap = 0 if "x" in part else grid
        clearance = extent[0]-gap, extent[1]-gap, extent[2]+gap, extent[3]+gap
        if _inside(extent, page.get("bounds")) and not any(_intersection(clearance, r) for r in occupied):
            step.update(x=x, y=y, bounds=[_add(t, d) for t, d in zip(body, (x, y, x, y))],
                        pins=[dict(number=p["number"], name=p["name"], nc=p.get("nc", False),
                                   x=_add(x, dx), y=_add(y, dy), net="")
                              for p, (dx, dy) in zip(pins.values(), coords)])
            return step
    raise ValueError(f"no clear placement for {part['ref']} within search area")


def _resolve(page, endpoint):
    matches = []
    for c in page["components"]:
        for p in c["pins"]:
            if endpoint in (c["ref"]+"."+p["number"], c["ref"]+"."+p["name"]) and not endpoint.endswith("."):
                matches.append((c, p))
    _require(len(matches) == 1, f"missing or ambiguous pin {endpoint} on {page['id']}")
    return matches[0]


def _route(page, ends, net, grid):
    start, goal = [_xy(pin) for _, pin in ends]
    _require(start != goal, "coincident endpoints")
    limit = page.get("bounds")
    _require(_inside(_box(start, goal), limit), "endpoints outside sheet")
    allowed = {pt: (id(c), id(p)) for pt, (c, p) in zip((start, goal), ends)}
    scene = list(_scene(page))
    xs, ys = {start[0], goal[0]}, {start[1], goal[1]}
    connected = defaultdict(set)
    for (x, y, u, v), obj in scene:
        if obj and "line" in obj and obj.get("net") == net:
            connected[x, y].add((u, v))
            connected[u, v].add((x, y))
        xs.update((x-grid, u+grid))
        ys.update((y-grid, v+grid))
    pending = {start}
    while pending:
        point = pending.pop()
        _require(point != goal, "pins already wired")
        pending.update(connected.pop(point, ()))
    xs, ys = sorted(xs), sorted(ys)
    xi, yi = {x:i for i, x in enumerate(xs)}, {y:i for i, y in enumerate(ys)}

    @lru_cache(maxsize=512)
    def intersecting(axis, value):
        return [(rect, obj) for rect, obj in scene if rect[axis] <= value <= rect[axis+2]]

    def clear(a, b):
        segment = _box(a, b)
        if not _inside(segment, limit):
            return False
        axis = 0 if a[0] == b[0] else 1
        for rect, obj in intersecting(axis, a[axis]):
            hit = _intersection(rect, segment)
            if hit is None:
                continue
            pt = hit[:2]
            if pt != hit[2:] or pt not in allowed:
                return False
            if id(obj) in allowed[pt]:
                continue
            if (obj and "line" in obj and obj.get("net") == net and pt in (rect[:2], rect[2:])
                    and not obj.get("locked") and not obj.get("group")):
                continue
            return False
        return True

    # A* on obstacle offsets. Direction is part of the state because turns cost extra.
    queue = [(0, 0, start, 0)]
    previous, costs = {(start, 0): None}, {(start, 0): 0}
    while queue and len(costs) <= 30000:
        _, cost, pt, direction = heappop(queue)
        if cost != costs[pt, direction]:
            continue
        if pt == goal:
            # A change in incoming direction belongs to the preceding vertex.
            path = []
            node = pt, direction
            while node:
                if not path or node[1] != direction:
                    path.append(node[0])
                direction = node[1]
                node = previous[node]
            return [value for point in reversed(path) for value in point]
        x, y = pt
        for i, j, axis in ((xi[x]+1, yi[y], 1), (xi[x]-1, yi[y], 1),
                           (xi[x], yi[y]+1, 2), (xi[x], yi[y]-1, 2)):
            if not (0 <= i < len(xs) and 0 <= j < len(ys)):
                continue
            q = xs[i], ys[j]
            score = cost + abs(q[0]-x) + abs(q[1]-y)
            if direction and direction != axis:
                score += 3*grid
            if score >= costs.get((q, axis), float("inf")) or not clear(pt, q):
                continue
            costs[q, axis], previous[q, axis] = score, (pt, direction)
            estimate = abs(q[0]-goal[0]) + abs(q[1]-goal[1])
            heappush(queue, (score+estimate, score, q, axis))
    raise ValueError(f"no clear orthogonal route for {net} on {page['id']} within search budget")


def _build(snapshot, spec):
    pages = validate(deepcopy(snapshot))
    _require(isinstance(spec, dict), "missing spec")
    _json(spec)
    _require(not any(spec.get(k) for k in ("moves", "reroutes", "ports", "flags", "newPages", "labels")),
             "unsupported action in circuit plan")
    grid = spec.get("grid", 10)
    _require(type(grid) is int and 0 < grid <= 10**9, "positive integer grid required")
    parts = _array(spec.get("parts", []))
    connections = _array(spec.get("connections", []))
    _require(parts or connections, "empty circuit")
    for item in parts + connections:
        _require(isinstance(item, dict) and _text(item.get("page")) in pages, "unknown page")
    used = {c["ref"] for page in pages.values() for c in page["components"]}
    steps, changes = [], []
    # Fixed locations have priority over automatic sites.
    for part in sorted(parts, key=lambda p: "x" not in p):
        page, ref = pages[part["page"]], _text(part.get("ref"))
        _require(ref not in used, f"occupied designator {ref}")
        used.add(ref)
        step = _place(part, page, grid)
        steps.append(step)
        c = {k:deepcopy(v) for k, v in step.items() if k not in ("action", "page", "designator")}
        page["components"].append(dict(c, ref=ref))

    seen = set()
    for conn in connections:
        _require(set(conn) == {"page", "net", "from", "to"}, "unexpected connection fields")
        page, net = pages[conn["page"]], _text(conn.get("net"))
        ends = [_resolve(page, _text(conn.get(k))) for k in ("from", "to")]
        keys = [c["ref"]+"."+p["number"] for c, p in ends]
        pair = page["id"], tuple(sorted(keys))
        _require(pair not in seen, "duplicate connection")
        seen.add(pair)
        for key, (c, p) in zip(keys, ends):
            _require(not p["nc"], f"intentionally disconnected pin {key}")
            _require(p["net"] in ("", net), f"conflicting net on {key}")
            if not p["net"]:
                changes.append(dict(page=page["id"], ref=c["ref"], number=p["number"],
                                    before="", after=net))
                p["net"] = net
        line = _route(page, ends, net, grid)
        step = {"page": page["id"], "action": "wire", "net": net,
                "line": line, "from": keys[0], "to": keys[1]}
        steps.append(step)
        page["wires"].append(dict(net=net, line=line))
    baseline = sha256(_json(snapshot).encode()).hexdigest()
    result = dict(kind="circuit", project=snapshot["project"], request=deepcopy(spec),
                  steps=steps, baseline=baseline, pinChanges=changes)
    return result, pages


def plan(snapshot, spec):
    """Produce a reviewable geometry plan. No editor calls, writes or partial plans."""
    return _build(snapshot, spec)[0]


def _review(snapshot, candidate):
    _require(isinstance(candidate, dict), "missing circuit plan")
    expected, pages = _build(snapshot, candidate.get("request"))
    _require(_json(candidate) == _json(expected), "stale or modified circuit plan")
    return pages


def _without(row, *fields):
    return {k:v for k, v in row.items() if k not in fields}


def _wire_delta(page, actual):
    """Wire groups may merge. Keep exact segments and protect unrelated records."""
    fixed = {w["id"]:w for w in page["wires"] if "id" in w}
    observed = _index(actual["wires"], "id")
    proposed = [w for w in page["wires"] if "id" not in w]
    contacts = {(w["net"], tuple(w["line"][i:i+2])) for w in proposed
                for i in (0, len(w["line"])-2)}

    def mutable(w):
        return (not _without(w, "id", "line", "net", "locked", "group") and
                not w.get("locked") and not w.get("group") and
                any((w["net"], pt) in contacts for seg in _segments(w) for pt in (seg[:2], seg[2:])))

    for key, wire in fixed.items():
        other = observed.get(key)
        if other != wire and (not mutable(wire) or (other and (
                other["net"] != wire["net"] or not mutable(other)))):
            return f"unreviewed wire change {key}"
    for key, wire in observed.items():
        if key not in fixed and (wire.get("locked") or wire.get("group")):
            return f"unexpected lock or group on wire {key}"

    def geometry(wires):
        return Counter((w["net"], seg) for w in wires for seg in _segments(w))

    if geometry(page["wires"]) != geometry(actual["wires"]):
        return "wire path, vertex or net mismatch"


def _without_generated_labels(page, actual):
    """Only new, editor-owned annotations of reviewed objects may be added."""
    old = {g["id"] for g in page.get("graphics", [])}
    new_refs = {c["ref"] for c in page["components"] if "id" not in c}
    added = {c["id"]: c for c in actual["components"] if c["ref"] in new_refs}
    nets = {w["net"] for w in page["wires"] if "id" not in w}
    owners = {w["id"]: w["net"] for w in actual["wires"] if w["net"] in nets}
    if not added and not owners:
        return actual
    result = deepcopy(actual)
    for g in actual.get("graphics", []):
        owner = g.get("owner")
        if g["id"] in old or g.get("type") != "Attribute" or not owner:
            continue
        if ((owner in owners and g.get("text") == owners[owner]) or
                (owner in added and g.get("key") in ("Designator", "Name", "Value") and
                 g.get("text") in (added[owner]["ref"], added[owner].get("name"), "={Value}"))):
            result["graphics"].remove(g)
            result["obstacles"].remove(g["bounds"])
    return result


def verify(before, after, plan):
    """Verify geometry and pin intent, independently of any electrical rules check."""
    issues = []
    try:
        expected = _review(before, plan)
        observed = validate(after)
        if (before["project"] != after["project"] or before.get("session") != after.get("session")
                or expected.keys() != observed.keys()):
            return dict(outcome="failed", issues=["project, session or page set changed"])
        for page_id, page in expected.items():
            actual = observed[page_id]
            actual = _without_generated_labels(page, actual)
            if _without(page, "components", "wires") != _without(actual, "components", "wires"):
                issues.append(f"{page_id}: page metadata or obstacles changed")
            components = _index(actual["components"], "ref")
            if {c["ref"] for c in page["components"]} != components.keys():
                issues.append(f"{page_id}: unexpected component set")
            for component in page["components"]:
                ref = component["ref"]
                if ref not in components:
                    issues.append(f"{page_id}: missing {ref}")
                    continue
                other = components[ref]
                target = _without(component, "pins")
                current = _without(other, "pins")
                if "id" not in target:
                    # Only the editor knows the new primitive's identity.
                    _require(target.keys() <= current.keys(), f"missing device or transform data for {ref}")
                    current = {k: current[k] for k in target}
                    if other.get("locked") or other.get("group"):
                        issues.append(f"{page_id}: unexpected lock or group on {ref}")
                if target != current:
                    issues.append(f"{page_id}: identity, properties or geometry changed for {ref}")
                pins = _index(other["pins"], "number")
                if {p["number"] for p in component["pins"]} != pins.keys():
                    issues.append(f"{page_id}: unexpected pin set for {ref}")
                for pin in component["pins"]:
                    found = pins.get(pin["number"])
                    if found and "id" not in target:
                        found = {k:found.get(k) for k in pin}
                    if found != pin:
                        issues.append(f"{page_id}: pin geometry or membership mismatch {ref}.{pin['number']}")
            delta = _wire_delta(page, actual)
            if delta:
                issues.append(f"{page_id}: {delta}")
    except (ValueError, KeyError, TypeError) as err:
        return dict(outcome="incomplete", issues=issues+[str(err)])
    return dict(outcome="failed" if issues else "verified", issues=issues)


def _label(value):
    return escape(re.sub(r"[\x00-\x1f\ud800-\udfff\ufffe\uffff]", " ", value))


def preview(snapshot, plan):
    """Render a static comparison using a common scale for each pair of sheets."""
    return _svg(validate(snapshot), _review(snapshot, plan), plan["steps"])


def render(before, expanded, steps):
    """Draw already checked project steps, including planned sheets and markers."""
    pages = validate(before)
    proposed = validate(deepcopy(expanded))
    for step in steps:
        page = proposed[step["page"]]
        action = step["action"]
        if action == "place":
            page["components"].append(dict(step, ref=step["designator"]))
        elif action == "wire":
            page["wires"].append(step)
        elif action in ("port", "flag"):
            page.setdefault(action+"s", []).append(step)
        else:
            _require(action == "create-page", "unsupported preview action")
    return _svg(pages, proposed, steps)


def _svg(pages, proposed, steps):
    svg = []

    def label(x, y, text, size=13, fill="#22364b"):
        svg.append(f'<text x="{x}" y="{y}" font-size="{size}" fill="{fill}">{_label(text)}</text>')

    def panel(page, title, offset, top, rect):
        x, y, u, v = rect
        scale = min(540/max(u-x, 1), 295/max(v-y, 1))

        def screen(a, b):
            return round(offset+292+(a-(u+x)/2)*scale, 2), round(top+180+(b-(y+v)/2)*scale, 2)

        def box(bounds, color, fill):
            a, b = screen(*bounds[:2])
            c, d = screen(*bounds[2:])
            svg.append(f'<rect x="{a}" y="{b}" width="{c-a}" height="{d-b}" '
                       f'stroke="{color}" fill="{fill}"/>')

        svg.append(f'<rect x="{offset}" y="{top}" width="584" height="355" fill="#ffffff"/>')
        label(offset+14, top+21, title)
        for bounds in page["obstacles"]:
            box(bounds, "#c2b5ae", "#f0ece9")
        for wire in page["wires"]:
            color = "#627691" if "id" in wire else "#087f67"
            for segment in _segments(wire):
                a, b = screen(*segment[:2])
                c, d = screen(*segment[2:])
                svg.append(f'<path d="M {a} {b} L {c} {d}" stroke="{color}" stroke-width="2">'
                           f'<title>{_label(wire["net"])}</title></path>')
        for c in page["components"]:
            color = "#344f6c" if "id" in c else "#087f67"
            box(c["bounds"], color, "#e9eff7" if "id" in c else "#d7f6ec")
            a, b = screen(*c["bounds"][:2])
            label(a, b-5, c["ref"], 12, color)
            for pin in c["pins"]:
                a, b = screen(*_xy(pin))
                title = f'{c["ref"]}.{pin["number"]} {pin["name"]} {pin["net"]}'
                dot = "#a24040" if pin["nc"] else color
                svg.append(f'<circle cx="{a}" cy="{b}" r="2.7" fill="{dot}">'
                           f'<title>{_label(title)}</title></circle>')
        for marker in page.get("ports", []) + page.get("flags", []):
            a, b = screen(*_xy(marker))
            color = "#344f6c" if "id" in marker else "#087f67"
            svg.append(f'<circle cx="{a}" cy="{b}" r="5" stroke="{color}" fill="none"/>')
            label(a+7, b+5, marker["net"], 12, color)

    top = 14
    for pid, page in proposed.items():
        label(12, top+19, f'{page["name"]}  /  {pid}', 17)
        rects = [rect for rect, _ in _scene(page)]
        if page.get("bounds"):
            rects.append(page["bounds"])
        xs, ys, us, vs = zip(*(rects or [(0, 0, 1, 1)]))
        rect = min(xs), min(ys), max(us), max(vs)
        if pid in pages:
            panel(pages[pid], "Before", 10, top+32, rect)
        else:
            label(24, top+53, "Before · new sheet")
        panel(page, "Proposed · additions in green", 606, top+32, rect)
        top += 392
        for step in steps:
            if step["page"] == pid:
                if step["action"] == "wire":
                    text = f'{step["from"]} → {step["to"]}    {step["net"]}'
                elif step["action"] == "place":
                    text = f'Place {step["designator"]} at ({step["x"]}, {step["y"]})'
                elif step["action"] == "create-page":
                    text = f'Create sheet {page["name"]}'
                else:
                    text = f'{step.get("direction", step.get("flag"))} · {step["net"]} at ({step["x"]}, {step["y"]})'
                label(14, top+15, text)
                top += 19
        top += 16
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="{top}" '
            f'viewBox="0 0 1200 {top}" font-family="sans-serif">'
            f'<rect width="100%" height="100%" fill="#edf2f6"/>' + "".join(svg) + "</svg>")
