"""Guarded schematic text replacement (EB-004) and No Connect to wire conversion (EB-002).

Planners only: each `build_*` turns a live sheet state into reviewed steps for the shared sheet-edit
executor (sheet_edit.py / extension applySheetEdit). A ValueError is a refusal. Nothing here writes.
"""
import json
import re

import sheet_edit

UNCHANGED = "all-other"
AUTO_NET = re.compile(r"^\$[0-9]+N")  # editor-generated net names (may renumber); same rule as the extension


def _text(value, name):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


# ---------------- EB-004 text replacement ----------------
def request_from_text_replace(args) -> dict:
    expect = sheet_edit.read_text(args.expect_file) if args.expect_file is not None else args.expect
    new = sheet_edit.read_text(args.new_file) if args.new_file is not None else args.new
    return {"page": args.page, "textId": args.text_id, "expect": expect, "new": new}


def prepare_text_replace(rpc, request: dict) -> dict:
    """Validate and normalise the request. Idempotent; needs no editor read."""
    if not isinstance(request, dict) or set(request) != {"page", "textId", "expect", "new"}:
        raise ValueError("text-replace request needs exactly page, textId, expect and new")
    _text(request["page"], "page")
    _text(request["textId"], "textId")
    if not isinstance(request["expect"], str):
        raise ValueError("expected prior text must be a string")
    if not isinstance(request["new"], str) or "\x00" in request["new"]:
        raise ValueError("new text must be a string without NUL characters")
    if request["new"] == request["expect"]:
        raise ValueError("new text equals the expected prior text")
    return {k: request[k] for k in ("page", "textId", "expect", "new")}


def _style(text):
    return {"color": text.get("TextColor"), "font": text.get("FontName"), "size": text.get("FontSize"),
            "bold": text.get("Bold"), "italic": text.get("Italic"), "underline": text.get("UnderLine"),
            "align": text.get("AlignMode")}


def build_text_replace(state: dict, request: dict) -> dict:
    request = prepare_text_replace(None, request)
    if request["page"] != state["context"].get("pcb"):
        raise ValueError("text page is not the active schematic page")
    if (state.get("coverage") or {}).get("texts") != "complete":
        raise ValueError("text primitives could not be read on this page")
    text = state["texts"].get(request["textId"])
    if not isinstance(text, dict) or text.get("PrimitiveId") != request["textId"]:
        raise ValueError("text " + request["textId"] + " not found on the active page")
    if text.get("Content") != request["expect"]:
        raise ValueError("stale prior text: the text no longer has the expected content")
    step = {"op": "text.modify", "id": request["textId"], "before": text, "set": {"content": request["new"]}}
    review = {"page": request["page"], "textId": request["textId"],
              "before": {"content": text.get("Content"), "x": text.get("X"), "y": text.get("Y"),
                         "rotation": text.get("Rotation"), "style": _style(text)},
              "after": {"content": request["new"]}}
    return {"steps": [step], "expect": {"pins": {}, "groups": [], "unchanged": UNCHANGED}, "review": review}


def _exact(row, verification):
    status = row.get("status") if isinstance(row, dict) else None
    if status == "unattempted":
        return "not_applied"
    if status == "completed" and isinstance(verification, dict) and verification.get("state") == "verified":
        return True
    return "unknown"


def interpret_text_replace(plan: dict, rows: list, verification: dict) -> dict:
    row = rows[0] if rows else {}
    status = row.get("status")
    new = plan["request"]["new"]
    exact = _exact(row, verification)
    result = {"textReplaced": {"completed": True, "unattempted": False}.get(status, "unknown"),
              "unicodePreserved": exact if any(ord(c) > 127 for c in new) else "not_applicable",
              "multilinePreserved": exact if ("\n" in new or "\r" in new) else "not_applicable",
              "state": {"completed": "replaced", "unattempted": "unchanged"}.get(status, "uncertain")}
    if status != "completed":
        result["error"] = row.get("error")
        result["recovery"] = ["Do not retry automatically.",
                              "Read the page back with schematic-snapshot before any further edit.",
                              "Preview a new text-replace plan from fresh state if the edit is still wanted."]
    return result


# ---------------- EB-002 No Connect to wire ----------------
NC_RECOVERY = ["Do not retry automatically.",
               "Run schematic-pins <ref> and schematic-erc (CHECKFLOATPIN expected while floating).",
               "Either restore the No Connect flag in the editor or preview a new nc-wire/schematic-wire plan "
               "from fresh state."]


def pin_key(ref, number):
    """Python mirror of the extension's JSON.stringify([ref, number])."""
    return json.dumps([ref, number], ensure_ascii=False, separators=(",", ":"))


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (
            float("inf"), float("-inf")):
        raise ValueError("line coordinates must be finite numbers")
    return int(value) if isinstance(value, float) and value.is_integer() else value


def request_from_nc_wire(args) -> dict:
    return {"designator": args.designator, "pin": args.pin, "flagId": args.flag_id, "line": list(args.line),
            "net": args.net}


def prepare_nc_wire(rpc, request: dict) -> dict:
    """Validate and normalise the request (integral floats become ints). Idempotent; no editor read."""
    if not isinstance(request, dict) or set(request) != {"designator", "pin", "flagId", "line", "net"}:
        raise ValueError("nc-wire request needs exactly designator, pin, flagId, line and net")
    for name in ("designator", "pin", "flagId"):
        _text(request[name], name)
    line = request["line"]
    if not isinstance(line, list) or len(line) < 4 or len(line) % 2:
        raise ValueError("line needs at least two x y points")
    net = request["net"]
    if net is not None and (not isinstance(net, str) or not net.strip()):
        raise ValueError("net must be a non-empty name or omitted")
    return {"designator": request["designator"], "pin": request["pin"], "flagId": request["flagId"],
            "line": [_number(v) for v in line], "net": net}


def _points(line):
    return [(line[i], line[i + 1]) for i in range(0, len(line), 2)]


def _on(pt, seg):
    (a, b), (c, d) = seg
    return min(a, c) <= pt[0] <= max(a, c) and min(b, d) <= pt[1] <= max(b, d)


def _orthogonal(a, b):
    return (a[0] == b[0]) != (a[1] == b[1])


def _observed(line):
    """Segments of a native wire Line, mirroring the extension's segments(line, observed=true)."""
    paths = line if line and isinstance(line[0], list) else [line]
    result = []
    for path in paths:
        if (not isinstance(path, list) or len(path) < 4 or len(path) % 2
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in path)):
            raise ValueError("unreadable wire geometry")
        start = len(result)
        packed = (path is line and len(path) % 4 == 0
                  and not any(path[i] == path[i + 2] and path[i + 1] == path[i + 3] for i in range(0, len(path), 4)))
        for i in range(2, len(path), 4 if packed else 2):
            a, b = (path[i - 2], path[i - 1]), (path[i], path[i + 1])
            if a == b:
                continue
            if not _orthogonal(a, b):
                raise ValueError("existing wire has a non-orthogonal segment; contacts cannot be checked")
            result.append((a, b))
        if len(result) == start:
            point = (path[0], path[1])
            result.append((point, point))
    return result


def _terminals(state):
    """Every connection point on the page: part pins (with pin key) and other components (net flags, ports)."""
    terminals = []
    for cid, component in state["components"].items():
        if component.get("ComponentType", "part") == "part":
            rows = state["pinRows"].get(cid)
            if not isinstance(rows, list):
                raise ValueError("pin rows incomplete: contacts cannot be checked")
            for row in rows:
                point = (row.get("X"), row.get("Y"))
                if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in point):
                    raise ValueError("pin position unavailable: contacts cannot be checked")
                terminals.append({"kind": "pin", "id": row.get("PrimitiveId"), "component": cid,
                                  "key": pin_key(component.get("Designator"), row.get("PinNumber")), "point": point})
        elif isinstance(component.get("X"), (int, float)) and isinstance(component.get("Y"), (int, float)):
            terminals.append({"kind": "flag", "id": cid, "net": component.get("Net") or "",
                              "point": (component["X"], component["Y"])})
    return terminals


def _crossings(proposed, wires, contacts):
    found = []
    for segs in wires.values():
        for seg in segs:
            for part in proposed:
                h, v = (seg, part) if seg[0][1] == seg[1][1] else (part, seg)
                if h[0][1] != h[1][1] or v[0][0] != v[1][0] or h[0] == h[1] or v[0] == v[1]:
                    continue
                point = (v[0][0], h[0][1])
                if _on(point, h) and _on(point, v) and point not in contacts and [*point] not in found:
                    found.append([*point])
    return found


def _group(wires, nets, seeds):
    """Wire IDs joined to the seed wires by endpoint contact or a shared non-empty net name."""
    group, todo = set(seeds), list(seeds)
    while todo:
        current = todo.pop()
        for other, segs in wires.items():
            if other in group:
                continue
            ends = [p for s in segs for p in s]
            mine = [p for s in wires[current] for p in s]
            if ((nets.get(current) and nets.get(current) == nets.get(other))
                    or any(_on(p, s) for p in ends for s in wires[current])
                    or any(_on(p, s) for p in mine for s in segs)):
                group.add(other)
                todo.append(other)
    return group


def build_nc_wire(state: dict, request: dict) -> dict:
    request = prepare_nc_wire(None, request)
    designator, number, flag = request["designator"], request["pin"], request["flagId"]
    if (state.get("coverage") or {}).get("pinRows") != "complete":
        raise ValueError("pin rows incomplete: contacts cannot be checked")
    parts = [cid for cid, c in state["components"].items()
             if c.get("ComponentType", "part") == "part" and c.get("Designator") == designator]
    if len(parts) != 1:
        raise ValueError(f"designator {designator} is not unique on the active page (found {len(parts)})")
    component = parts[0]
    rows = [r for r in state["pinRows"].get(component) or [] if isinstance(r, dict) and r.get("PinNumber") == number]
    if len(rows) != 1:
        raise ValueError(f"pin row missing: {designator} pin {number}")
    row = rows[0]
    if row.get("PrimitiveId") != flag or row.get("NoConnected") is not True:
        state_text = row.get("NoConnected") if isinstance(row.get("NoConnected"), bool) else "unknown"
        raise ValueError(f"stale or missing flag: {designator} pin {number} has ID {row.get('PrimitiveId')} "
                         f"and No Connect {json.dumps(state_text)}")
    line = request["line"]
    points = _points(line)
    pin_point, start, end = (row.get("X"), row.get("Y")), points[0], points[-1]
    if start != pin_point:
        raise ValueError(f"mismatched pin: the line must start at {designator} pin {number} {list(pin_point)}")
    proposed = list(zip(points, points[1:]))
    if not all(_orthogonal(a, b) for a, b in proposed):
        raise ValueError("non-orthogonal path: use nonzero horizontal and vertical segments")
    for i, a in enumerate(proposed):
        for b in proposed[:max(i - 1, 0)]:
            if any(_on(p, b) for p in a) or any(_on(p, a) for p in b):
                raise ValueError("unintended contact: the path touches itself")
        if i and (_on(proposed[i - 1][0], a) or _on(a[1], proposed[i - 1])):
            raise ValueError("unintended contact: the path doubles back on itself")
    wires = {wid: _observed(w.get("Line") or []) for wid, w in state["wires"].items()}
    terminals = _terminals(state)
    me = pin_key(designator, number)

    def contact(where, point, what):
        raise ValueError(f"unintended contact at {list(point)} ({where}) with {what}")

    # Target: an existing wire vertex/endpoint or a netted pin (or a net flag) exactly at the line end.
    target_wires = []
    for wid, segs in wires.items():
        if any(_on(end, s) for s in segs):
            if not any(end in s for s in segs):
                raise ValueError(f"dangling target: the line end lies inside wire {wid}, not on a vertex")
            target_wires.append(wid)
    at_end = [t for t in terminals if t["point"] == end and t.get("key") != me]
    for t in at_end:
        if t["kind"] == "pin" and not target_wires and not state["pins"].get(t["key"]):
            raise ValueError(f"dangling target: pin {t['key']} is not on a net")
    if not target_wires and not at_end:
        raise ValueError(f"dangling target: nothing to connect at {list(end)}")
    # Every other contact is unintended: start, interior vertices and points on the proposed segments.
    for wid, segs in wires.items():
        for seg in segs:
            if _on(start, seg):
                contact("pin", start, "wire " + wid)
            for p in points[1:-1]:
                if _on(p, seg):
                    contact("vertex", p, "wire " + wid)
            for p in seg:
                if p != end and any(_on(p, part) for part in proposed):
                    contact("path", p, "wire " + wid)
    for t in terminals:
        if t.get("key") == me or t["point"] == end:
            continue
        if any(_on(t["point"], part) for part in proposed):
            contact("path", t["point"], t.get("key") or "net flag " + t["id"])
    # Connectivity expectation and net naming.
    group = _group(wires, {wid: w.get("Net") for wid, w in state["wires"].items()}, target_wires)
    vertices = {p for wid in group for s in wires[wid] for p in s}
    joined = [t for t in terminals if t.get("key") != me and (t["point"] in vertices or t["point"] == end)]
    names = sorted({state["wires"][wid].get("Net") for wid in group if state["wires"][wid].get("Net")}
                   | {t["net"] for t in joined if t["kind"] == "flag" and t["net"]}
                   | {state["pins"][t["key"]] for t in joined if t["kind"] == "pin"
                      and state["pins"].get(t["key"]) and not AUTO_NET.match(state["pins"][t["key"]])})
    net = request["net"]
    if net is not None:
        if names and net not in names:
            raise ValueError(f"net {net} conflicts with the target net {', '.join(names)}")
        used = ({w.get("Net") for w in state["wires"].values()} | set(state["pins"].values())
                | {t["net"] for t in terminals if t["kind"] == "flag"})
        if not names and net in used:
            raise ValueError(f"net {net} already exists elsewhere; naming the wire would join another net")
    netted = sorted(t["key"] for t in joined if t["kind"] == "pin" and state["pins"].get(t["key"]))
    if netted:
        rule = {"sameAs": netted[0]}
    elif names or net:
        rule = {"net": names[0] if names else net}
    else:
        raise ValueError("dangling target: the target reaches no netted pin or named net")
    steps = [{"op": "pin.noConnect", "id": flag, "component": component, "ref": designator, "number": number,
              "before": row, "set": {"noConnected": False}},
             {"op": "wire.create", "line": line, "net": net, "allowContacts": [[*end]]}]
    others = sorted(r.get("PrimitiveId") for rows in state["pinRows"].values() for r in rows
                    if isinstance(r, dict) and r.get("NoConnected") is True and r.get("PrimitiveId") != flag)
    review = {"designator": designator, "pin": number, "flagId": flag, "componentId": component,
              "pinPoint": [*pin_point], "line": line, "net": net,
              "target": {"point": [*end], "wires": sorted(target_wires),
                         "terminals": sorted(t.get("key") or t["id"] for t in at_end), "expect": rule},
              "crossingsWithoutJunction": _crossings(proposed, wires, (start, end)),
              "otherFlaggedPinsUntouched": others,
              "order": ["remove the No Connect flag", "create the wire"]}
    return {"steps": steps, "expect": {"pins": {me: rule}, "groups": [], "unchanged": UNCHANGED}, "review": review}


def interpret_nc_wire(plan: dict, rows: list, verification: dict) -> dict:
    statuses = [(r or {}).get("status") for r in rows] + [None, None]
    flag, wire = statuses[0] or "uncertain", statuses[1] or "uncertain"
    verified = isinstance(verification, dict) and verification.get("state") == "verified"
    if flag == "unattempted" and wire == "unattempted":
        state = "unchanged"
    elif flag == "completed" and wire == "completed" and verified:
        state = "converted"
    elif flag == "completed" and wire == "unattempted":
        state = "flag_removed_wire_failed"
    else:
        state = "uncertain"
    result = {"flagRemoval": flag, "wiring": wire, "state": state}
    errors = {name: r.get("error") for name, r in zip(("flagRemoval", "wiring"), rows)
              if isinstance(r, dict) and r.get("error")}
    if errors:
        result["errors"] = errors
    if state != "converted":
        result["recovery"] = list(NC_RECOVERY)
    return result
