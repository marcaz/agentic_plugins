"""Offline project planning and reconciliation. No editor or transport access."""
from collections import Counter, defaultdict
from copy import deepcopy
from hashlib import sha256
import json
import os
import re
from pathlib import Path

import circuit

COLLECTIONS = ("components", "wires", "graphics", "ports", "flags")
MARKERS = {"ports": ("direction", ("IN", "OUT", "BI")),
           "flags": ("flag", ("Power", "Ground", "AnalogGround", "ProtectGround"))}
VOLATILE = {"project", "session", "expected", "timestamp", "recovery", "unsaved", "saveState"}
INPUT_ERRORS = (KeyError, TypeError, IndexError, AttributeError, ValueError)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(value):
    return sha256(_json(value).encode()).hexdigest()


def _without(row, *keys):
    return {k: v for k, v in row.items() if k not in keys}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _text(value):
    return isinstance(value, str) and value.strip()


def _index(rows, key):
    result = {}
    for row in rows:
        identity = key(row)
        _require(identity not in result, f"ambiguous identity {identity}")
        result[identity] = row
    return result


def _page_key(page):
    return (page.get("board", ""), page.get("schematicName", ""), page["name"])


def _marker(kind, row, existing=False):
    field, values = MARKERS[kind]
    _require((row.get(field) in values or existing and row.get(field) in ("unknown", None)) and _text(row.get("net"))
             and all(type(row.get(k)) in (int, float) and row[k] == int(row[k])
                     and abs(row[k]) < 2**53 for k in ("x", "y"))
             and type(row.get("mirror", False)) is bool and row.get("rotation", 0) in (0, 90, 180, 270),
             f"incomplete {kind} or unknown {field}")


def _checked(snapshot):
    _json(snapshot)
    _require(snapshot.get("coverage") == "complete" and not snapshot.get("errors") and _text(snapshot.get("project"))
             and _text(snapshot.get("session")) and snapshot.get("pages"), "incomplete project")
    circuit.validate(snapshot)
    erc = snapshot["erc"]
    findings = erc["findings"]
    _require(isinstance(findings, list) and erc.get("outcome") == ("violations" if findings else "clean"),
             "incomplete ERC")
    for item in findings:
        _require(item.get("type") in ("error", "fatalError", "warn") and _text(item["rule"])
                 and isinstance(item["primitives"], list), "incomplete finding")
        for ref in item["primitives"]:
            _require(_text(ref) or isinstance(ref, dict) and _text(ref.get("primitiveId")),
                     "incomplete ERC reference")
    pages = _index(snapshot["pages"], lambda p: p["id"])
    _index(snapshot["pages"], _page_key)
    for page in pages.values():
        _require(_text(page["id"]) and _text(page["name"]) and _text(page["schematic"])
                 and page.get("coverage", "complete") == "complete", "incomplete sheet")
        seen = set()
        for kind in COLLECTIONS:
            _require(isinstance(page.get(kind, []), list), f"incomplete {kind}")
            for row in page.get(kind, []):
                _require(_text(row["id"]) and row["id"] not in seen, "missing or ambiguous primitive ID")
                seen.add(row["id"])
                if kind in MARKERS:
                    _marker(kind, row, existing=True)
    return pages


def _normalized(kind, row):
    obj = _without(row, "id")
    if (kind == "graphics" and row.get("type") == "Attribute"
            and row.get("key") in ("@Create Time", "@Update Time", "@Create Date", "@Update Date")
            and row.get("bounds") == [0, 0, 0, 0]):
        # A restore regenerates non-rendered title block timestamps.
        obj.pop("text", None)
    if kind == "components":
        obj["pins"] = sorted(row["pins"], key=lambda p: p["number"])
    return obj


def _canonical(snapshot):
    """Replace allocation IDs with unique semantic keys, including ERC references."""
    pages, ids, objects = [], {}, defaultdict(list)
    for page in snapshot["pages"]:
        key = ids[page["id"]] = _page_key(page)
        data = _without(page, "id", "schematic")
        for kind in COLLECTIONS:
            data[kind] = sorted((_normalized(kind, row) for row in page.get(kind, [])), key=_json)
            for row in page.get(kind, []):
                objects[row["id"]].append((key, kind, _hash(_normalized(kind, row))))
        data["obstacles"] = sorted(data["obstacles"], key=_json)
        pages.append(data)
    findings = []
    for finding in snapshot["erc"]["findings"]:
        refs = []
        for obj in finding["primitives"]:
            oid = obj if isinstance(obj, str) else obj["primitiveId"]
            sheet = None if isinstance(obj, str) else obj.get("sheet")
            matches = [v for v in objects[oid] if sheet is None or v[0] == ids[sheet]]
            if not matches and isinstance(obj, dict) and sheet in ids and obj.get("designator") and obj.get("name"):
                # 4.1 reports component pins as "<primitiveId>-<pinId>".
                for page in snapshot["pages"]:
                    if page["id"] != sheet:
                        continue
                    for part in page["components"]:
                        if (part["ref"] == obj["designator"] and oid.startswith(part["id"]+"-")
                                and any(pin["number"] == obj["name"] for pin in part["pins"])):
                            matches.append((ids[sheet], "pin", part["ref"], obj["name"]))
            _require(len(matches) == 1, f"unresolved ERC primitive {oid}")
            detail = {} if isinstance(obj, str) else _without(obj, "primitiveId", "sheet")
            refs.append([matches[0], detail])
        findings.append(dict(finding, primitives=sorted(refs, key=_json)))
    return dict(_without(snapshot, *VOLATILE, "erc"), pages=sorted(pages, key=_page_key),
                findings=sorted(findings, key=_json))


def match(source, target):
    """Corroborate every remapped identity with geometry, properties and membership."""
    try:
        _checked(source)
        _checked(target)
        _require(_hash(_canonical(source)) == _hash(_canonical(target)), "semantic mismatch")
        pages, schematics, boards, objects = {}, {}, {}, {}
        targets = _index(target["pages"], _page_key)
        for src in source["pages"]:
            dst = targets[_page_key(src)]
            pages[src["id"]] = dst["id"]
            board = src.get("board", "")
            boards[board] = board
            _require(schematics.setdefault(src["schematic"], dst["schematic"]) == dst["schematic"],
                     "inconsistent parent mapping")
            mapped = objects[src["id"]] = {}
            for kind in COLLECTIONS:
                rows = _index(dst.get(kind, []), lambda r: _hash(_normalized(kind, r)))
                for row in src.get(kind, []):
                    mapped[row["id"]] = rows[_hash(_normalized(kind, row))]["id"]
        _require(len(set(schematics.values())) == len(schematics), "ambiguous parent mapping")
        return dict(pages=pages, schematics=schematics, boards=boards, objects=objects)
    except INPUT_ERRORS as exc:
        raise ValueError(f"cannot match projects: {exc}") from exc


def _delta(left, right):
    a, b = Counter(map(_json, left)), Counter(map(_json, right))
    return dict(added=list(map(json.loads, sorted((b - a).elements()))),
                removed=list(map(json.loads, sorted((a - b).elements()))))


def _individual_findings(rows):
    # EasyEDA groups every floating pin in one finding. Connecting one pin
    # resolves only that member. Keep relational errors grouped.
    return [entry for row in rows for entry in (
        [dict(row, primitives=[pin]) for pin in row["primitives"]]
        if row.get("rule") == "CHECKFLOATPIN" and row["primitives"] else [row])]


AUTO_NET = re.compile(r"^\$\d+N\d+$")


def _for_validation(snapshot):
    """Unknown NC is reported by diff instead of rejected. Everything else is still validated."""
    shot = deepcopy(snapshot)
    for page in shot.get("pages") or []:
        for part in page.get("components") or []:
            for pin in part.get("pins") or []:
                if type(pin.get("nc")) is not bool:
                    pin["nc"] = False
    return shot


def _coverage(before, after):
    """Text and NC coverage of both snapshots. Partial coverage never yields a clean result."""
    text, attribute, nc, issues = "complete", "complete", "complete", []
    for label, shot in (("before", before), ("after", after)):
        for page in shot["pages"]:
            notes = page.get("annotationCoverage") or {}
            where = f"{page['id']} ({label} snapshot)"
            if notes.get("Text") == "partial" or any(
                    g.get("type") == "Text" and not isinstance(g.get("text"), str) for g in page.get("graphics", [])):
                text = "partial"
                issues.append(f"text content unavailable on {where}")
            if notes.get("Attribute") == "partial":
                attribute = "partial"
                issues.append(f"attribute content unavailable on {where}")
            if notes.get("nc") == "partial" or any(
                    type(p.get("nc")) is not bool for c in page.get("components", []) for p in c["pins"]):
                nc = "partial"
                issues.append(f"no-connect state unknown on {where}")
    return dict(text=text, attribute=attribute, nc=nc), issues


def _fields(a, b, skip=("id",)):
    """Field-level differences. A key present on one side only has only that side."""
    out = {}
    for key in sorted((a.keys() | b.keys()) - set(skip)):
        if key in a and key in b and _json(a[key]) == _json(b[key]):
            continue
        out[key] = {side: row[key] for side, row in (("before", a), ("after", b)) if key in row}
    return out


def _unknown_nc(*pins):
    return any(p is not None and type(p.get("nc")) is not bool for p in pins)


def _pin_changes(left, right):
    a, b = ({p["number"]: p for p in pins} for pins in (left, right))
    out = []
    for number in sorted(a.keys() | b.keys()):
        x, y = a.get(number), b.get(number)
        if x is not None and y is not None:
            fields = _fields(x, y, ("number",))
            if not fields:
                continue
            row = dict(number=number, fields=fields)
        else:
            row = dict(number=number, added=y) if x is None else dict(number=number, removed=x)
        if _unknown_nc(x, y):
            row["nc"] = "unknown"
        out.append(row)
    return out


def _modified(kind, x, y):
    if kind != "components":
        return dict(id=y["id"], fields=_fields(x, y))
    return dict(id=y["id"], fields=_fields(x, y, ("id", "pins")), pins=_pin_changes(x["pins"], y["pins"]))


def _by_id(left, right, kind):
    """Same project: every primitive is matched by its stable ID and reported once."""
    a, b = _index(left, lambda r: r["id"]), _index(right, lambda r: r["id"])
    modified = []
    for key in sorted(a.keys() & b.keys()):
        if _json(a[key]) != _json(b[key]):
            row = _modified(kind, a[key], b[key])
            if row["fields"] or row.get("pins"):
                modified.append(row)
    return dict(added=[b[k] for k in sorted(b.keys() - a.keys())],
                removed=[a[k] for k in sorted(a.keys() - b.keys())], modified=modified)


def _endpoints(snapshot, same):
    """Pin endpoint -> (scope, net) for every pin; None for a pin without a net."""
    nets, labels = {}, {}
    for page in snapshot["pages"]:
        scope = page["schematic"] if same else _json([page.get("board", ""), page.get("schematicName", "")])
        for part in page.get("components", []):
            for pin in part["pins"]:
                key = _json([part["id"], pin["number"]] if same else [scope, part["ref"], pin["number"]])
                labels[key] = f"{part['ref']}.{pin['number']}"
                nets[key] = (scope, pin["net"]) if pin["net"] else None
    return nets, labels


def _net_changes(before, after, same):
    """Classify net membership changes by endpoint sets across pages. Independent of ERC."""
    old, old_labels = _endpoints(before, same)
    new, new_labels = _endpoints(after, same)
    labels = {**old_labels, **new_labels}

    def groups(nets):
        out = defaultdict(set)
        for endpoint, net in nets.items():
            if net:
                out[net].add(endpoint)
        return out

    def describe(net, members):
        scope = net[0] if same else json.loads(net[0])
        return dict(net=net[1], scope=scope, endpoints=sorted(labels[e] for e in members),
                    keys=[json.loads(e) for e in sorted(members)])

    prior, current = groups(old), groups(new)
    persisting = {e for e in old.keys() & new.keys() if old[e] and new[e]}
    overlap = Counter((old[e], new[e]) for e in persisting)
    size_b = Counter(old[e] for e in persisting)
    size_a = Counter(new[e] for e in persisting)

    def flows(b, a):  # most of the prior group went into a
        return 2 * overlap[b, a] > size_b[b]

    def comes(a, b):  # most of the current group came from b
        return 2 * overlap[b, a] > size_a[a]

    merges, splits, explained = [], [], set()
    for a in sorted(current):
        sources = sorted(b for b in prior if (b, a) in overlap and flows(b, a))
        if len(sources) > 1:
            merges.append(dict(after=describe(a, current[a]), before=[describe(b, prior[b]) for b in sources],
                               labelSurvives=next((b[1] for b in sources if b[1] == a[1]), None)))
            explained.update((b, a) for b in sources)
    for b in sorted(prior):
        targets = sorted(a for a in current if (b, a) in overlap and comes(a, b))
        if len(targets) > 1:
            splits.append(dict(before=describe(b, prior[b]), after=[describe(a, current[a]) for a in targets],
                               labelSurvives=next((a[1] for a in targets if a[1] == b[1]), None)))
            explained.update((b, a) for a in targets)
    grouped = {g for pair in explained for g in pair}
    renumbered, renamed = [], []
    for (b, a) in sorted(overlap):
        if not (flows(b, a) and comes(a, b)):
            continue
        explained.add((b, a))
        if b in grouped or a in grouped or b[1] == a[1]:
            continue
        auto = bool(AUTO_NET.match(b[1]) and AUTO_NET.match(a[1]))
        same_members = prior[b] == current[a]
        row = dict(before=b[1], after=a[1], scope=describe(a, current[a])["scope"],
                   endpoints=sorted(labels[e] for e in current[a]))
        if auto and same_members:
            renumbered.append(row)
        else:
            renamed.append(dict(row, automatic=auto, sameEndpoints=same_members))
    moved = [dict(endpoint=labels[e], key=json.loads(e), before=old[e][1], after=new[e][1])
             for e in sorted(persisting) if (old[e], new[e]) not in explained and old[e] != new[e]]
    attached = [dict(endpoint=labels[e], key=json.loads(e), net=new[e][1], newEndpoint=e not in old)
                for e in sorted(new) if new[e] and not old.get(e)]
    detached = [dict(endpoint=labels[e], key=json.loads(e), net=old[e][1], removedEndpoint=e not in new)
                for e in sorted(old) if old[e] and not new.get(e)]
    return dict(merges=merges, splits=splits, renumbered=renumbered, renamed=renamed,
                attached=attached, detached=detached, moved=moved)


def diff(before, after):
    """Compare by stable identity within a project, by semantic properties across copies."""
    try:
        _checked(_for_validation(before))
        _checked(_for_validation(after))
        same = before["project"] == after["project"]
        def index(snapshot):
            return _index(snapshot["pages"], lambda p: p["id"] if same else _page_key(p))

        old, new = index(before), index(after)
        coverage, issues = _coverage(before, after)
        changes, pins, parts = [], [], []
        prior = _without(before, *VOLATILE, "pages", "erc")
        current = _without(after, *VOLATILE, "pages", "erc")
        if _json(prior) != _json(current):
            changes.append(dict(kind="project", before=prior, after=current))
        for key in sorted(old.keys() | new.keys()):
            left, right = old.get(key, {}), new.get(key, {})
            page = (right or left)["id"]
            skip = (*COLLECTIONS, "annotationCoverage") if same else (
                *COLLECTIONS, "annotationCoverage", "id", "schematic")
            a, b = _without(left, *skip), _without(right, *skip)
            if _json(a) != _json(b):
                changes.append(dict(page=page, kind="page", before=a, after=b))
            for kind in COLLECTIONS:
                if same:
                    delta = _by_id(left.get(kind, []), right.get(kind, []), kind)
                else:
                    delta = _delta(*([_normalized(kind, r) for r in sheet.get(kind, [])] for sheet in (left, right)))
                if any(delta.values()):
                    changes.append(dict(page=page, kind=kind, **delta))
            def by_ref(sheet):
                return {c["ref"]: c for c in sheet.get("components", [])}
            if same:
                for row in next((c["modified"] for c in changes
                                 if c.get("page") == page and c["kind"] == "components"), []):
                    ref = next(c["ref"] for c in right["components"] if c["id"] == row["id"])
                    parts.append(dict(page=page, ref=ref, **row))
            else:
                a, b = by_ref(left), by_ref(right)
                for ref in sorted(a.keys() & b.keys()):
                    x, y = _normalized("components", a[ref]), _normalized("components", b[ref])
                    if _json(x) != _json(y):
                        row = _modified("components", dict(x, id=a[ref]["id"]), dict(y, id=b[ref]["id"]))
                        parts.append(dict(page=page, ref=ref, **row))
            def membership(sheet):
                return {(c["ref"], p["number"]): p for c in sheet.get("components", []) for p in c["pins"]}
            a, b = membership(left), membership(right)
            for ref, number in sorted(a.keys() | b.keys()):
                x, y = a.get((ref, number)), b.get((ref, number))
                state = [[p["net"], p["nc"]] if p else None for p in (x, y)]
                if state[0] != state[1]:
                    row = dict(page=page, ref=ref, number=number, before=state[0], after=state[1])
                    if _unknown_nc(x, y):
                        row["nc"] = "unknown"
                    pins.append(row)
        x, y = (s["erc"]["findings"] if same else _canonical(s)["findings"] for s in (before, after))
        x, y = _individual_findings(x), _individual_findings(y)
        erc = _delta(x, y)
        remaining = Counter(map(_json, x)) & Counter(map(_json, y))
        if "partial" in coverage.values():
            outcome = "incomplete"
        else:
            outcome = "changed" if changes or any(erc.values()) else "unchanged"
        return dict(outcome=outcome,
                    persistingFindings=[json.loads(i) for i in sorted(remaining.elements())],
                    changes=changes, pinChanges=pins, componentChanges=parts,
                    netChanges=_net_changes(before, after, same), erc=erc, coverage=coverage, issues=issues)
    except INPUT_ERRORS as exc:
        return dict(outcome="incomplete", issues=[str(exc)])


def _expand(snapshot, request):
    shot = deepcopy(snapshot)
    pages = _checked(shot)
    for page in pages.values():
        for key in ("ports", "flags", "graphics"):
            page.setdefault(key, [])
        page.setdefault("coverage", "complete")
    steps = []
    for item in request.get("newPages", []):
        alias = item["id"]
        _require(set(item) <= {"id", "name", "schematic", "board"} and _text(alias)
                 and alias.startswith("@") and alias not in pages and _text(item["name"]), "invalid new page")
        parents = [p for p in pages.values() if p["schematic"] == item["schematic"]]
        _require(parents and all(p.get("board") == item.get("board", parents[0].get("board")) for p in parents),
                 "unknown or inconsistent parent")
        parent = {k: parents[0][k] for k in ("board", "schematic", "schematicName") if k in parents[0]}
        page = dict(parent, id=alias, name=item["name"], components=[], wires=[], obstacles=[],
                    ports=[], flags=[], graphics=[], coverage="complete")
        if "annotationCoverage" in parents[0]:
            # A new page starts empty, so the extension reports complete annotation coverage.
            page["annotationCoverage"] = {"Text": "complete", "Attribute": "complete", "nc": "complete"}
        pages[alias] = page
        shot["pages"].append(page)
        steps.append(dict(action="create-page", page=alias, name=item["name"], schematic=item["schematic"]))
    _checked(shot)
    return shot, pages, steps


def _touches(wire, x, y):
    return any(a <= x <= c and b <= y <= d for a, b, c, d in circuit._segments(wire))


def _groups(pages):
    groups = defaultdict(list)
    for pid, page in pages.items():
        groups[(page.get("board", ""), page["schematic"])].append(pid)
    return [dict(board=b, schematic=s, pages=sorted(ids)) for (b, s), ids in sorted(groups.items())]


def _attach(pages, request, steps, changes):
    """Validate marker junctions against planned endpoints and wires, per page."""
    pins, wires, taken = defaultdict(list), defaultdict(list), set()
    shared = defaultdict(list)
    for pid, page in pages.items():
        wires[pid].extend(page["wires"])
        for c in page["components"]:
            pins[pid].extend((c["ref"], p) for p in c["pins"])
        for kind in MARKERS:
            for marker in page[kind]:
                taken.add((pid, marker["x"], marker["y"]))
                shared[page["schematic"], marker["net"]].append(
                    {MARKERS[kind][0]: "unknown", **marker, "page": pid})
    for step in steps:
        if step["action"] == "wire":
            wires[step["page"]].append(step)
        if step["action"] == "place":
            pins[step["page"]].extend((step["designator"], p) for p in step["pins"])
    nets = {(r["page"], r["ref"], r["number"]): r["after"] for r in changes}
    affected = set()
    for kind, (field, _) in MARKERS.items():
        for row in request.get(kind, []):
            _require(set(row) <= {"page", "x", "y", "net", field, "rotation", "mirror"},
                     "unexpected marker fields")
            _marker(kind, row)
            pid, x, y, net = (row[k] for k in ("page", "x", "y", "net"))
            page = pages[pid]
            _require((pid, x, y) not in taken, "occupied marker")
            _require(not any(a <= x <= c and b <= y <= d for a, b, c, d in page["obstacles"]),
                     "marker conflicts with an obstacle")
            taken.add((pid, x, y))
            hits = [w["net"] for w in wires[pid] if _touches(w, x, y)]
            contacts = [(ref, p) for ref, p in pins[pid] if (p["x"], p["y"]) == (x, y)]
            _require(len(contacts) <= 1, "ambiguous marker contact")
            for ref, p in contacts:
                _require(not p["nc"], "no-connect pin")
                key = (pid, ref, p["number"])
                old = nets.get(key, p["net"])
                if not old:
                    changes.append(dict(page=pid, ref=ref, number=p["number"], before=old, after=net))
                    nets[key] = net
                hits.append(old or net)
            _require(hits and all(n == net for n in hits), "floating marker or conflicting net")
            key = page["schematic"], net
            shared[key].append(row)
            affected.add(key)
            steps.append(dict(row, action=kind[:-1]))
    for key in affected:
        markers = shared[key]
        _require(all(m.get("direction", m.get("flag")) not in (None, "unknown") for m in markers),
                 "unresolved existing marker")
        directions = [r["direction"] for r in markers if "direction" in r]
        if directions:
            _require(len(directions) == len(markers) and len({r["page"] for r in markers}) > 1
                     and directions.count("OUT") <= 1 and ("OUT" in directions or "BI" in directions),
                     "incompatible or unmatched port directions")
        else:
            _require(len({r["flag"] for r in markers}) == 1, "conflicting flag types")
    return [dict(schematic=s, net=n, markers=shared[s, n]) for s, n in sorted(affected)]


def _baseline(snapshot):
    return _hash(_without(snapshot, "expected", "timestamp", "recovery"))


def _reserve_markers(snapshot):
    for p in snapshot["pages"]:
        for marker in p["ports"] + p["flags"]:
            p["obstacles"].append([marker["x"], marker["y"]] * 2)


def _build(snapshot, spec):
    _json(spec)
    for field in ("newPages", "ports", "flags", "parts", "connections", "reviewWarnings"):
        _require(isinstance(spec.get(field, []), list), f"invalid {field}")
    start, pages, steps = _expand(snapshot, spec)
    options = _without(spec, "newPages", "ports", "flags", "reviewWarnings")
    cp = None
    changes = []
    if options.get("parts") or options.get("connections"):
        _reserve_markers(start)
        cp = circuit.plan(start, options)
        steps.extend(cp["steps"])
        changes = deepcopy(cp["pinChanges"])
    else:
        _require(set(options) <= {"parts", "connections", "grid"}, "unknown request")
    _require(steps or spec.get("ports") or spec.get("flags"), "empty plan")
    refs = [c["ref"] for p in pages.values() for c in p["components"]]
    refs.extend(s["designator"] for s in steps if s["action"] == "place")
    _require(len(set(refs)) == len(refs), "ambiguous designator")
    shared = _attach(pages, spec, steps, changes)
    navigation = []
    for s in steps:
        if not navigation or navigation[-1] != s["page"]:
            navigation.append(s["page"])
    result = dict(kind="project", project=snapshot["project"], session=snapshot["session"],
                  baseline=_baseline(snapshot), request=deepcopy(spec), steps=steps, pinChanges=changes,
                  navigation=navigation, dependencies=[[] if i == 0 else [i-1] for i in range(len(steps))],
                  groups=_groups(pages), shared=shared)
    return result, start, cp


def plan(snapshot, spec):
    try:
        return _build(snapshot, spec)[0]
    except INPUT_ERRORS as exc:
        raise ValueError(f"unsafe project plan: {exc}") from exc


def _review(before, candidate):
    expected, start, cp = _build(before, candidate["request"])
    if candidate.get("kind") == "transfer":
        _require(_hash(_without(candidate, "approval")) == candidate["approval"], "transfer plan changed")
        expected.update(kind="transfer", evidence=candidate["evidence"], approval=candidate["approval"])
    _require(_json(expected) == _json(candidate), "stale or modified plan")
    return start, cp


def preview(before, plan):
    start, _ = _review(before, plan)
    return circuit.render(before, start, plan["steps"])


class _MissingEvidence(ValueError):
    pass


def _check_markers(start, end, reviewed, cp):
    # Remove marker-only effects before delegating the placement and wire checks.
    old = {p["id"]: p for p in start["pages"]}
    new = {p["id"]: p for p in end["pages"]}
    _require(old.keys() == new.keys(), "unexpected page set")
    for pid, page in old.items():
        current = new[pid]
        for kind in MARKERS:
            existing = _index(page[kind], lambda x: x["id"])
            actual = _index(current.get(kind, []), lambda x: x["id"])
            _require(all(actual.get(k) == v for k, v in existing.items()), "changed existing marker")
            def marker(row):
                return {"rotation": 0, "mirror": False, **_without(row, "id", "action", "page")}
            additions = [marker(r) for k, r in actual.items() if k not in existing]
            if any(row.get(MARKERS[kind][0]) in ("unknown", None) for row in additions):
                raise _MissingEvidence("unresolved marker readback")
            expected = [marker(s) for s in reviewed["steps"]
                        if s["page"] == pid and s["action"] == kind[:-1]]
            _require(not any(_delta(additions, expected).values()), f"unexpected {kind} on {pid}")
            current[kind] = page[kind]
    for change in reviewed["pinChanges"]:
        if cp and change in cp["pinChanges"]:
            continue
        page = new[change["page"]]
        pins = [p for c in page["components"] if c["ref"] == change["ref"]
                for p in c["pins"] if p["number"] == change["number"]]
        _require(len(pins) == 1 and pins[0]["net"] == change["after"], "incorrect marker pin net")
        pins[0]["net"] = change["before"]


def verify(before, after, plan):
    report = diff(before, after)
    if report["outcome"] == "incomplete":
        return report
    try:
        start, cp = _review(before, plan)
        destination = plan.get("kind") == "transfer"
        _require(before["project"] == after["project"] and before["session"] == after["session"],
                 "project or session changed")
        _require(_without(before, *VOLATILE, "pages", "erc") == _without(after, *VOLATILE, "pages", "erc"),
                 "project settings changed")
        added = report["erc"]["added"]
        _require(all(r["type"] == "warn" and (destination or r in plan["request"].get("reviewWarnings", []))
                     for r in added),
                 "new ERC findings require review")
        end = deepcopy(after)
        aliases = {p["id"]: p for p in start["pages"]}
        old_ids = {p["id"] for p in before["pages"]}
        created = {_page_key(p): p["id"] for p in aliases.values() if p["id"] not in old_ids}
        for p in end["pages"]:
            if p["id"] not in old_ids:
                p["id"] = created[_page_key(p)]
            p.setdefault("graphics", [])
            p.setdefault("coverage", "complete")
        _check_markers(start, end, plan, cp)
        if destination:
            _require(_hash(_canonical(after)) == plan["evidence"]["verifiedHash"], "copy mismatch")
        if cp:
            _reserve_markers(end)
            result = circuit.verify(start, end, cp)
            if result["outcome"] != "verified":
                return dict(result, diff=report)
        else:
            _require(sorted(start["pages"], key=_page_key) == sorted(end["pages"], key=_page_key),
                     "unexpected geometry or membership")
        return dict(outcome="verified", diff=report, issues=[])
    except _MissingEvidence as exc:
        return dict(outcome="incomplete", issues=[str(exc)], diff=report)
    except INPUT_ERRORS as exc:
        return dict(outcome="failed", issues=[str(exc)], diff=report)


def transfer(original, copy_before, copy_after, current_original, plan):
    try:
        _require(original["project"] != copy_before["project"], "working copy must be separate")
        recovery = original.get("recovery", {})
        digest = recovery.get("sha256", "")
        _require(_text(recovery.get("file")) and len(digest) == 64
                 and all(c in "0123456789abcdef" for c in digest), "missing recovery evidence")
        _require(current_original.get("recovery", recovery) == recovery, "changed recovery evidence")
        _require(original.get("unsaved") is False and current_original.get("unsaved") is False,
                 "unaccounted unsaved work")
        _checked(current_original)
        _require(_baseline(original) == _baseline(current_original), "stale original")
        mapping = match(copy_before, current_original)
        proof = verify(copy_before, copy_after, plan)
        _require(proof["outcome"] == "verified", f"unverified copy: {proof.get('issues')}")
        request = deepcopy(plan["request"])
        for page in request.get("newPages", []):
            page["schematic"] = mapping["schematics"][page["schematic"]]
        for kind in ("parts", "connections", "ports", "flags"):
            for row in request.get(kind, []):
                row["page"] = mapping["pages"].get(row["page"], row["page"])
        rebuilt = _build(current_original, request)[0]
        expected = deepcopy(plan["steps"])
        for row in expected:
            row["page"] = mapping["pages"].get(row["page"], row["page"])
            if row["action"] == "create-page":
                row["schematic"] = mapping["schematics"][row["schematic"]]
        _require(_json(expected) == _json(rebuilt["steps"]), "different destination operations")
        rebuilt.update(kind="transfer", evidence=dict(mapping=mapping, recovery=deepcopy(recovery),
                       copy=copy_after["project"], verifiedHash=_hash(_canonical(copy_after)),
                       review=_hash(plan), verification=proof))
        rebuilt["approval"] = _hash(rebuilt)
        return rebuilt
    except INPUT_ERRORS as exc:
        raise ValueError(f"unsafe transfer: {exc}") from exc


def _write(path, event, mode):
    line = _json(dict(event, digest=_hash(event))) + "\n"
    with Path(path).open(mode, encoding="utf-8", newline="\n") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


def start_journal(path, plan):
    """Create exclusively. The caller must serialize writers for each journal."""
    _require(isinstance(plan.get("steps"), list) and plan["steps"], "missing operations")
    _write(path, dict(plan=plan), "x")
    return inspect_journal(path)


def _transition(states, index, status):
    _require(type(index) is int and 0 <= index < len(states), "invalid index")
    _require(all(s == "completed" for s in states[:index]) and
             ((states[index] == "unattempted" and status == "started")
              or (states[index] == "started" and status in ("completed", "failed", "uncertain"))),
             "invalid journal transition or interrupted run")
    states[index] = status


def _journal(path):
    raw = Path(path).read_bytes()
    _require(raw.endswith(b"\n"), "truncated journal, read back before recovery")
    events = []
    previous = None
    for line in raw.splitlines():
        event = json.loads(line)
        digest = event.pop("digest")
        _require(_hash(event) == digest and event.get("previous") == previous, "damaged journal")
        if not events:
            plan = event["plan"]
            states = ["unattempted"] * len(plan["steps"])
        else:
            _transition(states, event["index"], event["status"])
        previous = digest
        events.append(event)
    return plan, states, events, previous


def record(path, index, status, result=None):
    _, states, _, previous = _journal(path)
    _transition(states, index, status)
    _write(path, dict(index=index, status=status, result=result, previous=previous), "a")
    return inspect_journal(path)


def inspect_journal(path):
    try:
        plan, states, events, _ = _journal(path)
        groups = {name: [] for name in ("completed", "failed", "uncertain", "unattempted")}
        for i, status in enumerate(states):
            groups["uncertain" if status == "started" else status].append(i)
        return dict(**groups, plan=plan, events=events[1:], requiresReadback=any(s != "unattempted" for s in states),
                    outcome="completed" if len(groups["completed"]) == len(states) else "incomplete")
    except INPUT_ERRORS as exc:
        return dict(outcome="incomplete", requiresReadback=True, issues=[str(exc)])
