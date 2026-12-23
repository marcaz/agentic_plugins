"""PCB netlist, sync status and copper verification (EB-007, EB-008). Read-only, fail closed.

Timeout, empty, invalid and error stay distinct. A synchronized claim needs a complete native PCB netlist,
a complete schematic netlist and zero differences; the labelled component/pad fallback never claims it.
"""
import json
from collections import defaultdict

NETLIST_STATES = ("complete", "empty", "timeout", "invalid", "error")
FALLBACK_LABEL = "FALLBACK: component and pad comparison, not a native netlist export"
READY_TIMEOUT = 30
MARGIN = 60
SERVER_LIMIT = 1800


# ---------------- EB-007: bounded netlist read ----------------
def _context(rpc):
    info = rpc("info")
    ctx = info.get("context") if isinstance(info, dict) else None
    if not isinstance(ctx, dict) or not ctx.get("project") or not ctx.get("session"):
        raise ValueError("no current project")
    return ctx


def _classify(result, expected=None):
    """Normalise one pcb_netlist result dict into {"state", "elapsedMs"?, "error"?, "text"?}."""
    if not isinstance(result, dict) or result.get("state") not in NETLIST_STATES:
        return {"state": "invalid", "error": "unrecognized netlist reply"}
    if expected is not None and result.get("context") is not None and result["context"] != expected:
        raise ValueError("document changed during netlist read")
    out = {k: result[k] for k in ("state", "elapsedMs", "error") if k in result}
    if result["state"] == "complete":
        if not isinstance(result.get("text"), str) or not result["text"].strip():
            return dict(out, state="invalid", error="complete netlist without text")
        out["text"] = result["text"]
    return out


def netlist_read(rpc, try_rpc, pcb: str | None = None, timeout: float = 60, fmt: str = "EasyEDA") -> dict:
    """Bounded native PCB netlist. Active PCB, or one PCB of the current project via a scoped read.

    Returns {"state": complete|empty|timeout|transport_timeout|error|invalid, "elapsedMs"?, "error"?,
    "text"?, "context", "format", "pcb", "outcome"}. transport_timeout means the client or server gave up;
    the native export may still be running in the editor.
    """
    if not 1 <= timeout <= 600:
        raise ValueError("--timeout must be 1..600 seconds")
    before = _context(rpc)
    params = {"format": fmt, "timeoutMs": int(timeout * 1000)}
    scoped = None
    if pcb is None:
        if before.get("type") != 3:
            raise ValueError("open a PCB document or pass --pcb")
        reply = try_rpc("pcb_netlist", params=params, timeout=timeout + 30)
    else:
        total = READY_TIMEOUT + timeout + MARGIN
        if total > SERVER_LIMIT:
            raise ValueError("combined timeout exceeds the server limit")
        reply = try_rpc("pcb_scoped_read", params={
            "project": before["project"], "pcb": pcb, "include": ["netlist"], "netlistFormat": fmt,
            "netlistTimeoutMs": params["timeoutMs"], "readyTimeoutMs": READY_TIMEOUT * 1000}, timeout=total)
    after = _context(rpc)
    if any(after.get(k) != before.get(k) for k in ("project", "session")):
        raise ValueError("project or session changed during netlist read")
    base = {"context": before, "format": fmt, "pcb": pcb if pcb is not None else before.get("pcb")}
    if reply.get("timeout"):
        state = {"state": "transport_timeout", "error": reply.get("error")}
    elif not reply.get("ok"):
        state = {"state": "error", "error": reply.get("error")}
    elif pcb is None:
        state = _classify(reply.get("result"), before)
    else:
        result = reply.get("result")
        if not isinstance(result, dict):
            state = {"state": "invalid", "error": "unrecognized scoped read reply"}
        else:
            scoped = {k: result.get(k) for k in ("opened", "restored", "stopped")}
            if result.get("pcb") != pcb or result.get("project") != before["project"]:
                state = {"state": "invalid", "error": "scoped read for another document"}
            elif result.get("stopped"):
                state = {"state": "error", "error": "scoped read stopped: " + str(result["stopped"])}
            else:
                state = _classify(result.get("netlist"))
            if result.get("restored") is False:
                state["restored"] = False
    out = dict(base, **state)
    if scoped is not None:
        out["scoped"] = scoped
    complete = out["state"] == "complete" and (scoped is None or scoped.get("restored") is not False)
    out["outcome"] = "complete" if complete else "incomplete"
    return out


# ---------------- EB-007: sync status ----------------
def parse_netlist(text):
    """EasyEDA JSON netlist -> {(designator, pin number): net}. None when the structure is not recognised."""
    try:
        data = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None
    components = data.get("components") if isinstance(data, dict) else None
    if not isinstance(components, dict) or not components:
        return None
    pins = {}
    for item in components.values():
        if not isinstance(item, dict):
            return None
        props = item.get("props") if isinstance(item.get("props"), dict) else {}
        ref, rows = props.get("Designator"), item.get("pinInfoMap")
        if not isinstance(ref, str) or not ref or not isinstance(rows, dict):
            return None
        for key, pin in rows.items():
            number = pin.get("number", key) if isinstance(pin, dict) else None
            net = pin.get("net") if isinstance(pin, dict) else None
            if not isinstance(number, str) or not isinstance(net, str) or (ref, number) in pins:
                return None
            pins[(ref, number)] = net
    return pins


def _project_id(text):
    try:
        data = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None
    value = data.get("projectId") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value else None


def dump_pins(dump):
    """PCB dump components -> ({(designator, pad number): net}, issues)."""
    rows = dump.get("components") if isinstance(dump, dict) else None
    coverage = (dump.get("coverage") or {}).get("components") if isinstance(dump, dict) else None
    issues = []
    if not isinstance(rows, list):
        return None, ["dump has no components"]
    if isinstance(coverage, dict) and coverage.get("state") != "complete":
        issues.append("dump component coverage " + str(coverage.get("state")))
    pins = {}
    for comp in rows:
        ref = comp.get("Designator") if isinstance(comp, dict) else None
        pads = comp.get("pads") if isinstance(comp, dict) else None
        if not isinstance(ref, str) or not ref or not isinstance(pads, list):
            issues.append("component without designator or pads")
            continue
        for pad in pads:
            number = pad.get("PadNumber") if isinstance(pad, dict) else None
            net = pad.get("Net") if isinstance(pad, dict) else None
            if number is None or not (net is None or isinstance(net, str)):
                issues.append(f"unreadable pad on {ref}")
                continue
            key = (ref, str(number))
            if key in pins:
                issues.append(f"duplicate pad {ref}.{number}")
            pins[key] = net or ""
    return pins, issues


def _groups(pins):
    groups = defaultdict(set)
    for key, net in pins.items():
        if net:
            groups[net].add(key)
    return groups


def compare_pins(schematic, pcb):
    """Pin/pad differences. Auto nets ($...) are compared by membership, named nets by name."""
    gs, gp = _groups(schematic), _groups(pcb)
    out = []
    for key in sorted(set(schematic) | set(pcb)):
        a, b = schematic.get(key), pcb.get(key)
        label = f"{key[0]}.{key[1]}"
        if a is None or b is None:
            out.append({"pin": label, "schematic": a, "pcb": b, "why": "missing on one side"})
            continue
        if a.startswith("$") or b.startswith("$"):
            same = (gs.get(a, {key}) if a else {key}) == (gp.get(b, {key}) if b else {key})
        else:
            same = a == b
        if not same:
            out.append({"pin": label, "schematic": a, "pcb": b, "why": "net differs"})
    return out


def sync_status(schematic_netlist: str | None, pcb_read: dict, dump: dict | None = None) -> dict:
    """Compare the schematic with the PCB. Native netlist first; labelled component/pad fallback otherwise.

    synchronized is true only with method native-netlist, both netlists complete and zero differences.
    The fallback reports differences (false) or "unknown"; it never reports true.
    """
    result = {"synchronized": "unknown", "method": "none", "label": None, "differences": [], "issues": []}
    schematic = parse_netlist(schematic_netlist) if schematic_netlist is not None else None
    if schematic_netlist is None:
        result["issues"].append("no schematic netlist supplied")
    elif schematic is None:
        result["issues"].append("schematic netlist not recognised")
    native = pcb_read if isinstance(pcb_read, dict) else {}
    if native.get("state") == "complete":
        pcb = parse_netlist(native.get("text"))
        projects = {_project_id(schematic_netlist), _project_id(native.get("text"))} - {None}
        if pcb is None:
            result["issues"].append("PCB netlist not recognised (structure assumed equal to the schematic export)")
        elif len(projects) > 1:
            result["issues"].append("netlists belong to different projects")
            return result
        elif schematic is not None:
            result.update(method="native-netlist", differences=compare_pins(schematic, pcb))
            result["synchronized"] = not result["differences"]
            return result
    else:
        result["issues"].append("native PCB netlist " + str(native.get("state", "missing")))
    if dump is not None:
        pins, issues = dump_pins(dump.get("raw", dump) if isinstance(dump, dict) else dump)
        result["issues"].extend(issues)
        if pins is not None and schematic is not None:
            result.update(method="component-pad-fallback", label=FALLBACK_LABEL,
                          differences=compare_pins(schematic, pins))
            result["synchronized"] = False if result["differences"] else "unknown"
            if not result["differences"]:
                result["issues"].append("fallback agreement does not establish synchronization")
    return result


# ---------------- EB-008: copper and teardrop coverage ----------------
COPPER = ("lines", "arcs", "vias", "pours", "fills", "components", "freePads", "nets")
GENERIC_REGION_ROLES = ("region",)


def _roles(rid, findings):
    """DRC object roles (typeName) the native checker gave to this exact primitive ID."""
    roles = set()
    for finding in findings or []:
        if not isinstance(finding, dict):
            continue
        for i, oid in enumerate(finding.get("objs") or [], 1):
            role = (finding.get(f"obj{i}") or {}).get("typeName") if isinstance(finding.get(f"obj{i}"), dict) else None
            if oid == rid and isinstance(role, str) and role:
                roles.add(role)
    return roles


def _is_teardrop(role):
    return role.lower().replace(" ", "").replace("_", "") == "teardrop"


def classify_regions(regions: list, drc_findings: list, historical: dict | None = None) -> list:
    """Teardrop vs generic Region, only when the editor identifies that exact primitive.

    Evidence is the native DRC role of the primitive ID. A historical (backup) teardrop record alone needs
    live confirmation and stays unknown; conflicting evidence is unknown. Unknown keeps manual inspection
    pending.
    """
    past = {t.get("id") for t in (historical or {}).get("teardrops") or [] if isinstance(t, dict)}
    out = []
    for region in regions or []:
        rid = (region.get("primitiveId") or region.get("PrimitiveId")) if isinstance(region, dict) else None
        roles = _roles(rid, drc_findings) if rid else set()
        teardrop = {r for r in roles if _is_teardrop(r)}
        generic = {r for r in roles if r.lower() in GENERIC_REGION_ROLES}
        if not rid:
            row = {"class": "unknown", "evidence": "missing primitive ID"}
        elif teardrop and generic:
            row = {"class": "unknown", "evidence": "conflicting DRC roles"}
        elif teardrop:
            row = {"class": "teardrop", "evidence": "DRC teardrop" + (" + historical teardrop" if rid in past else "")}
        elif generic and rid in past:
            row = {"class": "unknown", "evidence": "DRC region conflicts with historical teardrop"}
        elif generic:
            row = {"class": "region", "evidence": "DRC region"}
        elif rid in past:
            row = {"class": "unknown", "evidence": "historical teardrop only, live confirmation pending"}
        else:
            row = {"class": "unknown", "evidence": "none"}
        row = dict({"id": rid}, **row)
        if isinstance(region, dict) and "net" in region:
            row["net"] = region["net"]
        if row["class"] == "unknown":
            row["manualInspection"] = "pending"
        out.append(row)
    return out


def copper_verification(raw: dict | None, drc: dict) -> dict:
    """Copper verification verdict beside the native DRC verdict.

    overall is "incomplete" whenever any section is not complete; teardrop coverage is unknown in the
    current editor API, so overall stays incomplete and manual inspection stays pending.
    """
    from diagnostics import sections
    drc = drc if isinstance(drc, dict) else {}
    outcome = drc.get("outcome")
    reasons = [] if outcome in ("clean", "violations") else [f"DRC verdict {outcome}"]
    teardrop_findings = sum(1 for f in drc.get("findings") or [] if isinstance(f, dict) and any(
        _is_teardrop((f.get(f"obj{i}") or {}).get("typeName") or "")
        for i in range(1, len(f.get("objs") or []) + 1) if isinstance(f.get(f"obj{i}"), dict)))
    result = {"drcOutcome": outcome, "teardrops": {"state": "unknown", "manualInspection": "pending"},
              "regions": {"state": "unknown"}, "sections": None, "drcTeardropFindings": teardrop_findings}
    if not isinstance(raw, dict):
        result["teardrops"]["reason"] = "no PCB dump read"
        result["regions"]["reason"] = "no PCB dump read"
        reasons.append("teardrop coverage unknown")
    else:
        data, coverage = sections(raw)
        meta = coverage["teardrops"]
        declared = (raw.get("coverage") or {}).get("teardrops") if isinstance(raw.get("coverage"), dict) else None
        if not (isinstance(declared, dict) and declared.get("state") == "complete"):
            # Teardrops are complete only when the dump declares it; an empty list alone proves nothing.
            meta = {"state": "unknown", "reason": (declared or {}).get("reason") if isinstance(declared, dict)
                    else "teardrop coverage not declared"} if meta["state"] == "complete" else meta
        if meta["state"] == "complete":
            result["teardrops"] = {"state": "complete", "count": len(data["teardrops"]), "manualInspection": "not_required"}
        else:
            result["teardrops"] = {"state": meta["state"], "manualInspection": "pending"}
            if meta.get("reason"):
                result["teardrops"]["reason"] = meta["reason"]
            reasons.append(f"teardrop coverage {meta['state']}")
        states = [coverage[k]["state"] for k in ("pours", "fills")]
        result["regions"] = {"state": "complete" if all(s == "complete" for s in states) else
                             "unknown" if "unknown" in states else "partial"}
        result["sections"] = {k: coverage[k]["state"] for k in COPPER}
        reasons.extend(f"{k} coverage {v}" for k, v in result["sections"].items() if v != "complete")
    result["reasons"] = reasons
    result["overall"] = "incomplete" if reasons else outcome
    return dict({"overall": result.pop("overall")}, **result)
