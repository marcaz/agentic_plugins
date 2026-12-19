"""Python core of the guarded sheet-edit executor (apply_plan kind "sheet-edit").

Item modules plan; the extension guards and executes a closed set of step ops. Every write needs a
reviewed plan file, FC_BRIDGE_TOKEN, a recovery ZIP containing the page, a matching live context and a
plan regenerated from live state that equals the reviewed plan. One editor confirmation per plan.
No save, reopen, PCB sync, retry, replay or rollback.
"""
import importlib
import json
import os
from pathlib import Path

import recovery as recovery_check
from version import PROTOCOL, VERSION
from workflow import read, schematic_context

EDITS = {"text-replace": ("sch_edit", "text_replace"), "nc-wire": ("sch_edit", "nc_wire"),
         "wire-split": ("wire_split", "wire_split"), "device-replace": ("sch_replace", "device_replace"),
         "footprint-bind": ("footprints", "footprint_bind")}
# Exact field sets per step op. Any other key is refused here and again in the extension.
STEP_FIELDS = {
    "text.modify": {"op", "id", "before", "set"},
    "pin.noConnect": {"op", "id", "component", "ref", "number", "before", "set"},
    "wire.create": {"op", "line", "net", "allowContacts"},
    "wire.modify": {"op", "id", "before", "set"},
    "wire.delete": {"op", "id", "before"},
    "component.modify": {"op", "id", "before", "set"},
}
OPTIONAL_FIELDS = {"component.modify": {"acceptReassignedFootprint"}}
SET_FIELDS = {"text.modify": {"content"}, "pin.noConnect": {"noConnected"}, "wire.modify": {"line"},
              "component.modify": {"manufacturer", "manufacturerId", "supplier", "supplierId", "name", "footprint"}}
COMPONENT_FIELDS = {"manufacturer": "Manufacturer", "manufacturerId": "ManufacturerId", "supplier": "Supplier",
                    "supplierId": "SupplierId", "name": "Name", "footprint": "Footprint"}
PRESERVED = ("Designator", "UniqueId", "X", "Y", "Rotation", "Mirror", "AddIntoBom", "AddIntoPcb", "Symbol",
             "SubPartName", "Component", "PrimitiveLock", "GroupId")
BASELINE = ("components", "wires", "pins", "pinRows", "texts", "coverage")
PLAN_KEYS = {"kind", "format", "edit", "expected", "request", "baseline", "steps", "expect", "review"}
# Extension errors raised before any native write (validation, stale state, approval).
PRE_WRITE_ERRORS = ("stale sheet-edit plan", "stale target", "not approved", "sheet changed during approval",
                    "expired or changed context", "invalid", "plan in progress", "missing scope",
                    "stale session", "blocked", "sheet commands require", "set FC_BRIDGE_TOKEN",
                    "unsupported", "missing native function",
                    # validateSheetEdit / checkContacts / segments in extension/dist/index.js
                    "refused step", "repeated wire segment", "unintended contact",
                    "use nonzero orthogonal segments",
                    # editState/sheetState read failures (always before confirmPlan or step execution)
                    "incomplete schematic read", "incomplete wire state", "incomplete component pin map",
                    "missing or duplicate primitive ID", "missing or mismatched schematic netlist")
TOKEN_MESSAGE = "set FC_BRIDGE_TOKEN on server and client for writes"


def read_text(path):
    """UTF-8 text input (BOM tolerated), never stripped."""
    return Path(path).read_text(encoding="utf-8-sig")


def item(edit, stage):
    """The item module function for one stage: request_from, prepare, build or interpret."""
    if edit not in EDITS:
        raise ValueError("unknown sheet edit: " + str(edit))
    module, suffix = EDITS[edit]
    return getattr(importlib.import_module(module), f"{stage}_{suffix}")


def request_from(edit, args):
    return item(edit, "request_from")(args)


def _point(value):
    return (isinstance(value, list) and len(value) == 2
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value))


def _line(value):
    flat = isinstance(value, list) and len(value) >= 4 and len(value) % 2 == 0
    return flat and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)


def validate_steps(steps):
    if not isinstance(steps, list) or not steps:
        raise ValueError("sheet-edit plan has no steps")
    for index, step in enumerate(steps):
        def fail(why):
            raise ValueError(f"invalid sheet-edit step {index}: {why}")
        if not isinstance(step, dict) or step.get("op") not in STEP_FIELDS:
            fail("unknown op")
        op = step["op"]
        required, optional = STEP_FIELDS[op], OPTIONAL_FIELDS.get(op, set())
        keys = set(step)
        if not required <= keys or keys - required - optional:
            fail("unexpected or missing fields")
        if "id" in required and (not isinstance(step["id"], str) or not step["id"].strip()):
            fail("missing id")
        if "before" in required and not isinstance(step["before"], dict):
            fail("missing before state")
        if "set" in required:
            changes = step["set"]
            if not isinstance(changes, dict) or not changes or set(changes) - SET_FIELDS[op]:
                fail("unexpected set fields")
            if op == "text.modify" and (not isinstance(changes["content"], str) or "\x00" in changes["content"]):
                fail("text content must be a string")
            if op == "pin.noConnect" and changes != {"noConnected": False}:
                fail("only noConnected false is supported")
            if op == "wire.modify" and not (_line(changes["line"]) or (
                    isinstance(changes["line"], list) and changes["line"] and all(map(_line, changes["line"])))):
                fail("invalid wire line")
            if op == "component.modify" and "footprint" in changes:
                footprint = changes["footprint"]
                if not isinstance(footprint, dict) or set(footprint) != {"uuid", "libraryUuid"}:
                    fail("footprint needs uuid and libraryUuid")
        if op == "pin.noConnect" and not all(isinstance(step[k], str) and step[k] for k in ("component", "ref", "number")):
            fail("missing pin identity")
        if op == "wire.create":
            if not _line(step["line"]) or not (step["net"] is None or isinstance(step["net"], str)):
                fail("invalid wire")
            if not isinstance(step["allowContacts"], list) or not all(map(_point, step["allowContacts"])):
                fail("invalid allowContacts")
    return steps


def _normal(value):
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


def read_state(rpc):
    """Live editState of the active schematic page, bracketed by context checks."""
    info = rpc("info")
    before = schematic_context(info)
    state = rpc("sheet_state", params={"expected": info["context"]}, timeout=180)
    if (not isinstance(state, dict) or state.get("context") != info["context"]
            or any(not isinstance(state.get(k), dict) for k in BASELINE)
            or before != schematic_context(rpc("info"))):
        raise ValueError("incomplete sheet state or schematic changed during read")
    return state


def preview(rpc, edit, request):
    """Build a reviewed plan from live state. No write is possible from here."""
    prepare, build = item(edit, "prepare"), item(edit, "build")
    json.dumps(request, allow_nan=False)
    prepared = prepare(rpc, request)
    state = read_state(rpc)
    built = build(state, prepared)
    if not isinstance(built, dict) or set(built) != {"steps", "expect", "review"}:
        raise ValueError("item planner returned an invalid plan")
    validate_steps(built["steps"])
    expect = built["expect"]
    if not isinstance(expect, dict) or expect.get("unchanged") != "all-other":
        raise ValueError("plan must expect every other primitive unchanged")
    plan = {"kind": "sheet-edit", "format": 1, "edit": edit, "expected": state["context"], "request": prepared,
            "baseline": {k: state[k] for k in BASELINE}, "steps": built["steps"], "expect": expect,
            "review": built["review"]}
    return _normal(plan)


def check_plan(plan):
    if not isinstance(plan, dict) or plan.get("kind") != "sheet-edit" or plan.get("format") != 1:
        raise ValueError("not a sheet-edit plan")
    if set(plan) - {"recovery"} != PLAN_KEYS or plan["edit"] not in EDITS:
        raise ValueError("malformed sheet-edit plan")
    validate_steps(plan["steps"])
    return plan


def regenerate(rpc, plan):
    """Rebuild the plan from live state. Any difference from the reviewed plan is stale."""
    check_plan(plan)
    fresh = preview(rpc, plan["edit"], plan["request"])
    if fresh != {k: v for k, v in plan.items() if k != "recovery"}:
        raise ValueError("reviewed sheet-edit plan no longer matches the editor")
    return fresh


# ---------------- independent Python readback ----------------
def _segments(line, observed=False):
    """Undirected segments of a wire Line, mirroring the extension's segments(line, observed).

    A planned Line (step ``line``/``set.line``) is one continuous polyline. A native readback
    (``observed``) that is a flat array of 4k numbers with no zero-length pair lists independent
    endpoint pairs; no edge is invented between consecutive pairs. Nested native groups are
    polylines; zero-length native pairs are skipped and a point-only group occupies its point."""
    if not isinstance(line, list) or not line:
        raise ValueError("invalid wire path")
    paths = line if isinstance(line[0], list) else [line]
    result = []
    for path in paths:
        if (not isinstance(path, list) or len(path) < 4 or len(path) % 2
                or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in path)):
            raise ValueError("invalid wire path")
        start = len(result)
        packed = (observed and path is line and len(path) % 4 == 0
                  and not any(path[i] == path[i + 2] and path[i + 1] == path[i + 3] for i in range(0, len(path), 4)))
        for i in range(2, len(path), 4 if packed else 2):
            a, b = tuple(path[i - 2:i]), tuple(path[i:i + 2])
            if observed and a == b:
                continue
            if (a[0] == b[0]) == (a[1] == b[1]):
                raise ValueError("use nonzero orthogonal segments")
            result.append(tuple(sorted((a, b))))
        if observed and len(result) == start:
            point = tuple(path[:2])
            result.append((point, point))
    return result


def _multiset(rows):
    counts = {}
    for row in rows:
        counts[row] = counts.get(row, 0) + 1
    return counts


def _partition(pins, keys):
    groups = {}
    for key in keys:
        net = pins.get(key)
        groups.setdefault(net if net else ("", key), set()).add(key)
    return sorted(sorted(g) for g in groups.values())


def _other_rows(rows, pin):
    return [r for r in rows or [] if not (isinstance(r, dict) and r.get("PrimitiveId") == pin)]


def _same(pins, a, b):
    return bool(pins.get(a)) and pins.get(a) == pins.get(b)


def verify_state(plan, after):
    """Check a fresh sheet state against the plan: only targets changed, expectations hold."""
    issues, unknown = [], []
    base = plan["baseline"]
    if not isinstance(after, dict) or any(not isinstance(after.get(k), dict) for k in BASELINE):
        return {"state": "incomplete", "issues": ["sheet state unavailable after apply"]}
    context = after.get("context") or {}
    if any(context.get(k) != plan["expected"].get(k) for k in ("project", "pcb", "session")):
        return {"state": "incomplete", "issues": ["editor context changed after apply"]}
    steps = plan["steps"]
    touched = {"texts": set(), "wires": set(), "components": set(), "pinRows": set()}
    for step in steps:
        op = step["op"]
        if op == "text.modify":
            touched["texts"].add(step["id"])
            now = after["texts"].get(step["id"])
            if now != dict(step["before"], Content=step["set"]["content"]):
                issues.append("text " + step["id"] + " not as planned")
        elif op in ("wire.modify", "wire.delete"):
            touched["wires"].add(step["id"])
            if op == "wire.delete" and step["id"] in after["wires"]:
                issues.append("wire " + step["id"] + " still present")
        elif op == "component.modify":
            touched["components"].add(step["id"])
            now = after["components"].get(step["id"])
            if not isinstance(now, dict):
                issues.append("component " + step["id"] + " missing")
                continue
            for field in PRESERVED:
                if field not in step["before"]:
                    unknown.append(f"component {step['id']} field {field} not captured")
                elif now.get(field) != step["before"][field]:
                    issues.append(f"component {step['id']} {field} changed")
            for key, value in step["set"].items():
                actual = now.get(COMPONENT_FIELDS[key])
                if key == "footprint":
                    actual = {k: (actual or {}).get(k) for k in ("uuid", "libraryUuid")} if isinstance(actual, dict) else actual
                    accept = step.get("acceptReassignedFootprint")
                    if actual != value and not (isinstance(accept, dict) and isinstance(actual, dict)
                                                and actual.get("libraryUuid") == accept.get("libraryUuid")):
                        issues.append(f"component {step['id']} footprint not as planned")
                elif actual != value:
                    issues.append(f"component {step['id']} {key} not as planned")
        elif op == "pin.noConnect":
            touched["pinRows"].add(step["component"])
            rows = after["pinRows"].get(step["component"])
            row = next((r for r in rows or [] if isinstance(r, dict) and r.get("PrimitiveId") == step["id"]), None)
            if row is None:
                unknown.append("pin " + step["id"] + " not readable")
            elif row.get("NoConnected") is not False:
                issues.append("pin " + step["id"] + " still flagged" if row.get("NoConnected") is True
                              else "pin " + step["id"] + " No Connect state unknown")
            if _other_rows(rows, step["id"]) != _other_rows(base["pinRows"].get(step["component"]), step["id"]):
                issues.append("other pins of " + step["component"] + " changed")
    for kind in ("texts", "components", "pinRows"):
        for key in set(base[kind]) | set(after[kind]):
            if key not in touched[kind] and base[kind].get(key) != after[kind].get(key):
                issues.append(f"unplanned change in {kind} {key}")
    # Wire geometry: untouched wires identical; segment multiset equals the planned result.
    expected = []
    for key, wire in base["wires"].items():
        if key not in touched["wires"] and after["wires"].get(key) != wire:
            issues.append("unplanned change in wires " + key)
    try:
        for key, wire in base["wires"].items():
            if key not in touched["wires"]:
                expected.extend(_segments(wire.get("Line"), True))
        for step in steps:
            if step["op"] == "wire.modify":
                expected.extend(_segments(step["set"]["line"]))
            elif step["op"] == "wire.create":
                expected.extend(_segments(step["line"]))
        actual = [s for wire in after["wires"].values() for s in _segments(wire.get("Line"), True)]
    except ValueError as exc:
        unknown.append("wire geometry unreadable: " + str(exc))
    else:
        if _multiset(expected) != _multiset(actual):
            issues.append("wire segments differ from the plan")
    # Connectivity expectations and untouched pin partitions.
    pins, expect = after["pins"], plan["expect"]
    mentioned = set()
    for key, rule in (expect.get("pins") or {}).items():
        mentioned.add(key)
        if "sameAs" in rule:
            mentioned.add(rule["sameAs"])
            ok = _same(pins, key, rule["sameAs"])
        elif "notSameAs" in rule:
            mentioned.add(rule["notSameAs"])
            ok = key in pins and rule["notSameAs"] in pins and not _same(pins, key, rule["notSameAs"])
        elif "net" in rule:
            ok = pins.get(key) == rule["net"]
        else:
            ok = False
        if not ok:
            issues.append("pin expectation failed: " + key)
    for group in expect.get("groups") or []:
        mentioned.update(group)
        if not all(_same(pins, group[0], key) for key in group[1:]):
            issues.append("pin group not connected: " + ", ".join(group))
    others = set(base["pins"]) - mentioned
    if set(pins) - mentioned != others:
        issues.append("pin set changed")
    elif _partition(base["pins"], others) != _partition(pins, others):
        issues.append("connectivity of other pins changed")
    nc = any(s["op"] == "pin.noConnect" for s in steps) or plan["edit"] == "nc-wire"
    if nc and (after.get("coverage") or {}).get("nc") != "complete":
        unknown.append("No Connect coverage partial after apply")
    if touched["texts"] and (after.get("coverage") or {}).get("texts") != "complete":
        unknown.append("text coverage unavailable after apply")
    state = "failed" if issues else "incomplete" if unknown else "verified"
    return {"state": state, "issues": issues, "unknown": unknown}


def _verdict(verification):
    if not isinstance(verification, dict):
        return "incomplete"
    return verification.get("state") or verification.get("outcome") or "incomplete"


def outcome(rows, verifications):
    statuses = [row.get("status") for row in rows]
    if statuses and all(s == "completed" for s in statuses) and all(v == "verified" for v in verifications):
        return "completed"
    if all(s == "unattempted" for s in statuses):
        return "not_applied"
    if any(s in ("completed", "uncertain") for s in statuses) and any(s == "unattempted" for s in statuses):
        return "partial"
    return "incomplete"


ROW_FACTS = ("error", "primitiveId", "crossings", "reassigned", "unverified")


def _rows(reply, steps):
    rows = reply.get("rows") if isinstance(reply, dict) else None
    if (not isinstance(rows, list) or len(rows) != len(steps) or any(
            not isinstance(row, dict) or row.get("op") != step["op"]
            or row.get("status") not in ("completed", "uncertain", "unattempted")
            for row, step in zip(rows, steps))):
        return None
    result = []
    for index, (row, step) in enumerate(zip(rows, steps)):
        entry = {"index": index, "op": step["op"], "id": row.get("id", step.get("id")), "status": row["status"]}
        # Editor facts the item interpreters and reviewers rely on: created primitive IDs, crossings
        # without a junction, reassigned footprint IDs and preserved fields the plan did not capture.
        for key in ROW_FACTS:
            if key in row:
                entry[key] = row[key]
        result.append(entry)
    return result


NEXT_STEPS = ["Do not retry automatically.", "Read back with schematic-snapshot and project-diff against the "
              "reviewed baseline.", "Run schematic-erc and compare with the plan review."]


def apply(plan, recovery, rpc, snapshot=None):
    """Apply one reviewed sheet-edit plan once. Returns the §4.4 result; never retries."""
    check_plan(plan)
    if not os.environ.get("FC_BRIDGE_TOKEN"):
        raise ValueError(TOKEN_MESSAGE)
    current = read(snapshot) if snapshot else None
    page = plan["expected"].get("pcb")
    evidence = recovery_check.check(recovery, page, current)
    if evidence["affectedPage"] == "differs":
        raise ValueError("recovery ZIP differs from the current page; save a fresh backup first")
    info = rpc("info")
    if info.get("context") != plan["expected"]:
        raise ValueError("plan belongs to another page or session")
    if info.get("extension") != VERSION or info.get("protocol") != PROTOCOL:
        raise ValueError("sheet edits require the matching extension")
    sheet = info.get("sheetEdits") if isinstance(info.get("sheetEdits"), dict) else {}
    if any(sheet.get(step["op"]) is not True for step in plan["steps"]):
        raise ValueError("the editor does not support every planned edit")
    regenerate(rpc, plan)
    reference = {k: evidence[k] for k in ("file", "sha256", "affectedPage", "otherPages", "scope")}
    result = {"kind": "sheet-edit", "edit": plan["edit"], "recovery": reference}
    unattempted = [{"index": i, "op": s["op"], "id": s.get("id"), "status": "unattempted"}
                   for i, s in enumerate(plan["steps"])]
    try:
        reply = rpc("apply_plan", params=dict(plan, recovery=reference), timeout=600)
    except (SystemExit, OSError) as exc:
        # eda_client.rpc exits on an error reply; a client-side read timeout raises instead (effects unknown).
        error = (str(exc.code).split("failed: ", 1)[-1] if isinstance(exc, SystemExit)
                 else "client timeout or transport error, effects unknown: " + (str(exc) or type(exc).__name__))
        if error.startswith(PRE_WRITE_ERRORS):
            return dict(result, outcome="not_applied", steps=unattempted, error=error, editorVerification=None,
                        verification={"state": "not_run"}, item=None, readbackRequired=False,
                        next=["Preview a new plan from fresh state if the edit is still wanted."])
        return dict(result, outcome="incomplete", steps=[dict(s, status="uncertain") for s in unattempted],
                    error=error, editorVerification=None, verification={"state": "not_run"}, item=None,
                    readbackRequired=True, next=NEXT_STEPS)
    rows = _rows(reply, plan["steps"])
    if rows is None:
        return dict(result, outcome="incomplete", steps=[dict(s, status="uncertain") for s in unattempted],
                    error="uncertain result, read back before recovery", editorVerification=None,
                    verification={"state": "not_run"}, item=None, readbackRequired=True, next=NEXT_STEPS)
    editor = reply.get("verification")
    try:
        verification = verify_state(plan, read_state(rpc))
    except (SystemExit, ValueError, OSError, KeyError, TypeError) as exc:
        verification = {"state": "incomplete", "issues": ["readback failed: " + str(exc)]}
    try:
        detail = item(plan["edit"], "interpret")(plan, rows, verification)
    except Exception as exc:  # the write already happened; never lose the step report
        detail = {"state": "unknown", "error": str(exc) or type(exc).__name__}
    verdict = outcome(rows, [_verdict(editor), _verdict(verification)])
    return dict(result, outcome=verdict, steps=rows, editorVerification=editor, verification=verification,
                item=detail, readbackRequired=verdict != "completed",
                next=[] if verdict == "completed" else NEXT_STEPS)
