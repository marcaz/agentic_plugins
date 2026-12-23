"""Supplier-attribute ERC explanations (EB-013).

Findings are never removed, edited, standardized or suppressed: `annotate` returns a copy of the ERC result
with the same `findings` and `outcome`, plus `counts` and `supplierWarnings`. Every cause is labelled
"inferred". Library listing fields follow ILIB_DeviceSearchItem (pro-api-types 0.4.30); `otherProperty`
key names are not confirmed against a live listing, so a field that cannot be read is "unknown", never equal.
"""
from collections import Counter
from copy import deepcopy

SUPPLIER_RULES = ("ATTRMATCHCODE",)
SUPPLIER_PREFIX = "ATTRMATCH"
SEVERITIES = ("fatalError", "error", "warn")
FIELDS = ("orderCode", "package", "footprint", "device")


def is_supplier_rule(rule):
    return isinstance(rule, str) and (rule in SUPPLIER_RULES or rule.startswith(SUPPLIER_PREFIX))


def _text(value):
    return value if isinstance(value, str) and value else None


def _parts(snapshot):
    out = {}
    for page in (snapshot or {}).get("pages") or []:
        for part in (page.get("components") or []) if isinstance(page, dict) else []:
            if isinstance(part, dict) and _text(part.get("id")):
                out[part["id"]] = dict(part, page=page.get("id"))
    return out


def _owner(ref, parts):
    """The snapshot component an ERC primitive belongs to, or None."""
    pid = ref.get("primitiveId") if isinstance(ref, dict) else ref
    if not isinstance(pid, str):
        return None
    if pid in parts:
        return parts[pid]
    # EasyEDA 4.1 reports component pins as "<componentId>-<pinId>".
    owners = [p for cid, p in parts.items() if pid.startswith(cid + "-")]
    return owners[0] if len(owners) == 1 else None


def _designator(ref, parts):
    if isinstance(ref, dict) and _text(ref.get("designator")):
        return ref["designator"]
    owner = _owner(ref, parts)
    return owner["ref"] if owner and _text(owner.get("ref")) else None


def _pair(uuid, library):
    return {"uuid": uuid, "libraryUuid": library} if _text(uuid) and _text(library) else None


def installed(part):
    props = part.get("properties") if isinstance(part.get("properties"), dict) else {}
    return {"orderCode": _text(part.get("orderCode")), "supplier": _text(part.get("supplier")),
            "supplierId": _text(part.get("supplierId")), "manufacturer": _text(part.get("manufacturer")),
            "package": _text(props.get("Supplier Footprint")),
            "footprint": _pair(part.get("footprint"), part.get("footprintLibrary")),
            "device": _pair(part.get("uuid"), part.get("libraryUuid"))}


def _listing(value):
    """Normalise one listing entry to (state, rows)."""
    if isinstance(value, dict) and "state" in value:
        rows = value.get("rows", [])
        if value["state"] == "found" and isinstance(rows, list) and rows and all(isinstance(r, dict) for r in rows):
            return "found", rows
        return ("not_found", []) if value["state"] == "not_found" else ("unknown", [])
    if isinstance(value, dict):
        return "found", [value]
    if isinstance(value, list) and all(isinstance(r, dict) for r in value):
        return ("found", value) if value else ("not_found", [])
    return "unknown", []


def listed(row):
    other = row.get("otherProperty") if isinstance(row.get("otherProperty"), dict) else {}
    footprint = row.get("footprint") if isinstance(row.get("footprint"), dict) else {}
    return {"orderCode": _text(other.get("Manufacturer Part")) or _text(row.get("manufacturerId")),
            "package": _text(other.get("Supplier Footprint")),
            "footprint": _pair(footprint.get("uuid") or row.get("footprintUuid"), footprint.get("libraryUuid")),
            "device": _pair(row.get("uuid"), row.get("libraryUuid"))}


def compare(part, listings):
    have = installed(part)
    row = {"designator": part.get("ref"), "componentId": part.get("id"), "page": part.get("page"),
           "supplierId": have["supplierId"], "installed": have}
    entry = (listings or {}).get(have["supplierId"], "unknown") if have["supplierId"] else "unknown"
    state, rows = _listing(entry) if listings is not None else ("unknown", [])
    if state == "found" and len(rows) > 1:
        state = "ambiguous"
    row["listing"] = state
    theirs = listed(rows[0]) if state == "found" else {}
    row["fields"] = {}
    for field in FIELDS:
        a, b = have[field], theirs.get(field)
        status = "unknown" if a is None or b is None else ("match" if a == b else "differs")
        row["fields"][field] = {"installed": a, "listing": b if state == "found" else "unknown", "status": status}
    status = row["fields"]["footprint"]["status"]
    row["customFootprint"] = "unknown" if status == "unknown" else status == "differs"
    return row


def _cause(designators, rows):
    texts = []
    for row in rows:
        ref = row["designator"]
        for field, label in (("orderCode", "order code"), ("package", "package")):
            if row["fields"][field]["status"] == "differs":
                texts.append(f"{ref}: installed {label} differs from the supplier listing")
        if row["customFootprint"] is True:
            texts.append(f"{ref}: installed footprint is not the listing's footprint (custom or replaced footprint)")
    devices = {}
    for row in rows:
        device = row["installed"]["device"]
        if device:
            devices.setdefault((device["uuid"], device["libraryUuid"]), set()).add(row["installed"]["orderCode"])
    if any(len(codes) > 1 for codes in devices.values()):
        texts.append("designators share a device but carry different order codes")
    if not texts:
        return None
    return {"label": "inferred", "text": "; ".join(texts)}


def _counts(result):
    findings = result.get("findings")
    if not isinstance(findings, list):
        return "unknown"
    severity = Counter(f.get("type") for f in findings if isinstance(f, dict))
    rules = Counter(f.get("rule") for f in findings if isinstance(f, dict))
    return {"total": len(findings), "bySeverity": {s: severity.get(s, 0) for s in SEVERITIES},
            "byRule": dict(sorted((str(k), v) for k, v in rules.items())),
            "supplierWarnings": sum(1 for f in findings if isinstance(f, dict) and is_supplier_rule(f.get("rule"))),
            "complete": result.get("outcome") in ("clean", "violations")}


def annotate(result: dict, snapshot: dict | None = None, listings: dict | None = None) -> dict:
    out = deepcopy(result)
    out["counts"] = _counts(result)
    parts = _parts(snapshot)
    warnings = []
    for finding in result.get("findings") or []:
        if not isinstance(finding, dict) or not is_supplier_rule(finding.get("rule")):
            continue
        refs = finding.get("primitives") if isinstance(finding.get("primitives"), list) else []
        names = [_designator(ref, parts) for ref in refs]
        designators = sorted({n for n in names if n}) + (["unknown"] if None in names or not names else [])
        owners = {}
        for ref in refs:
            owner = _owner(ref, parts)
            if owner:
                owners[owner["id"]] = owner
        rows = [compare(owners[k], listings) for k in sorted(owners)]
        comparison = rows if snapshot is not None and rows else "unknown"
        warnings.append({"rule": finding["rule"], "type": finding.get("type"), "category": finding.get("category"),
                         "primitives": deepcopy(refs), "designators": designators, "comparison": comparison,
                         "inferredCause": _cause(designators, rows)})
    out["supplierWarnings"] = warnings
    out["supplierData"] = {"snapshot": "supplied" if snapshot is not None else "not_supplied",
                           "listings": "supplied" if listings is not None else "not_supplied"}
    return out


def listings_live(rpc, ids: list[str]) -> dict:
    """Read-only library lookup per LCSC ID. A failed or unrecognised read is "unknown", never "not_found"."""
    out = {}
    for lcsc in ids:
        try:
            rows = rpc("call", path="lib_Device.getByLcscIds", args=[lcsc, None, True])
        except (SystemExit, Exception):  # eda_client.rpc exits on failure
            out[lcsc] = "unknown"
            continue
        if isinstance(rows, list) and all(isinstance(r, dict) for r in rows):
            out[lcsc] = {"state": "found" if rows else "not_found", "rows": rows}
        else:
            out[lcsc] = "unknown"
    return out
