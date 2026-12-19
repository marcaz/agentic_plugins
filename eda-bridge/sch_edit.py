"""Guarded schematic text replacement (EB-004) and No Connect to wire conversion (EB-002).

Planners only: each `build_*` turns a live sheet state into reviewed steps for the shared sheet-edit
executor (sheet_edit.py / extension applySheetEdit). A ValueError is a refusal. Nothing here writes.
"""
import sheet_edit

UNCHANGED = "all-other"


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
def request_from_nc_wire(args) -> dict:
    raise NotImplementedError("sch_edit.request_from_nc_wire")


def prepare_nc_wire(rpc, request: dict) -> dict:
    raise NotImplementedError("sch_edit.prepare_nc_wire")


def build_nc_wire(state: dict, request: dict) -> dict:
    raise NotImplementedError("sch_edit.build_nc_wire")


def interpret_nc_wire(plan: dict, rows: list, verification: dict) -> dict:
    raise NotImplementedError("sch_edit.interpret_nc_wire")
