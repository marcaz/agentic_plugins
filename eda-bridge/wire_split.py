"""Guarded wire split and branch reroute (EB-010).

One grouped wire is trimmed to its retained segments (`wire.modify`) and each removed branch is redrawn as a
new wire (`wire.create`). The planner refuses any replacement endpoint or vertex on an unintended pin, junction
or wire interior, and simulates the result: endpoints join, interior crossings without a junction never join.
Raw wire writes stay blocked; the plan runs only through `apply` (sheet-edit executor, one approval).

split.json (pin labels are "<designator>.<pin number>"):
    {"wire": "<id>", "locked": false,
     "expectedSegments": [[x1, y1, x2, y2], ...], "expectedPins": ["U1.2", ...],
     "retain": [[x1, y1, x2, y2], ...], "replace": [{"line": [x1, y1, ...], "net": null}],
     "expectedGroups": [["U1.2", "C1.2"], ...]}
"""
import json
import math

import sheet_edit

SPEC_KEYS = {"wire", "locked", "expectedSegments", "expectedPins", "retain", "replace", "expectedGroups"}


# ---------------- geometry ----------------
def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _seg(a, b):
    return tuple(sorted((tuple(a), tuple(b))))


def _segment_list(value, label):
    if not isinstance(value, list) or not value:
        raise ValueError(label + " must be a non-empty list of [x1, y1, x2, y2] segments")
    out = []
    for s in value:
        if not isinstance(s, list) or len(s) != 4 or not all(map(_num, s)):
            raise ValueError(label + " must be a non-empty list of [x1, y1, x2, y2] segments")
        a, b = s[:2], s[2:]
        if (a[0] == b[0]) == (a[1] == b[1]):
            raise ValueError(label + ": use nonzero orthogonal segments")
        out.append(_seg(a, b))
    if len(set(out)) != len(out):
        raise ValueError(label + ": repeated segment")
    return out


def proposed_segments(line):
    """Segments of a proposed continuous polyline [x1, y1, x2, y2, ...] (same rule as the extension)."""
    if not isinstance(line, list) or len(line) < 4 or len(line) % 2 or not all(map(_num, line)):
        raise ValueError("invalid wire path")
    out = []
    for i in range(2, len(line), 2):
        a, b = line[i - 2:i], line[i:i + 2]
        if (a[0] == b[0]) == (a[1] == b[1]):
            raise ValueError("use nonzero orthogonal segments")
        out.append(_seg(a, b))
    if len(set(out)) != len(out):
        raise ValueError("repeated wire segment")
    return out


def observed_segments(line):
    """Segments of a native wire Line, mirroring the extension's segments(line, observed=true).

    A flat native line lists consecutive endpoint pairs; nested lines are polylines. A point-only group
    still occupies a junction and is returned as a zero-length segment."""
    if not isinstance(line, list) or not line:
        raise ValueError("invalid wire path")
    paths = line if isinstance(line[0], list) else [line]
    out = []
    for path in paths:
        if not isinstance(path, list) or len(path) < 4 or len(path) % 2 or not all(map(_num, path)):
            raise ValueError("invalid wire path")
        start = len(out)
        packed = (path is line and len(path) % 4 == 0
                  and not any(path[i] == path[i + 2] and path[i + 1] == path[i + 3] for i in range(0, len(path), 4)))
        for i in range(2, len(path), 4 if packed else 2):
            a, b = tuple(path[i - 2:i]), tuple(path[i:i + 2])
            if a == b:
                continue
            if (a[0] == b[0]) == (a[1] == b[1]):
                raise ValueError("use nonzero orthogonal segments")
            out.append(_seg(a, b))
        if len(out) == start:
            p = tuple(path[:2])
            out.append((p, p))
    return out


def _on(p, seg):
    (a, b), (c, d) = seg
    return min(a, c) <= p[0] <= max(a, c) and min(b, d) <= p[1] <= max(b, d)


def _vertices(line):
    return [(line[i], line[i + 1]) for i in range(0, len(line), 2)]


def _crossing(s, t):
    """Interior crossing point of two perpendicular segments that is an endpoint of neither, else None."""
    h, v = (s, t) if s[0][1] == s[1][1] else (t, s)
    if h[0][1] != h[1][1] or v[0][0] != v[1][0] or h[0] == h[1] or v[0] == v[1]:
        return None
    p = (v[0][0], h[0][1])
    if _on(p, h) and _on(p, v) and p not in h and p not in v:
        return p
    return None


def _flat(seg):
    return [seg[0][0], seg[0][1], seg[1][0], seg[1][1]]


# ---------------- pins and connectivity ----------------
def pin_key(ref, number):
    """Pin key exactly as the extension writes it: JSON.stringify([ref, number])."""
    return json.dumps([ref, number], ensure_ascii=False, separators=(",", ":"))


def pin_table(state):
    """[(label, key, (x, y))] for every part pin on the page. Refuses unreadable pin positions."""
    incomplete = ValueError("pin positions incomplete on this page; refusing to plan a wire split")
    if (state.get("coverage") or {}).get("pinRows") != "complete":
        raise incomplete
    rows = []
    for cid, comp in sorted(state["components"].items()):
        if not isinstance(comp, dict) or comp.get("ComponentType") != "part":
            continue
        ref, pins = comp.get("Designator"), state["pinRows"].get(cid)
        if not isinstance(ref, str) or not ref or not isinstance(pins, list):
            raise incomplete
        for p in pins:
            number = p.get("PinNumber") if isinstance(p, dict) else None
            if not isinstance(number, str) or not number or not (_num(p.get("X")) and _num(p.get("Y"))):
                raise incomplete
            rows.append((f"{ref}.{number}", pin_key(ref, number), (p["X"], p["Y"])))
    return rows


def connectivity(state, wires, detail=False):
    """Union-find over part pins, wires and net flags/ports. wires = {id: {"segments": [...], "net": str}}.

    An endpoint touching another segment joins; an interior crossing never joins; wires sharing a non-empty
    net name join; a pin joins a wire only at a segment endpoint. Returns {pinKey: group id}; with detail,
    also {group id: lowest net name} and the set of group ids that contain a wire."""
    parent = {}

    def find(k):
        parent.setdefault(k, k)
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    def union(a, b):
        a, b = find(a), find(b)
        if a != b:
            parent[a] = b

    segs, horizontal, vertical, ends = [], {}, {}, {}
    for wid, wire in wires.items():
        for i, s in enumerate(wire["segments"]):
            node = ("s", wid, i)
            find(node)
            segs.append((node, s))
            if wire.get("net"):
                union(node, ("n", wire["net"]))
            if s[0][1] == s[1][1]:
                horizontal.setdefault(s[0][1], []).append((node, s))
            if s[0][0] == s[1][0]:
                vertical.setdefault(s[0][0], []).append((node, s))
            for p in s:
                ends.setdefault(p, []).append(node)
    for node, s in segs:
        for p in s:
            for other, t in horizontal.get(p[1], []) + vertical.get(p[0], []):
                if other != node and _on(p, t):
                    union(node, other)
    terminals = []
    for cid, comp in state["components"].items():
        if not isinstance(comp, dict):
            continue
        if comp.get("ComponentType") == "part":
            for p in state["pinRows"].get(cid) or []:
                node = ("p", cid, p.get("PinNumber"))
                find(node)
                terminals.append((node, (p.get("X"), p.get("Y")), pin_key(comp.get("Designator"), p.get("PinNumber"))))
        elif isinstance(comp.get("Net"), str) and comp["Net"]:
            node = ("m", cid)
            union(node, ("n", comp["Net"]))
            terminals.append((node, (comp.get("X"), comp.get("Y")), None))
    at = {}
    for node, pt, _ in terminals:
        for seg_node in ends.get(pt, []):
            union(node, seg_node)
        at.setdefault(pt, []).append(node)
    for nodes in at.values():
        for other in nodes[1:]:
            union(nodes[0], other)
    pins = {key: find(node) for node, _, key in terminals if key}
    if not detail:
        return pins
    names = {}
    for k in parent:
        if k[0] == "n":
            root = find(k)
            names[root] = min(names.get(root, k[1]), k[1])
    return pins, names, {find(node) for node, _ in segs}


def _groups(assign, keys):
    by = {}
    for k in keys:
        by.setdefault(assign.get(k), set()).add(k)
    return {frozenset(g) for g in by.values()}


# ---------------- request ----------------
def _labels(value, what):
    if not isinstance(value, list) or not value:
        raise ValueError(what + " must be a non-empty list of pin labels")
    out = []
    for v in value:
        if isinstance(v, list) and len(v) == 2 and all(isinstance(x, str) and x for x in v):
            v = f"{v[0]}.{v[1]}"
        if not isinstance(v, str) or not v.strip():
            raise ValueError(what + " must be a non-empty list of pin labels")
        out.append(v)
    if len(set(out)) != len(out):
        raise ValueError(what + ": repeated pin")
    return out


def _request(spec):
    if not isinstance(spec, dict) or set(spec) != SPEC_KEYS:
        raise ValueError("split spec needs exactly: " + ", ".join(sorted(SPEC_KEYS)))
    if not isinstance(spec["wire"], str) or not spec["wire"].strip():
        raise ValueError("split spec needs a wire ID")
    if not isinstance(spec["locked"], bool):
        raise ValueError("split spec locked must be true or false")
    _segment_list(spec["expectedSegments"], "expectedSegments")
    _segment_list(spec["retain"], "retain")
    pins = _labels(spec["expectedPins"], "expectedPins")
    groups = spec["expectedGroups"]
    if not isinstance(groups, list) or not groups:
        raise ValueError("expectedGroups must be a non-empty list of pin groups")
    groups = [_labels(g, "expectedGroups") for g in groups]
    if sorted(p for g in groups for p in g) != sorted(pins):
        raise ValueError("expectedGroups must partition expectedPins exactly")
    replace = spec["replace"]
    if not isinstance(replace, list) or not replace:
        raise ValueError("split spec needs at least one replacement branch")
    branches = []
    for r in replace:
        if not isinstance(r, dict) or set(r) != {"line", "net"}:
            raise ValueError("each replacement needs exactly line and net")
        if not (r["net"] is None or (isinstance(r["net"], str) and r["net"])):
            raise ValueError("replacement net must be null or a non-empty name")
        proposed_segments(r["line"])
        branches.append({"line": list(r["line"]), "net": r["net"]})
    return {"wire": spec["wire"], "locked": spec["locked"],
            "expectedSegments": [list(s) for s in spec["expectedSegments"]], "expectedPins": pins,
            "retain": [list(s) for s in spec["retain"]], "replace": branches, "expectedGroups": groups}


def request_from_wire_split(args) -> dict:
    spec = json.loads(sheet_edit.read_text(args.spec))
    if not isinstance(spec, dict):
        raise ValueError("split spec must be a JSON object")
    if spec.get("wire", args.wire_id) != args.wire_id:
        raise ValueError("split spec wire differs from the wire_id argument")
    return _request(dict(spec, wire=args.wire_id))


def prepare_wire_split(rpc, request: dict) -> dict:
    """No library evidence is needed: normalise only (idempotent, so plan regeneration compares equal)."""
    return _request(request)


# ---------------- planner ----------------
def build_wire_split(state: dict, request: dict) -> dict:
    r = _request(request)
    wire = state["wires"].get(r["wire"])
    if not isinstance(wire, dict):
        raise ValueError("wire not found on the active schematic page")
    live = observed_segments(wire.get("Line"))
    if len(set(live)) != len(live) or set(live) != set(_segment_list(r["expectedSegments"], "expectedSegments")):
        raise ValueError("stale wire segments: the live wire differs from expectedSegments")
    lock = wire.get("PrimitiveLock")
    if not isinstance(lock, bool):
        raise ValueError("wire lock state unknown")
    if lock != r["locked"]:
        raise ValueError("stale lock state: the live wire lock differs from the split spec")
    if lock:
        raise ValueError("wire is locked; locked wires are never modified")

    by_label = {}
    for label, key, pt in pin_table(state):
        by_label.setdefault(label, []).append((key, pt))
    ambiguous = sorted(k for k, v in by_label.items() if len(v) > 1)
    if ambiguous:
        raise ValueError("ambiguous pin labels on this page: " + ", ".join(ambiguous))
    point = {label: v[0][1] for label, v in by_label.items()}
    key_of = {label: v[0][0] for label, v in by_label.items()}

    live_ends = {p for s in live for p in s}
    on_wire = sorted(label for label, pt in point.items() if pt in live_ends)
    if on_wire != sorted(r["expectedPins"]):
        raise ValueError("stale pin membership: pins on the wire are " + (", ".join(on_wire) or "none"))
    interior = sorted(label for label, pt in point.items() if pt not in live_ends and any(_on(pt, s) for s in live))
    if interior:
        raise ValueError("ambiguous pin on the wire interior: " + ", ".join(interior))

    retain = _segment_list(r["retain"], "retain")
    if not set(retain) <= set(live):
        raise ValueError("retain is not a subset of the live wire segments")
    removed = [s for s in live if s not in set(retain)]
    if not removed:
        raise ValueError("nothing to split: every live segment is retained")
    group_of = {label: i for i, g in enumerate(r["expectedGroups"]) for label in g}

    # Wires present while each replacement is drawn: other wires, the trimmed wire, earlier replacements.
    others = [(wid, s) for wid, w in sorted(state["wires"].items()) if wid != r["wire"]
              for s in observed_segments(w.get("Line"))]
    others += [(r["wire"], s) for s in retain]
    pin_points = {}
    for label, pt in point.items():
        pin_points.setdefault(pt, []).append(label)

    steps = [{"op": "wire.modify", "id": r["wire"], "before": wire, "set": {"line": [_flat(s) for s in retain]}}]
    branches, crossings = [], []
    for i, branch in enumerate(r["replace"]):
        line, segs = branch["line"], proposed_segments(branch["line"])
        verts = _vertices(line)
        if len(set(verts)) != len(verts):
            raise ValueError(f"replacement {i} revisits a vertex")
        touched = [(label, v) for v in verts for label in pin_points.get(v, [])]
        if not touched:
            raise ValueError(f"replacement {i} touches no expected pin")
        stray = sorted(label for pt, labels in pin_points.items()
                       if pt not in verts and any(_on(pt, s) for s in segs) for label in labels)
        if stray:
            raise ValueError(f"unintended contact: replacement {i} passes over pin {', '.join(stray)}")
        start = [label for label, v in touched if v == verts[0]]
        anchor = (start or [touched[0][0]])[0]
        if anchor not in group_of:
            raise ValueError(f"unintended contact: replacement {i} touches {anchor}, which is not an expected pin")
        group = group_of[anchor]
        bad = sorted({label for label, _ in touched if group_of.get(label) != group})
        if bad:
            raise ValueError(f"unintended contact: replacement {i} touches {', '.join(bad)} outside its group")
        intended = {v for _, v in touched}
        for owner, seg in others:
            for v in verts:
                if _on(v, seg) and not (v in intended and v in seg):
                    raise ValueError(f"unintended contact at {v[0]},{v[1]} with wire {owner}")
            for e in seg:
                if any(_on(e, s) for s in segs) and not (e in intended and e in verts):
                    raise ValueError(f"unintended contact at {e[0]},{e[1]} with wire {owner}")
            for s in segs:
                p = _crossing(s, seg)
                if p is not None:
                    crossings.append({"at": list(p), "replacement": i, "with": owner})
        steps.append({"op": "wire.create", "line": line, "net": branch["net"],
                      "allowContacts": [list(p) for p in sorted(intended)]})
        branches.append({"line": line, "net": branch["net"], "group": sorted(r["expectedGroups"][group]),
                         "contacts": [{"pin": label, "at": list(v)} for label, v in touched]})
        others += [(f"replacement {i}", s) for s in segs]

    # Simulated result: interior crossings never join; groups of the expected pins must match exactly.
    before = {wid: {"segments": observed_segments(w.get("Line")), "net": w.get("Net") or ""}
              for wid, w in state["wires"].items()}
    after = dict(before)
    after[r["wire"]] = {"segments": retain, "net": wire.get("Net") or ""}
    for i, branch in enumerate(r["replace"]):
        after[f"@replacement{i}"] = {"segments": proposed_segments(branch["line"]), "net": branch["net"] or ""}
    sim_before, sim_after = connectivity(state, before), connectivity(state, after)
    expected_keys = [key_of[label] for label in r["expectedPins"]]
    if _groups(sim_after, expected_keys) != {frozenset(key_of[x] for x in g) for g in r["expectedGroups"]}:
        label_of = {v: k for k, v in key_of.items()}
        got = sorted(sorted(label_of[k] for k in g) for g in _groups(sim_after, expected_keys))
        raise ValueError("simulated connectivity differs from expectedGroups: " + json.dumps(got))
    rest = sorted(set(sim_before) - set(expected_keys))
    if _groups(sim_before, rest) != _groups(sim_after, rest):
        raise ValueError("the split would change connections of other pins")

    keys = [[key_of[label] for label in g] for g in r["expectedGroups"]]
    expect = {"pins": {g[0]: {"notSameAs": keys[0][0]} for g in keys[1:]}, "groups": keys, "unchanged": "all-other"}
    review = {"wire": r["wire"], "net": wire.get("Net"), "locked": lock,
              "retained": [_flat(s) for s in retain], "removed": [_flat(s) for s in removed],
              "replacements": branches, "crossingsWithoutJunction": crossings,
              "pinsBefore": sorted(r["expectedPins"]), "groupsAfter": [sorted(g) for g in r["expectedGroups"]],
              "writes": "wire.modify of the reviewed wire, then one wire.create per replacement; raw wire writes "
                        "stay blocked and nothing is saved, synced or retried"}
    return {"steps": steps, "expect": expect, "review": review}


# ---------------- result ----------------
RECOVERY = {
    "split": [],
    "unchanged": ["Nothing was written. Preview a new plan from fresh state if the split is still wanted."],
    "retained_only_branch_missing": [
        "Do not retry automatically.",
        "The wire was trimmed to its retained segments but no replacement branch was drawn; the pins listed in "
        "floatingPins may now be unconnected.",
        "Run schematic-snapshot, project-diff against the reviewed baseline and schematic-erc.",
        "Redraw the branch in the editor or preview a new wire plan from fresh state; restore from the recovery "
        "ZIP if the trim must be undone."],
    "uncertain": [
        "Do not retry automatically.",
        "Read back with schematic-snapshot and project-diff against the reviewed baseline before any further edit.",
        "Compare the resulting endpoint sets with the plan review (groupsAfter); restore from the recovery ZIP "
        "if they differ."],
}


def interpret_wire_split(plan: dict, rows: list, verification: dict) -> dict:
    review = plan.get("review") or {}
    statuses = [row.get("status") for row in rows]
    modify, creates = (statuses[0] if statuses else "unattempted"), statuses[1:]
    verdict = verification.get("state", "unknown") if isinstance(verification, dict) else "unknown"
    if all(s == "unattempted" for s in statuses):
        state = "unchanged"
    elif statuses and all(s == "completed" for s in statuses) and verdict == "verified":
        state = "split"
    elif modify == "completed" and creates and all(s == "unattempted" for s in creates):
        state = "retained_only_branch_missing"
    else:
        state = "uncertain"
    replacements, floating = [], set()
    for i, branch in enumerate(review.get("replacements") or []):
        row = rows[i + 1] if i + 1 < len(rows) else {}
        entry = {"index": i, "line": branch.get("line"), "group": branch.get("group"),
                 "status": row.get("status", "unknown")}
        if "error" in row:
            entry["error"] = row["error"]
        if entry["status"] != "completed":
            floating.update(branch.get("group") or [])
        replacements.append(entry)
    result = {"retained": {"status": modify, "segments": review.get("retained"), "removed": review.get("removed")},
              "replacements": replacements, "crossingsWithoutJunction": review.get("crossingsWithoutJunction"),
              "verification": verdict, "state": state, "recovery": RECOVERY[state]}
    if state == "retained_only_branch_missing":
        result["floatingPins"] = sorted(floating)
    return result
