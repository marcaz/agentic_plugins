"""Read the same catalog shipped in the extension. Unknown operations fail closed."""
import json
from pathlib import Path
import re

source = (Path(__file__).parent / "extension/dist/index.js").read_text(encoding="utf-8")
POLICY = json.JSONDecoder().raw_decode(source.split("const POLICY = ", 1)[1])[0]


def path_kind(path):
    if not isinstance(path, str):
        return "unknown"
    if path in POLICY["paths"] or re.fullmatch(POLICY["getter"], path):
        return "read"
    # Native writes reachable only through the reviewed sheet-edit executor.
    if path in POLICY.get("guarded", []):
        return "guarded"
    for kind in ("geometry", "selection", "rules", "lifecycle"):
        if path.split(".")[-1] in POLICY[kind]:
            return kind
    return "unknown"


def nested(value):
    if isinstance(value, dict):
        if "$call" in value and path_kind(value["$call"]) != "read":
            return path_kind(value["$call"])
        value = value.values()
    elif not isinstance(value, list):
        return "read"
    for item in value:
        kind = nested(item)
        if kind != "read":
            return kind
    return "read"


def classify(req):
    op = req.get("op")
    if op not in POLICY["read"]:
        return path_kind(op)
    kind = nested(req)
    if kind != "read":
        return kind
    if op == "call":
        return path_kind(req.get("path"))
    if op in ("invoke", "list_api"):
        p = req.get("params")
        if not isinstance(p, dict):
            return "unknown"
        if op == "list_api" and p.get("ns"):
            return "read" if isinstance(p["ns"], str) else "unknown"
        getter = p.get("get")
        if path_kind(getter) != "read" or not getter.endswith(".get"):
            return "unknown"
        if op == "invoke":
            method = p.get("method")
            if not isinstance(method, str) or not re.fullmatch(POLICY["instance"], method):
                return path_kind(method) if path_kind(method) != "read" else "unknown"
    return "read"

