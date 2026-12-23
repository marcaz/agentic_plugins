"""Netlist-level project diff (EB-009). Offline; never raises on bad input and never claims unseen coverage.

Field mappings confirmed against an EasyEDA Pro 4.1 "EasyEDA" JSON netlist export (format version 2.0.0):
top level `version`, `projectId`, `components`, `designRule`, `differentialPair`, `netClass`,
`equalLengthNetGroup`, `differentialPairGroups`; components keyed by `props["Unique ID"]` with `props`,
`altLibs` (`devices`, `footprints`) and `pinInfoMap` (`number`, `name`, `net`, ...); `designRule.netRule`
`{net: {net, ruleMap: {TrackPhysics: str}}}` and `designRule.trackPhysics` `{name: {name, isDefault, ...}}`.
An empty `TrackPhysics` value is the default. The spelling of a non-default value is not confirmed: any
other value is non-default unless it names a `trackPhysics` entry with `isDefault: true`.
Other netlist versions are reported as unknown, never compared.
"""
import json

VERSIONS = ("2.0.0",)
MODEL = ("3D Model", "3D Model Title", "3D Model Transform")
SUPPLIER = ("Supplier", "Supplier Part", "Supplier Footprint", "LCSC Part Name", "Manufacturer",
            "Manufacturer Part", "JLCPCB Part Class")
LIBRARY = ("Footprint", "FootprintName", "Device", "DeviceName", "Symbol")
ERRORS = (KeyError, TypeError, AttributeError, ValueError, RecursionError)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class _Unrecognised(ValueError):
    pass


def _need(condition, message):
    if not condition:
        raise _Unrecognised(message)


def parse(text):
    """Return the checked netlist structure or raise ValueError."""
    _need(isinstance(text, str), "netlist is not text")
    try:
        data = json.loads(text.lstrip("\ufeff"))
    except ValueError as exc:
        raise _Unrecognised(f"netlist is not JSON: {exc}") from None
    _need(isinstance(data, dict), "netlist is not an object")
    _need(data.get("version") in VERSIONS, f"unconfirmed netlist version {data.get('version')!r}")
    parts = data.get("components")
    _need(isinstance(parts, dict), "netlist components missing")
    for key, part in parts.items():
        _need(isinstance(part, dict) and isinstance(part.get("props"), dict)
              and isinstance(part.get("pinInfoMap"), dict) and isinstance(part.get("altLibs", {}), dict),
              f"unrecognised component {key}")
        _need(part["props"].get("Unique ID", key) == key, f"component key {key} differs from its Unique ID")
        for number, pin in part["pinInfoMap"].items():
            _need(isinstance(pin, dict) and isinstance(pin.get("net"), str)
                  and str(pin.get("number", number)) == number, f"unrecognised pin {key}.{number}")
    return data


def _rules(data):
    """Net rule assignments, or None when the structure is not the confirmed one."""
    rules = data.get("designRule")
    if not isinstance(rules, dict) or not isinstance(rules.get("netRule"), dict):
        return None
    physics = rules.get("trackPhysics", {})
    if not isinstance(physics, dict) or not all(isinstance(v, dict) for v in physics.values()):
        return None
    out = {}
    for net, row in rules["netRule"].items():
        if not isinstance(row, dict) or not isinstance(row.get("ruleMap"), dict) or row.get("net", net) != net:
            return None
        out[net] = row["ruleMap"]
    return out


def _defaults(data):
    physics = data["designRule"].get("trackPhysics", {})
    return {"TrackPhysics": {name for name, row in physics.items() if row.get("isDefault") is True}}


def _nondefault(rule, defaults):
    return {k: v for k, v in rule.items() if v not in ("", None) and v not in defaults.get(k, ())}


def _refs(snapshot):
    """Designator -> component ID from a snapshot. Ambiguous designators map to nothing."""
    seen = {}
    for page in (snapshot or {}).get("pages") or []:
        for part in (page.get("components") or []) if isinstance(page, dict) else []:
            if isinstance(part, dict) and isinstance(part.get("ref"), str):
                seen.setdefault(part["ref"], set()).add(part.get("id"))
    return {ref: next(iter(ids)) for ref, ids in seen.items() if len(ids) == 1}


def _category(field):
    if field.startswith("altLibs."):
        return "altLibs"
    if field in MODEL:
        return "model"
    if field in SUPPLIER:
        return "supplier"
    if field in LIBRARY:
        return "library"
    return "property"


def _fields(a, b):
    out = {}
    for key in sorted(a.keys() | b.keys()):
        if key in a and key in b and _json(a[key]) == _json(b[key]):
            continue
        out[key] = {side: row[key] for side, row in (("before", a), ("after", b)) if key in row}
    return out


def _flat(part):
    row = dict(part["props"])
    for kind, value in part.get("altLibs", {}).items():
        row["altLibs." + kind] = value
    for key, value in part.items():
        if key not in ("props", "altLibs", "pinInfoMap"):
            row["component." + key] = value
    return row


def _components(old, new, before_refs, after_refs):
    """Per-component differences, matched by the netlist's Unique ID key."""
    out = []
    a, b = old["components"], new["components"]
    for key in sorted(a.keys() | b.keys()):
        x, y = a.get(key), b.get(key)
        if x is not None and y is not None and _json(x) == _json(y):
            continue
        ref = (y or x)["props"].get("Designator")
        refs = after_refs if y is not None else before_refs
        row = dict(key=key, ref=ref, componentId=refs.get(ref), fields={}, pins=[])
        if x is None or y is None:
            row["status"] = "added" if x is None else "removed"
        else:
            row.update(status="modified", fields=_fields(_flat(x), _flat(y)))
            for number in sorted(x["pinInfoMap"].keys() | y["pinInfoMap"].keys()):
                p, q = x["pinInfoMap"].get(number), y["pinInfoMap"].get(number)
                if p is None or q is None:
                    row["pins"].append(dict(number=number, **({"added": q} if p is None else {"removed": p})))
                elif _json(p) != _json(q):
                    row["pins"].append(dict(number=number, fields=_fields(p, q)))
        row["categories"] = sorted({_category(k) for k in row["fields"]} | ({"pins"} if row["pins"] else set()))
        out.append(row)
    return out


def _endpoints(data):
    nets = {}
    for key, part in data["components"].items():
        for number, pin in part["pinInfoMap"].items():
            if pin["net"]:
                nets.setdefault(pin["net"], set()).add((key, number))
    return nets


def _net_rules(old, new):
    """Follow each prior net's rule through its endpoint membership into the later netlist."""
    before, after = _rules(old), _rules(new)
    if before is None or after is None:
        return dict(coverage="unknown", changed="unknown", lost="unknown"), ["unrecognised net rule structure"]
    old_defaults, new_defaults = _defaults(old), _defaults(new)
    issues, changed, lost, reached = [], [], [], set()
    old_nets, new_nets = _endpoints(old), _endpoints(new)
    owner = {e: net for net, members in new_nets.items() for e in members}
    for net in sorted(set(before) | set(old_nets)):
        rule = before.get(net, {})
        members = old_nets.get(net, set())
        if members:
            targets = sorted({owner[e] for e in members if e in owner})
        elif net in after or net in new_nets:
            targets = [net]  # no endpoints to follow; matched by name only
        else:
            targets = None
        kept = _nondefault(rule, old_defaults)
        if targets is None:
            if kept:
                issues.append(f"net rule on {net} cannot be followed: no endpoints")
                lost.append(dict(before=dict(net=net, rule=rule), after="unknown"))
            continue
        reached.update(targets)
        mapped = [dict(net=t, rule=after.get(t, {})) for t in targets]
        for row in mapped:
            if _json(_nondefault(row["rule"], new_defaults)) != _json(kept):
                changed.append(dict(before=dict(net=net, rule=rule), after=row))
        if kept and (not mapped or any(k not in _nondefault(row["rule"], new_defaults)
                                       for row in mapped for k in kept)):
            lost.append(dict(before=dict(net=net, rule=rule), after=mapped))
    for net in sorted((set(after) | set(new_nets)) - reached):
        if _nondefault(after.get(net, {}), new_defaults):
            changed.append(dict(before=None, after=dict(net=net, rule=after[net])))
    definitions = []
    a, b = (d["designRule"].get("trackPhysics", {}) for d in (old, new))
    for name in sorted(a.keys() | b.keys()):
        if _json(a.get(name)) != _json(b.get(name)):
            definitions.append(dict(name=name, before=a.get(name), after=b.get(name)))
    coverage = "unknown" if any(row["after"] == "unknown" for row in lost) else "complete"
    return dict(coverage=coverage, changed=changed, lost=lost, definitions=definitions), issues


def _sections(old, new):
    out = {}
    for name in sorted((old.keys() | new.keys()) - {"version", "projectId", "components", "designRule"}):
        x, y = old.get(name), new.get(name)
        if _json(x) == _json(y):
            out[name] = "unchanged"
        elif isinstance(x, dict) and isinstance(y, dict):
            out[name] = dict(added=sorted(y.keys() - x.keys()), removed=sorted(x.keys() - y.keys()),
                             modified=sorted(k for k in x.keys() & y.keys() if _json(x[k]) != _json(y[k])))
        else:
            out[name] = dict(before=x, after=y)
    return out


def compare(before_snap: dict, after_snap: dict, before_netlist: str | None, after_netlist: str | None) -> dict:
    if before_netlist is None and after_netlist is None:
        return {"coverage": "not_supplied", "components": "unknown",
                "netRules": {"coverage": "not_supplied", "changed": "unknown", "lost": "unknown"}, "issues": []}
    unknown = {"coverage": "unknown", "components": "unknown", "changed": "unknown",
               "netRules": {"coverage": "unknown", "changed": "unknown", "lost": "unknown"}}
    if before_netlist is None or after_netlist is None:
        return dict(unknown, issues=["both netlists are required"])
    try:
        old, new = parse(before_netlist), parse(after_netlist)
        issues = []
        if old.get("projectId") != new.get("projectId"):
            issues.append("netlists come from different projects")
        components = _components(old, new, _refs(before_snap), _refs(after_snap))
        rules, notes = _net_rules(old, new)
        issues.extend(notes)
        sections = _sections(old, new)
        coverage = "complete" if rules["coverage"] == "complete" else "unknown"
        changed = bool(components or rules["changed"] or rules.get("definitions")
                       or any(v != "unchanged" for v in sections.values()))
        summary = {side: dict(components=len(d["components"]), nets=len(_endpoints(d)),
                              netRules=len(d["designRule"]["netRule"]) if _rules(d) is not None else "unknown")
                   for side, d in (("before", old), ("after", new))}
        return {"coverage": coverage, "components": components, "netRules": rules, "sections": sections,
                "changed": changed if coverage == "complete" else "unknown", "summary": summary, "issues": issues}
    except ERRORS as exc:
        return dict(unknown, issues=[f"unrecognised netlist structure: {exc}"])
