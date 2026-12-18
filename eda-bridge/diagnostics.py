"""Read-only coverage, strict DRC and snapshot comparison. No editor dependencies."""
from collections import Counter
import json
import re

KEYS = ("lines", "arcs", "vias", "pours", "fills", "components", "freePads", "nets", "teardrops")


def damaged(value):
    if isinstance(value, dict):
        return "__error" in value or any(map(damaged, value.values()))
    if isinstance(value, list):
        return any(map(damaged, value))
    return value == "[depth]"


def sections(raw):
    data, coverage = dict(raw), {}
    for key in KEYS:
        value = raw.get(key)
        metadata = raw.get("coverage", {})
        meta = metadata.get(key, {}) if isinstance(metadata, dict) else {"state":"error"}
        info = dict(meta) if isinstance(meta, dict) else {"state": "error"}
        rows = []
        if key not in raw:
            info.update(state="unknown", reason="legacy_dump_omitted_section")
        elif not isinstance(value, list):
            info.update(state="error", reason=str(value.get("__error") if isinstance(value, dict) else "invalid section"))
        else:
            info.setdefault("state", "complete")
            if info.get("hasMore") or info.get("nextCursor") or info.get("total", len(value)) != len(value):
                info.update(state="partial", reason="incomplete page")
            if info["state"] not in ("complete", "partial", "unknown", "error"):
                info["state"] = "error"
            seen = set()
            for item in value:
                if key == "nets":
                    valid = isinstance(item, str)
                else:
                    valid = isinstance(item, dict) and "__error" not in item
                if not valid:
                    info.update(state="partial", reason="malformed row")
                    continue
                identity = item if key == "nets" else item.get("PrimitiveId")
                if not isinstance(identity, str) or not identity or identity in seen or damaged(item):
                    info.update(state="partial", reason="missing or duplicate ID or failed property")
                else:
                    seen.add(identity)
                if key == "teardrops" and (not isinstance(item.get("Refs"), list) or
                                           not all(isinstance(ref, str) for ref in item["Refs"])):
                    info.update(state="partial", reason="missing teardrop references")
                if key == "components":
                    pins = item.get("pads")
                    clean = [p for p in pins if isinstance(p, dict) and isinstance(p.get("PrimitiveId"), str)
                             and p["PrimitiveId"]] if isinstance(pins, list) else []
                    if len({p["PrimitiveId"] for p in clean}) != len(clean):
                        info.update(state="partial", reason="duplicate pin ID")
                    if not isinstance(pins, list) or len(clean) != len(pins):
                        info.update(state="partial", reason="missing component pins")
                    item = dict(item, pads=clean)
                rows.append(item)
        coverage[key], data[key] = info, rows
    coverage["pads"] = {"state": "complete" if all(coverage[k]["state"] == "complete"
                                                for k in ("freePads", "components")) else "partial"}
    return data, coverage


def drc(tree):
    findings = []

    def walk(nodes, path):
        if not isinstance(nodes, list):
            raise ValueError("invalid DRC tree")
        for node in nodes:
            if not isinstance(node, dict) or "__error" in node:
                raise ValueError("invalid DRC node")
            if "list" in node:
                if not node["list"] or "objs" in node:
                    raise ValueError("ambiguous or empty DRC group")
                walk(node["list"], path + [node.get("name")])
            elif node.get("errorType") or node.get("objs"):
                if (not isinstance(node.get("objs", []), list) or damaged(node) or
                        any(not isinstance(oid, str) or not oid for oid in node.get("objs", []))):
                    raise ValueError("invalid DRC leaf")
                findings.append(dict(node, category=path))
            else:
                raise ValueError("unknown DRC node")
    try:
        walk(tree, [])
    except (ValueError, RecursionError) as error:
        return {"outcome": "incomplete", "error": str(error), "findings": findings}
    return {"outcome": "violations" if findings else "clean", "findings": findings}


def stable(row, position=False):
    roles = []
    for i, oid in enumerate(row.get("objs", []), 1):
        obj = row.get(f"obj{i}") or {}
        kind = obj.get("typeName", "")
        net = re.match(r"^\((.*?)\)", obj.get("suffix") or "")
        roles.append([kind, None if "filled" in kind.lower() else oid, net.group(1) if net else obj.get("net")])
    return json.dumps([row.get("errorType"), row.get("ruleName"), row.get("layer"),
                       sorted(roles, key=str), row.get("pos") if position or not any(r[1] for r in roles) else None], sort_keys=True)


def difference(before, after):
    # Multiple markers on the same pair need position to distinguish them.
    groups = [Counter(map(stable, report["findings"])) for report in (before, after)]
    repeated = {key for group in groups for key, count in group.items() if count > 1}
    left, right = (Counter(stable(row, stable(row) in repeated) for row in x["findings"])
                   for x in (before, after))
    return {key: [json.loads(k) for k in values.elements()] for key, values in
            (("persistent", left & right), ("resolved", left - right), ("added", right - left))}


def geometry(raw):
    result = {}
    for key in KEYS:
        for record in raw.get(key, []):
            if key == "nets":
                result[(key, record)] = record
                continue
            row = dict(record)
            if key == "lines":
                ends = [(row.pop(side + "X"), row.pop(side + "Y")) for side in ("Start", "End")]
                row["endpoints"] = sorted(ends)
            if key == "components":
                for pin in row.pop("pads"):
                    token = ("pads", row["PrimitiveId"], pin["PrimitiveId"])
                    if token in result:
                        raise ValueError("duplicate pin")
                    result[token] = pin
            token = (key, row["PrimitiveId"])
            if token in result:
                raise ValueError("duplicate primitive")
            result[token] = row
    return result


def scope_review(plan, before, a, b, changed):
    if plan.get("expected") != before["context"]:
        raise ValueError("plan and baseline contexts differ")
    retags, pours = {}, set()
    for step in plan["steps"]:
        key = (step["kind"], step["id"])
        if step["action"] == "retag":
            retags[key] = step["net"]
        elif step["action"] == "repour" and key[0] == "pours":
            pours.add(step["id"])
        else:
            raise ValueError("unsupported operation")
        prior = a.get(key)
        if prior is None:
            raise ValueError("target missing in baseline")
        # A repour can follow a retag of the same pour.
        if step["action"] == "repour" and key in retags:
            prior = dict(prior, Net=retags[key])
        expected = geometry({key[0]: [step["before"]]})[key]
        if prior != expected:
            raise ValueError("plan and baseline geometry differ")
    unexpected = []
    for key in changed:
        if key in retags and b.get(key) == dict(a[key], Net=retags[key]):
            continue
        if key[0] == "fills" and all(row.get("PourPrimitiveId") in pours
                                     for row in (a.get(key), b.get(key)) if row):
            continue
        unexpected.append(key)
    return {"unexpected": unexpected, "missing_retags": [
        key for key, net in retags.items() if b.get(key, {}).get("Net") != net],
        "pours_without_observed_fill": sorted(pours - {
            row.get("PourPrimitiveId") for key, row in b.items() if key[0] == "fills"})}


def compare(before, after, plan=None):
    gaps, changed, drift = [], [], []
    for shot in (before, after):
        if shot["raw"].get("context") != shot["context"] or not shot.get("timestamp"):
            gaps.append("snapshot identity")
        for key, meta in sections(shot["raw"])[1].items():
            if meta["state"] != "complete":
                gaps.append(key)
        for key in ("rules", "netlist"):
            if not shot.get(key) or damaged(shot[key]):
                gaps.append(key)
        if (shot["drc"].get("outcome") not in ("clean", "violations") or
                bool(shot["drc"].get("findings")) != (shot["drc"]["outcome"] == "violations")):
            gaps.append("drc")
    if before.get("timestamp", 0) >= after.get("timestamp", 0):
        gaps.append("snapshot time")
    for key in ("pcb", "project"):
        if not before["context"].get(key) or before["context"][key] != after["context"].get(key):
            raise ValueError("different or unidentified board")
    a, b = (geometry(sections(x["raw"])[0]) for x in (before, after))
    for token in sorted(a.keys() | b.keys()):
        x, y = a.get(token), b.get(token)
        if x == y:
            continue
        if token[0] == "vias" and x and y:
            def rounded(via):
                return dict(via, X=round(via["X"], 4), Y=round(via["Y"], 4))
            if rounded(x) == rounded(y):
                drift.append(token)
                continue
        changed.append(token)
    for key in ("rules", "netlist"):
        if before.get(key) != after.get(key):
            changed.append((key,))
    scope = scope_review(plan, before, a, b, changed) if plan else None
    review = changed or after["drc"]["findings"] or (scope and any(scope.values()))
    return {"outcome": "incomplete" if gaps else "review" if review else "unchanged", "scope": scope,
            "incomplete": sorted(set(gaps)), "changed": changed, "precision_drift": drift,
            "drc": difference(before["drc"], after["drc"]) if "drc" not in gaps else None}

