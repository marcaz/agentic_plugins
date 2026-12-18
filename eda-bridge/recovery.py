"""Recovery ZIP freshness (EB-011). Offline: reads a backup ZIP and optional snapshots, never the editor.

A match on the affected page is only a local primitive-identity match. It is never a verified
whole-project restore; that needs a separately restored and certified snapshot (recovery-certify).
"""
import hashlib
import io
from pathlib import Path

import epru

# EasyEDA backup record types and the snapshot collections whose primitive IDs they carry.
RECORD_MAP = {"COMPONENT": ("components", "ports", "flags", "symbols"), "WIRE": ("wires",)}
# Record types whose IDs were confirmed to equal live PrimitiveIds on a schematic export.
# None is confirmed yet, so live comparisons stay "unknown" rather than claiming a match.
CONFIRMED = frozenset()
# Records without primitive identity (document metadata). They never affect the verdict.
METADATA = frozenset({"DOCHEAD", "DOCTYPE", "HEAD", "META", "CANVAS"})
SNAPSHOT_TYPES = ("Text", "Bus", "Arc", "Circle", "Polygon", "Rectangle", "Object", "GenericPort", "Attribute")


def _snapshot_ids(page):
    ids = {key: {row.get("id") for row in page.get(key) or []} for key in ("components", "ports", "flags", "wires")}
    ids["symbols"] = {row.get("id") for row in page.get("graphics") or [] if row.get("type") not in SNAPSHOT_TYPES}
    return ids


def compare_page(doc, page):
    """Compare one SCH_PAGE document with one snapshot page. Returns (status, reasons)."""
    if page is None:
        return "unknown", ["page missing from snapshot"]
    if page.get("coverage") != "complete":
        return "unknown", ["snapshot page coverage is not complete"]
    records = {}
    unmapped = set()
    for head, body in doc["records"]:
        kind = head.get("type")
        if kind in METADATA or body is None:
            continue
        if kind not in RECORD_MAP:
            unmapped.add(kind)
            continue
        records.setdefault(kind, set()).add(head.get("id"))
    live = _snapshot_ids(page)
    reasons, differs = [], False
    for kind, collections in RECORD_MAP.items():
        expected = set().union(*(live[c] for c in collections))
        if records.get(kind, set()) != expected:
            differs = True
            reasons.append(f"{kind} identities differ")
    unconfirmed = sorted(kind for kind in RECORD_MAP if kind not in CONFIRMED)
    if unconfirmed:
        reasons.append("record mapping unconfirmed: " + ", ".join(unconfirmed))
        return "unknown", reasons
    if unmapped:
        reasons.append("unrecognized record types: " + ", ".join(sorted(map(str, unmapped))))
    if differs:
        return "differs", reasons
    if unmapped:
        return "unknown", reasons
    return "match", reasons


def _certified(certified, evidence, snapshot):
    """A certified restore of this exact ZIP whose pages equal the current snapshot."""
    return (isinstance(certified, dict) and isinstance(snapshot, dict) and certified.get("unsaved") is False
            and certified.get("recovery") == evidence and certified.get("pages") == snapshot.get("pages"))


def check(zip_path, page, snapshot=None, certified=None):
    """{"file","sha256","affectedPage","otherPages","scope","wholeProject","reasons"}."""
    path = Path(zip_path)
    data = path.read_bytes()
    docs = epru.parse_docs(epru.read_text(io.BytesIO(data)))
    sheets = [d for d in docs if d["type"] == "SCH_PAGE"]
    if [d["uuid"] for d in sheets].count(page) != 1:
        raise ValueError("recovery ZIP must contain the reviewed schematic page")
    if any(not d["uuid"] for d in sheets) or len({d["uuid"] for d in sheets}) != len(sheets):
        raise ValueError("ambiguous or missing schematic pages in recovery ZIP")
    evidence = {"file": path.name, "sha256": hashlib.sha256(data).hexdigest()}
    pages = {p.get("id"): p for p in (snapshot or {}).get("pages") or []} if snapshot else None
    reasons = []
    if pages is None:
        affected, reasons = "unknown", ["no current snapshot supplied"]
    else:
        affected, reasons = compare_page(next(d for d in sheets if d["uuid"] == page), pages.get(page))
    others = []
    for doc in sheets:
        if doc["uuid"] == page:
            continue
        if pages is None:
            status = "unknown"
        elif doc["uuid"] not in pages:
            status = "missing-in-snapshot"
        else:
            status = compare_page(doc, pages[doc["uuid"]])[0]
        others.append({"page": doc["uuid"], "status": status})
    for extra in sorted(set(pages or {}) - {d["uuid"] for d in sheets} - {page}):
        others.append({"page": extra, "status": "missing-in-zip"})
    return dict(evidence, affectedPage=affected, otherPages=others,
                scope="local-geometry-match" if affected == "match" else "unknown",
                wholeProject="verified-restore" if _certified(certified, evidence, snapshot) else "unverified",
                reasons=reasons)
