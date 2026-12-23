"""Read-only library probes and evidence checks. See ENGINEERING.md for JSON formats."""
import ast
import math
import operator
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from fractions import Fraction
from urllib.parse import urlsplit


def _text(x):
    return isinstance(x, str) and bool(x.strip())


def _num(x):
    return type(x) is int or (type(x) is float and math.isfinite(x))


def _obj(x):
    return x if isinstance(x, dict) else {}


def _id(row):
    return row.get("uuid"), row.get("libraryUuid")


class _Report:
    def __init__(self):
        self.failures = []
        self.missing = []

    def result(self, **data):
        status = "failed" if self.failures else "incomplete" if self.missing else "verified"
        return dict(outcome=status, failures=self.failures, missing=self.missing, **data)

    def fields(self, row, keys, label):
        missing = [key for key in keys.split() if not _text(row.get(key))]
        if missing:
            self.missing.append(f"{label} needs {', '.join(missing)}")
        return not missing

    def rows(self, value, label, empty=False):
        if not isinstance(value, list) or not all(isinstance(v, dict) for v in value) or (not value and not empty):
            self.missing.append(label)
            return []
        return value

    def read(self, rpc, path, args):
        try:
            return rpc("call", path=path, args=args)
        except (SystemExit, Exception) as exc:  # eda_client.rpc exits on unsupported methods
            self.missing.append(f"{path} unavailable ({type(exc).__name__})")


def search(rpc, query):
    """Report search coverage only. Results still require individual inspection."""
    report = _Report()
    ids = query if isinstance(query, list) else [query]
    if ids and all(_text(v) and re.fullmatch(r"C[0-9]+", v) for v in ids):
        found = report.read(rpc, "lib_Device.getByLcscIds", [ids, None, True])
    elif _text(query):
        found = report.read(rpc, "lib_Device.search", [query])
    else:
        report.failures.append("Expected a keyword or LCSC C codes")
        return report.result(candidates=[])
    rows = report.rows(found, "search results", empty=True)
    for row in rows:
        report.fields(row, "uuid libraryUuid name", "search result")
    return report.result(candidates=rows, scope="library lookup only")


def _binding(item, kind, report):
    assoc = _obj(item.get("association"))
    main = _obj(assoc.get(kind))
    if kind + "s" in assoc:
        choices = report.rows(assoc[kind + "s"], kind + " bindings")
        primary = [r for r in choices if r.get("isPrimary") is True]
        if len(primary) > 1 or (not primary and len(choices) > 1):
            report.failures.append(f"Ambiguous primary {kind}")
            return {}
        selected = (primary or choices or [{}])[0]
        if main and _id(main) != _id(selected):
            report.failures.append(f"Conflicting {kind} bindings")
        main = selected
    if assoc.get(kind + "Uuid", main.get("uuid")) != main.get("uuid"):
        report.failures.append(f"Conflicting {kind} UUID")
    return main if report.fields(main, "uuid libraryUuid", kind) else {}


def _units(item, report):
    names = item.get("subPartNames")
    if not isinstance(names, list) or not all(_text(x) for x in names):
        report.missing.append("device.subPartNames")
        return []
    if len(set(names)) != len(names):
        report.failures.append("Duplicate symbol units")
    return names or [""]


def inspect_device(rpc, device):
    """Collect fresh observations. Never fall back to caller-supplied geometry."""
    r = _Report()
    d = {k: v for k, v in _obj(device).items() if k not in ("item", "symbols", "footprint")}
    if not r.fields(d, "uuid libraryUuid", "device"):
        return r.result(device=d)
    item = d["item"] = _obj(r.read(rpc, "lib_Device.get", list(_id(d))))
    if not item:
        r.missing.append("lib_Device.get result")
        return r.result(device=d)
    if _id(item) != _id(d):
        r.failures.append("Device identity mismatch")
        return r.result(device=d)
    sym = _binding(item, "symbol", r)
    fp = _binding(item, "footprint", r)
    d["symbols"] = []
    if sym:
        units = _units(item, r)
        for unit in units:
            args = list(_id(sym)) + ([unit] if unit else [])
            geo = r.read(rpc, "lib_Symbol.getGeometry", args)
            if isinstance(geo, dict):
                if "subPartName" not in geo and unit and len(units) == 1 and _id(sym)[0] == geo.get("uuid"):
                    geo = dict(geo, subPartName=unit)
                if geo.get("subPartName", "") != unit:
                    r.failures.append(f"Unexpected geometry returned for unit {unit}")
                d["symbols"].append({"libraryUuid": sym["libraryUuid"], **geo})
    if fp:
        import footprints  # shared resolver: failures are recorded, a non-dict result is never dropped silently
        found = footprints.resolve_geometry(rpc, None, fp["uuid"], fp["libraryUuid"], order="binding-first",
                                           report_all=False)
        geo = found["geometry"]
        if isinstance(geo, dict):
            d["footprint"] = {"libraryUuid": fp["libraryUuid"], **geo}
        else:
            r.missing.append("footprint geometry")
    result = check_device(d)
    if fp:  # labelled outside the device record so reviewed evidence keeps comparing equal
        result["footprintRead"] = {"candidates": found["candidates"], "resolved": found["resolved"]}
    for key in ("missing", "failures"):
        result[key].extend(issue for issue in getattr(r, key) if issue not in result[key])
    if result["failures"]:
        result["outcome"] = "failed"
    elif result["missing"]:
        result["outcome"] = "incomplete"
    return result


def _pins(rows, r):
    expected = {}
    for p in r.rows(rows, "datasheet.pins"):
        if not r.fields(p, "number name role", "datasheet pin"):
            continue
        n = p["number"]
        if n in expected:
            r.failures.append(f"Ambiguous datasheet pin {n}")
        if p["role"] not in ("signal", "power", "nc", "ep") or (
                p["name"].upper() in ("NC", "EP") and p["name"].lower() != p["role"]):
            r.failures.append(f"Invalid pin role {n}")
        count = p.get("padCount", 1)
        if type(count) is not int or count < 1:
            r.failures.append(f"Invalid pad count {n}")
        expected[n] = p
    return expected


def _symbols(d, item, expected, r):
    binding = _binding(item, "symbol", r)
    units = _units(item, r)
    seen, seen_units = set(), set()
    for symbol in r.rows(d.get("symbols"), "symbol geometry"):
        unit = symbol.get("subPartName", "")
        if binding and _id(symbol) != _id(binding):
            r.failures.append("Symbol association mismatch")
        if not isinstance(unit, str) or unit in seen_units or (units and unit not in units):
            r.failures.append("Unexpected or duplicate unit")
            continue
        seen_units.add(unit)
        for pin in r.rows(symbol.get("pins"), f"unit {unit} pins"):
            if not r.fields(pin, "pinNumber pinName", "symbol pin"):
                continue
            n = pin["pinNumber"]
            if not all(_num(pin.get(k)) for k in ("x", "y")):
                r.missing.append(f"Pin coordinates {n}")
            if n in seen:
                r.failures.append(f"Duplicate physical pin {n}")
            seen.add(n)
            p = expected.get(n, {})
            if expected and (p.get("name") != pin["pinName"] or p.get("unit", "") != unit):
                r.failures.append(f"Pin map mismatch {unit}.{n}")
    if set(units) - seen_units:
        r.missing.append("Missing symbol units")
    elif seen and expected and seen != set(expected):
        r.failures.append("Symbol pin set differs from datasheet")


def _lands(pads, label, r, physical=False):
    lands = Counter()
    seen = set()
    for pad in r.rows(pads, label):
        if not r.fields(pad, "padNumber", label):
            continue
        if physical and r.fields(pad, "padId", label):
            if pad["padId"] in seen:
                r.failures.append("Duplicate pad ID")
            seen.add(pad["padId"])
        coords = tuple(pad.get(k) for k in ("x", "y", "width", "height", "rotation"))
        if not all(_num(v) for v in coords):
            r.missing.append(f"{label} geometry")
        elif min(coords[2:4]) <= 0:
            r.failures.append(f"{label} dimensions")
        else:
            lands[(pad["padNumber"], *coords)] += 1
    return lands


def check_device(device):
    """Check consistency of independent evidence, without asserting source authenticity."""
    d = _obj(device)
    item = _obj(d.get("item"))
    props = _obj(item.get("property"))
    sheet = _obj(d.get("datasheet"))
    review = _obj(d.get("footprintReview"))
    fp = _obj(d.get("footprint"))
    r = _Report()
    for label, row in (("device", d), ("item", item), ("footprint", fp), ("footprintReview", review)):
        r.fields(row, "uuid libraryUuid", label)
    if item and _id(item) != _id(d):
        r.failures.append("Device identity mismatch")
    r.fields(d, "manufacturer orderCode package", "device")
    r.fields(sheet, "manufacturer orderCode package revision locator url", "datasheet")
    r.fields(props, "manufacturer manufacturerId", "item.property")
    r.fields(review, "package", "footprintReview")
    try:
        url = urlsplit(sheet.get("url") if _text(sheet.get("url")) else "")
        if url.scheme not in ("https", "http") or not url.hostname:
            r.missing.append("Datasheet URL")
    except ValueError:
        r.missing.append("Malformed datasheet URL")
    for field, value in (("manufacturer", props.get("manufacturer")),
                         ("orderCode", props.get("manufacturerId")), ("package", review.get("package"))):
        values = [d.get(field), sheet.get(field), value]
        if len({v for v in values if _text(v)}) > 1:
            r.failures.append(f"Conflicting {field}")
    if "lcscId" in d and (not _text(d["lcscId"]) or not re.fullmatch("C[0-9]+", d["lcscId"])
                          or props.get("supplierId") != d["lcscId"]):
        r.failures.append("Supplier ID mismatch")
    expected = _pins(sheet.get("pins"), r)
    _symbols(d, item, expected, r)
    binding = _binding(item, "footprint", r)
    for part in (review, fp):
        if binding and part and _id(binding) != _id(part):
            r.failures.append("Footprint association mismatch")
    actual = _lands(fp.get("pads"), "footprint pads", r, physical=True)
    wanted = _lands(review.get("pads"), "reviewed lands", r)
    if actual and wanted and actual != wanted:
        r.failures.append("Land pattern mismatch")
    counts = Counter(k[0] for k in actual.elements())
    if counts and expected and dict(counts) != {n: p.get("padCount", 1) for n, p in expected.items()}:
        r.failures.append("Pad numbers or multiplicities differ from datasheet")
    return r.result(device=d, padCounts=dict(counts))


def _ranges(requirements, d, r):
    limits = r.rows(_obj(d.get("datasheet")).get("limits"), "datasheet operating limits")
    for req in r.rows(requirements, "operating requirements"):
        if not r.fields(req, "name unit conditions", "requirement"):
            continue
        name = req["name"]
        matching = [row for row in limits if all(row.get(k) == req[k] for k in ("name", "unit", "conditions"))]
        if len(matching) != 1:
            r.missing.append(f"Need one matching operating range for {name}")
            continue
        limit = matching[0]
        if not all(_num(row.get(k)) for row in (req, limit) for k in ("min", "max")):
            r.missing.append(f"Incomplete operating range for {name}")
        elif not limit["min"] <= req["min"] <= req["max"] <= limit["max"]:
            r.failures.append(f"{name} outside operating limits")


def _source(d, quote):
    """Classify a supplied quote, with no inference about present inventory."""
    try:
        stamp = datetime.fromisoformat(quote["timestamp"].replace("Z", "+00:00"))
        url = urlsplit(quote["url"])
        if (stamp.tzinfo and stamp <= datetime.now(timezone.utc) and url.scheme == "https" and url.hostname
                and quote["supplier"] in ("JLCPCB", "LCSC")
                and quote["id"] == d.get("lcscId") and _text(quote["id"])
                and quote["orderCode"] == d["orderCode"]
                and type(quote["stock"]) is int and type(quote["quantity"]) is int
                and quote["stock"] >= quote["quantity"] > 0
                and _num(quote["price"]) and quote["price"] >= 0 and _text(quote["currency"])):
            return True
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return False


def rank_candidates(requirements, candidates):
    """Rank one function's electrically eligible alternatives. Keep rejected reasons."""
    r = _Report()
    ranked, excluded = [], []
    for i, candidate in enumerate(r.rows(candidates, "candidates")):
        d = _obj(candidate.get("device"))
        check = check_device(d)
        limits = _Report()
        _ranges(requirements, d, limits)
        for key in ("failures", "missing"):
            getattr(limits, key).extend(check[key])
        new_lines = candidate.get("newBomLines")
        if type(new_lines) is not int or new_lines < 0 or type(candidate.get("inProject")) is not bool:
            limits.missing.append("Project reuse and BOM comparison")
        result = limits.result(index=i, orderCode=d.get("orderCode"))
        if result["outcome"] != "verified":
            excluded.append(result)
            continue
        quote = _obj(candidate.get("quote"))
        result.update(inProject=candidate["inProject"], newBomLines=new_lines, quote=quote,
                      sourcing="quoted" if _source(d, quote) else "unknown")
        ranked.append(result)
    ranked.sort(key=lambda x: (not x["inProject"], x["sourcing"] != "quoted", x["newBomLines"]))
    if not ranked:
        r.missing.append("No eligible candidates")
    return r.result(ranked=ranked, excluded=excluded)


_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def _calculate(node, inputs):
    # No eval, calls, attributes, exponentiation or arbitrary Python expressions.
    if isinstance(node, ast.Name):
        return Fraction(str(inputs[node.id]))
    if isinstance(node, ast.Constant) and _num(node.value):
        return Fraction(str(node.value))
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_calculate(node.left, inputs), _calculate(node.right, inputs))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -_calculate(node.operand, inputs)
    raise ValueError("Unsupported expression")


def _calculation(row, r):
    if not r.fields(row, "formula conditions tolerance unit comparison", "calculation"):
        return
    inputs = _obj(row.get("inputs"))
    if not inputs or not all(_num(v) for v in [*inputs.values(), row.get("limit"),
                                              row.get("result"), row.get("margin")]):
        r.missing.append("Calculation inputs, result, limit or margin")
        return
    try:
        if len(row["formula"]) > 256 or row["comparison"] not in ("<=", ">="):
            raise ValueError()
        result = _calculate(ast.parse(row["formula"], mode="eval").body, inputs)
        margin = Fraction(str(row["limit"])) - result
        if row["comparison"] == ">=":
            margin = -margin
        if (margin < 0 or not math.isclose(result, row["result"], rel_tol=1e-12)
                or row["margin"] < 0 or not math.isclose(margin, row["margin"], rel_tol=1e-12)):
            r.failures.append(f"Calculation or margin failed for {row['formula']}")
    except (KeyError, ArithmeticError, ValueError, SyntaxError, RecursionError):
        r.failures.append("Unsupported or undefined calculation")


def _local_pins(part, d, unit, r):
    symbols = [s for s in d["symbols"] if s.get("subPartName", "") == unit]
    if len(symbols) != 1:
        r.failures.append("Unknown unit")
        return
    symbol = symbols[0]
    box = _obj(symbol.get("fullBBox"))
    bounds = [box.get(k) for k in ("minX", "minY", "maxX", "maxY")]
    given = part.get("bounds")
    if not isinstance(given, list) or not all(_num(x) for x in bounds + given):
        r.missing.append("Symbol bounds")
    elif given != bounds or bounds[0] > bounds[2] or bounds[1] > bounds[3]:
        r.failures.append("Symbol bounds mismatch")
    roles = {p["number"]: p["role"] for p in d["datasheet"]["pins"]}
    expected = {p["pinNumber"]: (p["pinName"], p["x"], p["y"]) for p in symbol["pins"]}
    seen = set()
    for p in r.rows(part.get("pins"), "part pins"):
        if not r.fields(p, "number name", "part pin"):
            continue
        n = p["number"]
        if (n in seen or expected.get(n) != (p["name"], p.get("x"), p.get("y"))
                or not all(_num(p.get(k)) for k in ("x", "y"))
                or p.get("nc", False) is not (roles.get(n) == "nc") or p.get("net", "") != ""):
            r.failures.append(f"Local pin mismatch {n}")
        seen.add(n)
    if set(expected) != seen:
        r.failures.append("Incomplete local pin set")


def _connections(spec, snapshot, parts, r):
    pins = {}
    required = set()
    if snapshot is None:
        existing = r.rows(spec.get("existing", []), "existing parts", empty=True)
    else:
        existing = []
        pages = r.rows(_obj(snapshot).get("pages"), "snapshot pages")
        for record in [_obj(snapshot), *pages]:
            if (record.get("coverage") != "complete" or record.get("complete", True) is not True
                    or record.get("outcome", "verified") != "verified" or record.get("errors")):
                r.missing.append("Incomplete snapshot")
        page_ids = [p.get("id") for p in pages if _text(p.get("id"))]
        if len(set(page_ids)) != len(pages) or any(p.get("page") not in page_ids for p in parts):
            r.failures.append("Unknown or ambiguous page")
        for page in pages:
            for c in r.rows(page.get("components"), "snapshot components", empty=True):
                existing.append(dict(c, page=page.get("id")))
    occupied = [p.get("ref") for p in existing]
    for group, local in ((existing, False), (parts, True)):
        for part in group:
            if not r.fields(part, "ref page", "component"):
                continue
            if local and part["ref"] in occupied:
                r.failures.append(f"Occupied designator {part['ref']}")
            for pin in r.rows(part.get("pins"), "component pins", empty=True):
                if not r.fields(pin, "number", "pin"):
                    continue
                key = (part["page"], part["ref"] + "." + pin["number"])
                if key in pins:
                    r.failures.append(f"Ambiguous endpoint {key}")
                if not local and (type(pin.get("nc")) is not bool or not isinstance(pin.get("net"), str)):
                    r.missing.append(f"Unknown pin membership {key}")
                if local and not pin.get("nc") and not _text(pin.get("unusedReason")):
                    required.add(key)
                pins[key] = pin
    assigned = {}
    seen = set()
    # A reviewed net port or power flag can terminate a pin on a new sheet.
    for field in ("ports", "flags"):
        for marker in r.rows(spec.get(field, []), field, empty=True):
            if not r.fields(marker, "page net", field):
                continue
            for part in parts:
                if part.get("page") != marker["page"] or not all(
                        type(part.get(k)) in (int, float) for k in ("x", "y")):
                    continue
                for pin in r.rows(part.get("pins"), "component pins", empty=True):
                    x, y = pin.get("x"), pin.get("y")
                    if not all(type(v) in (int, float) for v in (x, y)):
                        continue
                    if part.get("mirror"):
                        x = -x
                    angle = part.get("rotation", 0)
                    if angle not in (0, 90, 180, 270):
                        continue
                    for _ in range(int(angle // 90)):
                        x, y = -y, x
                    if (part["x"] + x, part["y"] + y) == (marker.get("x"), marker.get("y")):
                        key = (part["page"], str(part.get("ref")) + "." + str(pin.get("number")))
                        if pin.get("nc") or _text(pin.get("unusedReason")) or (
                                assigned.setdefault(key, marker["net"]) != marker["net"]):
                            r.failures.append(f"Invalid marker attachment {key}")
    for link in r.rows(spec.get("connections", []), "connections", empty=bool(assigned)):
        if not r.fields(link, "page net from to", "connection"):
            continue
        if link["from"] == link["to"]:
            r.failures.append("Self connection")
        pair = link["page"], tuple(sorted((link["from"], link["to"])))
        if pair in seen:
            r.failures.append("Duplicate connection")
        seen.add(pair)
        for side in ("from", "to"):
            key = (link["page"], link[side])
            if key not in pins:
                r.failures.append(f"Unknown endpoint {key}")
                continue
            pin = pins[key]
            if pin.get("nc") or _text(pin.get("unusedReason")) or pin.get("net", "") not in ("", link["net"]) or (
                    assigned.setdefault(key, link["net"]) != link["net"]):
                r.failures.append(f"NC pin or conflicting net at {key}")
    for key in sorted(required - assigned.keys()):
        r.missing.append(f"Missing pin intent {key}")
    for part in parts:
        d = _obj(part.get("device"))
        for pin in r.rows(_obj(d.get("datasheet")).get("pins"), "datasheet pins"):
            if pin.get("role") == "ep" and pin.get("unit", "") == part.get("subPart", ""):
                key = (part.get("page"), f"{part.get('ref')}.{pin.get('number')}")
                if _text(key[0]):
                    if not _text(pin.get("net")) or key not in assigned:
                        r.missing.append(f"Exposed pad connection {key}")
                    elif assigned[key] != pin["net"]:
                        r.failures.append(f"Exposed pad net mismatch {key}")


def validate_spec(spec, snapshot=None):
    """Validate part evidence, operating ranges, reproducible margins and intended edges."""
    spec = _obj(spec)
    r = _Report()
    if spec.get("unresolved") != []:
        r.missing.append("Resolve critical questions")
    parts = r.rows(spec.get("parts"), "parts")
    requirements = r.rows(spec.get("requirements"), "requirements")
    refs, devices, units = set(), {}, defaultdict(set)
    for part in parts:
        if not r.fields(part, "ref page uuid libraryUuid", "part"):
            continue
        ref = part["ref"]
        physical = part.get("physicalRef", ref)
        unit = part.get("subPart", "")
        if ref in refs or not _text(physical) or not isinstance(unit, str) or unit in units[physical]:
            r.failures.append(f"Ambiguous designator or unit {ref}")
            continue
        refs.add(ref)
        units[physical].add(unit)
        d = _obj(part.get("device"))
        if _id(part) != _id(d) or devices.setdefault(physical, d) != d:
            r.failures.append(f"Device mismatch {ref}")
            continue
        check = check_device(d)
        local = _Report()
        _ranges([q for q in requirements if q.get("ref") == physical], d, local)
        if check["outcome"] == "verified":
            _local_pins(part, d, unit, local)
        for key in ("failures", "missing"):
            getattr(r, key).extend(f"{ref} {reason}" for reason in check[key] + getattr(local, key))
    for physical, d in devices.items():
        if units[physical] != set(_units(_obj(d.get("item")), r)):
            r.missing.append(f"Unit coverage {physical}")
    for req in requirements:
        if not _text(req.get("ref")) or req["ref"] not in devices:
            r.failures.append("Unknown requirement reference")
    for row in r.rows(spec.get("calculations"), "calculations"):
        _calculation(row, r)
    _connections(spec, snapshot, parts, r)
    return r.result()
