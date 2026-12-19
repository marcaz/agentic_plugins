"""Project footprint resolution, layer coverage, clone preview and guarded binding (EB-006, EB-012).

Reads only. A footprint binding is resolved against the project library first (the literal library
`project`), then against the bound supplier library. A project read that fails (timeout or error) is never
treated as missing: the result is unresolved and incomplete.

Layer data comes from the footprint document source (lib_Footprint.getDocumentSource). The source uses
the EasyEDA Pro record format also used by project backups (see epru.parse_docs): one record per line,
`{head json}||{body json}|`. Any field that cannot be read is reported as "unknown", never as zero.
Lengths are mil, in the footprint's own frame.
"""
import json
import socket

LIBRARY_PROJECT = "project"
GEOMETRY = "lib_Footprint.getGeometry"
SOURCE = "lib_Footprint.getDocumentSource"
PROJECT_LIBRARY = "lib_LibrariesList.getProjectLibraryUuid"

# Default layer table (EasyEDA Pro layer IDs). A LAYER table inside the source takes precedence.
LAYERS = {1: "TOP", 2: "BOTTOM", 3: "TOP_SILK", 4: "BOT_SILK", 5: "TOP_SOLDER_MASK", 6: "BOT_SOLDER_MASK",
          7: "TOP_PASTE_MASK", 8: "BOT_PASTE_MASK", 9: "TOP_ASSEMBLY", 10: "BOT_ASSEMBLY", 11: "OUTLINE",
          12: "MULTI", 13: "DOCUMENT", 14: "MECHANICAL", 48: "COMPONENT_SHAPE", 49: "COMPONENT_MARKING",
          50: "PIN_SOLDERING", 51: "PIN_FLOATING", 52: "COMPONENT_MODEL"}
MASK_LAYERS = {"TOP_SOLDER_MASK": "top", "BOT_SOLDER_MASK": "bottom"}
PASTE_LAYERS = {"TOP_PASTE_MASK": "top", "BOT_PASTE_MASK": "bottom"}
SILK_LAYERS = {"TOP_SILK": "top", "BOT_SILK": "bottom"}
PAD_SIDES = {"TOP": ("top",), "BOTTOM": ("bottom",), "MULTI": ("top", "bottom")}
DRAWINGS = ("FILL", "POLY", "ATTR", "STRING", "TEXT", "ARC", "CIRCLE", "RECT", "REGION", "IMAGE")
IGNORED = {"DOCHEAD", "META", "LAYER", "ACTIVE_LAYER", "CANVAS", "PRIMITIVE", "ELE_PLACEHOLDER", "NET",
           "LAYER_PHYS", "RULE", "RULE_TEMPLATE", "RULE_SELECTOR"}

# Source record fields used for each report field. "confirmed": observed in an EasyEDA Pro 4.1 project
# library export (records PAD, FILL, POLY, ATTR, LAYER). "unconfirmed": mapping or unit not yet checked.
FIELD_MAP = {
    "pad.number": {"record": "PAD", "field": "num", "status": "confirmed"},
    "pad.center": {"record": "PAD", "field": "centerX, centerY (mil)", "status": "confirmed"},
    "pad.rotation": {"record": "PAD", "field": "padAngle", "status": "confirmed"},
    "pad.layer": {"record": "PAD", "field": "layerId", "status": "confirmed"},
    "pad.shape": {"record": "PAD", "field": "defaultPad.padType", "status": "confirmed"},
    "pad.size": {"record": "PAD", "field": "defaultPad.width, defaultPad.height (mil)", "status": "confirmed"},
    "pad.cornerRadius": {"record": "PAD", "field": "defaultPad.radius", "status": "unconfirmed",
                         "note": "value reported as stored; unit not confirmed (one export is consistent "
                                 "with percent of the shorter pad side)"},
    "pad.special": {"record": "PAD", "field": "specialPad (per-layer shapes)", "status": "unconfirmed",
                    "note": "a non-empty specialPad makes the pad shape and corner radius unknown"},
    "pad.maskExpansion": {"record": "PAD", "field": "topSolderExpansion, bottomSolderExpansion (mil)",
                          "status": "confirmed"},
    "pad.pasteExpansion": {"record": "PAD", "field": "topPasteExpansion, bottomPasteExpansion (mil)",
                           "status": "confirmed"},
    "layer.table": {"record": "LAYER", "field": "id [\"LAYER\", n] -> layerType", "status": "confirmed"},
    "shape.fill": {"record": "FILL", "field": "layerId, path", "status": "confirmed"},
    "shape.poly": {"record": "POLY", "field": "layerId, path, width", "status": "confirmed"},
    "text.attribute": {"record": "ATTR", "field": "layerId, key, value, x, y", "status": "confirmed"},
    "model3d": {"record": None, "field": None, "status": "unconfirmed",
                "note": "no 3D model record observed in a footprint source; reported unknown"},
}
UNITS = {"length": "mil", "cornerRadius": "as stored in defaultPad.radius (unit unconfirmed)"}


# ---------------- transport ----------------
def adapt(rpc):
    """try_rpc-shaped wrapper for a plain eda_client.rpc. Failures are recorded, never swallowed."""
    def call(op, **kw):
        try:
            return {"ok": True, "result": rpc(op, **kw), "error": None, "timeout": False}
        except SystemExit as exc:
            error = str(exc.code).split("failed: ", 1)[-1]
            return {"ok": False, "result": None, "error": error, "timeout": error.startswith("timeout after")}
        except (TimeoutError, socket.timeout):
            return {"ok": False, "result": None, "error": "client timeout", "timeout": True}
        except Exception as exc:  # noqa: BLE001 - recorded as an error state, never as missing
            return {"ok": False, "result": None, "error": str(exc) or type(exc).__name__, "timeout": False}
    return call


def _caller(rpc, try_rpc):
    return try_rpc if try_rpc is not None else adapt(rpc)


def _geometry_state(reply):
    if reply.get("timeout"):
        return "timeout"
    if not reply.get("ok"):
        return "error"
    return "found" if isinstance(reply.get("result"), dict) else "not_found"


def read_geometry(call, uuid, library):
    """One candidate read: found | not_found | timeout | error."""
    reply = call("call", path=GEOMETRY, args=[uuid, library])
    state = _geometry_state(reply)
    row = {"geometry": state}
    if state in ("timeout", "error"):
        row["error"] = reply.get("error") or state
    return row, (reply["result"] if state == "found" else None)


def candidates_for(binding_library, library=None, project_library=None):
    """Ordered candidates [(source, libraryUuid)]. The project library comes first."""
    if library == LIBRARY_PROJECT or (library and library == project_library):
        return [("project", LIBRARY_PROJECT)]
    if library:
        return [("supplier-library", library)]
    rows = [("project", LIBRARY_PROJECT)]
    if (isinstance(binding_library, str) and binding_library and binding_library != LIBRARY_PROJECT
            and binding_library != project_library):
        rows.append(("supplier-library", binding_library))
    return rows


def resolve_geometry(rpc, try_rpc, uuid, binding_library, library=None, project_library=None, order=None,
                     report_all=True):
    """Resolve one footprint binding. Returns {"candidates", "resolved", "geometry"}.

    Only found and not_found are definite. Any other state of a consulted candidate makes the result
    unresolved; later candidates are still read and reported (report_all) but never used.
    order="binding-first" reads the bound library first (library devices whose binding names their own
    library) and consults the project library only when the bound library reports not_found.
    """
    call = _caller(rpc, try_rpc)
    wanted = candidates_for(binding_library, library, project_library)
    if order == "binding-first":
        wanted = sorted(wanted, key=lambda c: c[0] == "project")
    rows, found, resolved = [], {}, None
    for source, lib in wanted:
        if resolved is not None and not report_all:
            break
        row, geometry = read_geometry(call, uuid, lib)
        rows.append(dict({"source": source, "libraryUuid": lib}, **row))
        found[source] = geometry
        if resolved is None and row["geometry"] == "found":
            resolved = {"source": source, "libraryUuid": lib}
        elif resolved is None and row["geometry"] != "not_found":
            resolved = {"source": "unresolved", "libraryUuid": None,
                        "reason": f"{source} candidate {row['geometry']}, not treated as missing"}
    if resolved is None:
        resolved = {"source": "unresolved", "libraryUuid": None, "reason": "not found in any candidate library"}
    if library and resolved["source"] != "unresolved":
        resolved["reason"] = "library given explicitly"
    geometry = found.get(resolved["source"]) if resolved["source"] != "unresolved" else None
    return {"candidates": rows, "resolved": resolved, "geometry": geometry}


# ---------------- document source ----------------
def _split(line):
    head, body = line.split("||", 1)
    body = body.rstrip("\r")
    if body.endswith("|"):
        body = body[:-1]
    return json.loads(head), (json.loads(body) if body.strip() else None)


def source_documents(text):
    """{uuid or None: {"records": [(head, body)], "bad": n}}, merged across repeated DOCHEADs."""
    docs, current = {}, None
    if not isinstance(text, str):
        return docs
    for line in text.split("\n"):
        if "||" not in line:
            continue
        try:
            head, body = _split(line)
        except ValueError:
            head, body = None, None
        if not isinstance(head, dict):
            docs.setdefault(current, {"records": [], "bad": 0})["bad"] += 1
            continue
        if head.get("type") == "DOCHEAD":
            body = body if isinstance(body, dict) else {}
            current = body.get("uuid") if body.get("docType") in (None, "FOOTPRINT") else ("other", body.get("uuid"))
            docs.setdefault(current, {"records": [], "bad": 0})
            continue
        docs.setdefault(current, {"records": [], "bad": 0})["records"].append((head, body))
    return docs


def _num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _points(contour):
    """Points of one path contour. Raises ValueError on unknown tokens. Returns (points, approximate)."""
    if not isinstance(contour, list) or not contour:
        raise ValueError("empty path")
    if contour[0] == "CIRCLE":
        if len(contour) != 4 or not all(map(_num, contour[1:4])):
            raise ValueError("bad circle")
        cx, cy, r = contour[1:4]
        return [(cx - r, cy - r), (cx + r, cy + r)], False
    points, approximate, i = [], False, 0
    while i < len(contour):
        token = contour[i]
        if token == "L":
            i += 1
            continue
        if token == "ARC":  # "ARC", sweep angle, end x, end y: the bulge is not bounded exactly
            if i + 3 >= len(contour) or not all(map(_num, contour[i + 1:i + 4])):
                raise ValueError("bad arc")
            points.append(tuple(contour[i + 2:i + 4]))
            approximate, i = True, i + 4
            continue
        if isinstance(token, str) or i + 1 >= len(contour) or not (_num(token) and _num(contour[i + 1])):
            raise ValueError("unknown path token " + str(token))
        points.append((token, contour[i + 1]))
        i += 2
    if not points:
        raise ValueError("empty path")
    return points, approximate


def path_bbox(path):
    """([minX, minY, maxX, maxY], approximate) or (None, reason) when the path is unreadable."""
    try:
        contours = path if isinstance(path, list) and path and all(isinstance(p, list) for p in path) else [path]
        points, approximate = [], False
        for contour in contours:
            pts, approx = _points(contour)
            points.extend(pts)
            approximate = approximate or approx
    except (ValueError, TypeError):
        return None, "unreadable path"
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return [min(xs), min(ys), max(xs), max(ys)], approximate


def _layer_table(records):
    table = dict(LAYERS)
    for head, body in records:
        if head.get("type") != "LAYER" or not isinstance(body, dict):
            continue
        try:
            key = json.loads(head["id"]) if isinstance(head.get("id"), str) else head.get("id")
        except ValueError:
            continue
        if isinstance(key, list) and len(key) == 2 and isinstance(key[1], int) and body.get("layerType"):
            table[key[1]] = body["layerType"]
    return table


def _collapse(values):
    """One side -> its value; both sides -> {"top", "bottom"}; no known side -> "unknown"."""
    if not values:
        return "unknown"
    if len(values) == 1:
        return next(iter(values.values()))
    return values


def _side_values(body, suffix, sides):
    return _collapse({side: body.get(side + suffix) if _num(body.get(side + suffix)) else "unknown"
                      for side in sides})


def _source_pad(rid, body, table):
    default = body.get("defaultPad") if isinstance(body.get("defaultPad"), dict) else {}
    special = body.get("specialPad")
    layer = table.get(body.get("layerId"), "unknown")
    pad = {"id": rid, "number": body.get("num") if isinstance(body.get("num"), str) else "unknown", "layer": layer}
    for key, field in (("x", "centerX"), ("y", "centerY"), ("rotation", "padAngle")):
        pad[key] = body.get(field) if _num(body.get(field)) else "unknown"
    pad["special"] = not (special is None or special == [])
    pad["shape"] = default.get("padType") if isinstance(default.get("padType"), str) else "unknown"
    pad["width"] = default.get("width") if _num(default.get("width")) else "unknown"
    pad["height"] = default.get("height") if _num(default.get("height")) else "unknown"
    radius = default.get("radius")
    pad["cornerRadius"] = radius if _num(radius) and not pad["special"] else "unknown"
    sides = PAD_SIDES.get(layer, ())
    pad["mask"] = {"expansion": _side_values(body, "SolderExpansion", sides)}
    pad["paste"] = {"expansion": _side_values(body, "PasteExpansion", sides)}
    return pad


def _known(value):
    if isinstance(value, dict):
        return bool(value) and all(_known(v) for v in value.values())
    return value != "unknown"


def _inside(pad, box):
    return (box is not None and _num(pad.get("x")) and _num(pad.get("y"))
            and box[0] <= pad["x"] <= box[2] and box[1] <= pad["y"] <= box[3])


def parse_source(text, uuid=None):
    """Parse one footprint from its document source. Unrecognised content gives state "unrecognised"."""
    docs = source_documents(text)
    footprints = {k: v for k, v in docs.items() if not isinstance(k, tuple) and v["records"]}
    if uuid is not None and uuid in footprints:
        key = uuid
    elif len(footprints) == 1 and (uuid is None or next(iter(footprints)) is None):
        key = next(iter(footprints))
    else:
        reason = ("no footprint records" if not footprints else
                  "source is for another footprint" if len(footprints) == 1 else "several footprints in source")
        return {"state": "unrecognised", "reason": reason}
    records, bad = footprints[key]["records"], footprints[key]["bad"]
    table = _layer_table(records)
    pads, mask, paste, silk, other, unknown_types = [], [], [], [], [], set()
    for head, body in records:
        kind = head.get("type")
        if kind in IGNORED or body is None:
            continue
        if not isinstance(body, dict):
            bad += 1
            continue
        rid = head.get("id")
        if kind == "PAD":
            pads.append(_source_pad(rid, body, table))
            continue
        if kind not in DRAWINGS:
            unknown_types.add(str(kind))
            continue
        layer = table.get(body.get("layerId"), "unknown")
        item = {"id": rid, "type": kind, "layer": layer, "layerId": body.get("layerId")}
        if kind == "ATTR":
            item.update(key=body.get("key"), value=body.get("value"))
            placed = _num(body.get("x")) and _num(body.get("y"))
            item["bbox"] = [body["x"], body["y"], body["x"], body["y"]] if placed else "unknown"
            if not placed and body.get("x") is None and body.get("y") is None:
                item["placement"] = "not placed"
        else:
            box, approximate = path_bbox(body.get("path"))
            item["bbox"] = box if box else "unknown"
            if box and approximate:
                item["bboxApproximate"] = True
            if _num(body.get("width")) and kind == "POLY":
                item["width"] = body["width"]
        if layer in MASK_LAYERS:
            mask.append(dict(item, side=MASK_LAYERS[layer]))
        elif layer in PASTE_LAYERS:
            paste.append(dict(item, side=PASTE_LAYERS[layer]))
        elif layer in SILK_LAYERS:
            silk.append(dict(item, side=SILK_LAYERS[layer]))
        else:
            other.append(item)
    for group in (mask, paste):
        for item in group:
            box = item["bbox"] if isinstance(item["bbox"], list) else None
            item["coversPads"] = (sorted(p["number"] for p in pads
                                         if item["side"] in PAD_SIDES.get(p["layer"], ()) and _inside(p, box))
                                  if box else "unknown")
    return {"state": "complete" if not bad else "partial", "uuid": key, "pads": pads, "mask": mask,
            "paste": paste, "silk": silk, "other": other, "unrecognisedRecords": sorted(unknown_types),
            "badRecords": bad, "model3d": {"state": "unknown", "reason": FIELD_MAP["model3d"]["note"]}}


# ---------------- geometry + source merge ----------------
def _geometry_pads(geometry):
    rows = geometry.get("pads") if isinstance(geometry, dict) else None
    if not isinstance(rows, list) or not rows:
        return [], "unknown"
    pads, state = [], "complete"
    for p in rows:
        if not isinstance(p, dict):
            state = "partial"
            continue
        number = p.get("padNumber", p.get("number"))
        row = {"number": number if isinstance(number, str) else "unknown", "padId": p.get("padId")}
        for key in ("x", "y", "width", "height", "rotation"):
            row[key] = p.get(key) if _num(p.get(key)) else "unknown"
        layers = p.get("layerIds")
        row["layerIds"] = sorted(layers) if isinstance(layers, list) and all(map(_num, layers)) else "unknown"
        row["shape"] = p.get("shape") if isinstance(p.get("shape"), str) else "unknown"
        if "unknown" in row.values():
            state = "partial"
        pads.append(row)
    return pads, state


def _match(pad, source_pads):
    by_id = [s for s in source_pads if pad.get("padId") is not None and s["id"] == pad["padId"]]
    if len(by_id) == 1:
        return by_id[0], "padId"
    by_number = [s for s in source_pads if s["number"] == pad["number"]]
    if len(by_number) == 1:
        return by_number[0], "number"
    return None, "none"


def _coverage_of(values):
    known = [_known(v) for v in values]
    if not known:
        return "unknown"
    return "complete" if all(known) else "partial" if any(known) else "unknown"


def _worst(*states):
    for state in ("unknown", "partial"):
        if state in states:
            return state
    return "complete"


def describe(geometry, parsed):
    """Merge structured geometry with parsed source layers. Returns (pads, layers, model3d, coverage)."""
    pads, pad_state = _geometry_pads(geometry)
    source_ok = isinstance(parsed, dict) and parsed.get("state") in ("complete", "partial")
    source_pads = parsed["pads"] if source_ok else []
    for pad in pads:
        src, how = _match(pad, source_pads) if source_ok else (None, "none")
        pad["sourceMatch"] = how
        pad["cornerRadius"] = src["cornerRadius"] if src else "unknown"
        pad["mask"] = dict(src["mask"]) if src else {"expansion": "unknown"}
        pad["paste"] = dict(src["paste"]) if src else {"expansion": "unknown"}
        if src and src["special"]:
            pad["shape"] = "unknown"
    if source_ok:
        def section(rows):
            readable = all(isinstance(r["bbox"], list) or r["type"] == "ATTR" for r in rows)
            return "complete" if readable and parsed["state"] == "complete" else "partial"
        layers = {"mask": {"state": section(parsed["mask"]), "openings": parsed["mask"]},
                  "paste": {"state": section(parsed["paste"]), "apertures": parsed["paste"]},
                  "silk": {"state": section(parsed["silk"]), "items": parsed["silk"]},
                  "other": {"state": section(parsed["other"]), "items": parsed["other"]}}
        if parsed["unrecognisedRecords"]:
            layers["other"].update(state="partial", unrecognisedRecords=parsed["unrecognisedRecords"])
    else:
        layers = {k: {"state": "unknown"} for k in ("mask", "paste", "silk", "other")}
    coverage = {"pads": pad_state if not source_ok or len(source_pads) == len(pads) else "partial",
                "cornerRadius": _coverage_of(p["cornerRadius"] for p in pads),
                "maskExpansion": _coverage_of(p["mask"]["expansion"] for p in pads),
                "maskOpenings": layers["mask"]["state"],
                "paste": _worst(_coverage_of(p["paste"]["expansion"] for p in pads), layers["paste"]["state"]),
                "silk": layers["silk"]["state"],
                "model3d": "unknown"}
    model = parsed["model3d"] if source_ok else {"state": "unknown", "reason": "no readable source"}
    return pads, layers, model, coverage


def read_source(call, uuid, library):
    reply = call("call", path=SOURCE, args=[uuid, library])
    if reply.get("timeout"):
        return {"read": "timeout", "libraryUuid": library, "error": reply.get("error")}, None
    if not reply.get("ok"):
        return {"read": "error", "libraryUuid": library, "error": reply.get("error")}, None
    text = reply.get("result")
    if not isinstance(text, str) or not text.strip():
        return {"read": "unavailable", "libraryUuid": library, "reason": "no source returned"}, None
    return {"read": "complete", "libraryUuid": library}, text


def _context(rpc):
    info = rpc("info")
    ctx = info.get("context") if isinstance(info, dict) else None
    if not isinstance(ctx, dict) or not ctx.get("project") or not ctx.get("session"):
        raise ValueError("no current project")
    return ctx


def _component(call, designator):
    reply = call("call", path="sch_PrimitiveComponent.getAll", args=[])
    rows = reply.get("result") if reply.get("ok") else None
    if not isinstance(rows, list):
        raise ValueError("component read failed: " + str(reply.get("error") or "invalid reply"))
    matches = [r for r in rows if isinstance(r, dict) and r.get("Designator") == designator]
    if len(matches) != 1:
        raise ValueError(f"expected exactly one {designator} on the active page, found {len(matches)}")
    fp = matches[0].get("Footprint") if isinstance(matches[0].get("Footprint"), dict) else {}
    if not isinstance(fp.get("uuid"), str) or not fp["uuid"]:
        raise ValueError(f"{designator} has no footprint binding")
    return {"id": matches[0].get("PrimitiveId"), "footprint": {"uuid": fp["uuid"], "libraryUuid": fp.get("libraryUuid")}}


def project_library(call):
    reply = call("call", path=PROJECT_LIBRARY, args=[])
    value = reply.get("result") if reply.get("ok") else None
    return value if isinstance(value, str) and value else None


def inspect(rpc, try_rpc, designator=None, footprint=None, library=None, source=True) -> dict:
    """Resolve one installed footprint (designator on the active page, or UUID) and read its layers."""
    if (designator is None) == (footprint is None):
        raise ValueError("give a designator or a footprint UUID")
    call = _caller(rpc, try_rpc)
    before = _context(rpc)
    component = _component(call, designator) if designator is not None else None
    uuid = component["footprint"]["uuid"] if component else footprint
    binding_library = component["footprint"]["libraryUuid"] if component else None
    project = project_library(call)
    found = resolve_geometry(rpc, call, uuid, binding_library, library, project)
    resolved, parsed = found["resolved"], None
    if not source:
        source_state = {"read": "unavailable", "libraryUuid": None, "reason": "not requested"}
    elif resolved["source"] == "unresolved":
        source_state = {"read": "unavailable", "libraryUuid": None, "reason": "footprint unresolved"}
    else:
        source_state, text = read_source(call, uuid, resolved["libraryUuid"])
        if text is not None:
            parsed = parse_source(text, uuid)
            if parsed["state"] == "unrecognised":
                source_state = dict(source_state, parse="unrecognised", reason=parsed["reason"])
    pads, layers, model, coverage = describe(found["geometry"], parsed)
    if _context(rpc) != before:
        raise ValueError("editor context changed during footprint read")
    # The 3D model binding is not part of the footprint source; it stays unknown without failing the read.
    complete = (resolved["source"] != "unresolved" and source_state["read"] == "complete"
                and all(v == "complete" for k, v in coverage.items() if k != "model3d"))
    return {"designator": designator, "component": component, "footprint": uuid,
            "projectLibraryUuid": project, "candidates": found["candidates"], "resolved": resolved,
            "pads": pads, "layers": layers, "model3d": model, "coverage": coverage, "source": source_state,
            "units": UNITS, "fieldMap": {k: v["status"] for k, v in FIELD_MAP.items()},
            "outcome": "complete" if complete else "incomplete"}


# ---------------- EB-012: clone preview ----------------
CLONE_KEYS = {"original", "clone", "instances", "pads", "maskOpenings", "pasteApertures", "silk", "model3d"}
PAD_EDITS = {"x", "y", "width", "height", "rotation", "cornerRadius", "maskExpansion", "pasteExpansion"}
REFUSED_KEYS = ("updateSource", "updateLibrary", "syncPcb", "updatePcb", "importChanges")
WRITE_REFUSAL = "refused: existing source library entries are never updated and PCB synchronization is never triggered"


def _recording(call, project):
    """Wrap a try_rpc-shaped call and record every library read outside the project library."""
    external = []

    def wrapped(op, **kw):
        args = kw.get("args") or []
        if kw.get("path") in (GEOMETRY, SOURCE) and len(args) > 1 and args[1] not in (LIBRARY_PROJECT, project):
            row = {"call": kw["path"], "libraryUuid": args[1]}
            if row not in external:
                external.append(row)
        return call(op, **kw)
    return wrapped, external


def _pad_value(pad, field):
    if field == "maskExpansion":
        return pad["mask"]["expansion"]
    if field == "pasteExpansion":
        return pad["paste"]["expansion"]
    return pad[field]


def _covers(items, pads, sides):
    out = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("bbox"), list) or len(item["bbox"]) != 4:
            raise ValueError("each opening needs a layer and bbox [minX, minY, maxX, maxY]")
        side = sides.get(item.get("layer"))
        if side is None:
            raise ValueError("unsupported layer for this section: " + str(item.get("layer")))
        out.append(dict(item, side=side, coversPads=sorted(p["number"] for p in pads if _inside(p, item["bbox"]))))
    return out


def _centroid(pads):
    xs = [p["x"] for p in pads if _num(p.get("x"))]
    ys = [p["y"] for p in pads if _num(p.get("y"))]
    if not pads or len(xs) != len(pads) or len(ys) != len(pads):
        return None
    return [sum(xs) / len(xs), sum(ys) / len(ys)]


def _instances(snapshot, uuid):
    rows = []
    for page in (snapshot or {}).get("pages") or []:
        for comp in page.get("components") or []:
            if isinstance(comp, dict) and comp.get("footprint") == uuid:
                rows.append({"page": page.get("id"), "id": comp.get("id"), "ref": comp.get("ref"),
                             "footprintLibrary": comp.get("footprintLibrary")})
    return rows


def clone_preview(rpc, request: dict, snapshot: dict | None = None) -> dict:
    """Read-only preview of a project-local footprint clone and its edits. No writes are possible here.

    request = {"original": {"footprint": UUID, "library": "project"|UUID|null} | {"designator": REF},
               "clone": {"library": "project", "name": NAME}, "instances": [componentId, ...],
               "pads": {NUMBER: {x, y, width, height, rotation, cornerRadius, maskExpansion, pasteExpansion}},
               "maskOpenings"?: [{layer, bbox}], "pasteApertures"?: [{layer, bbox}], "silk"?: [...],
               "model3d"?: {...}}
    Clone creation itself remains a native editor action (Footprint Manager).
    """
    if not isinstance(request, dict) or any(k in request for k in REFUSED_KEYS):
        raise ValueError(WRITE_REFUSAL)
    if set(request) - CLONE_KEYS:
        raise ValueError("unsupported clone request fields: " + ", ".join(sorted(set(request) - CLONE_KEYS)))
    clone = request.get("clone") or {}
    if clone.get("library", LIBRARY_PROJECT) != LIBRARY_PROJECT:
        raise ValueError("clone target must be the project library; " + WRITE_REFUSAL)
    original = request.get("original") or {}
    call = adapt(rpc)
    project = project_library(call)
    recorder, external = _recording(call, project)
    if original.get("designator"):
        read = inspect(rpc, recorder, designator=original["designator"], library=original.get("library"))
    elif original.get("footprint"):
        read = inspect(rpc, recorder, footprint=original["footprint"], library=original.get("library"))
    else:
        raise ValueError("original needs a footprint UUID or a designator")
    reasons = [] if read["outcome"] == "complete" else ["original footprint read incomplete"]
    if read["resolved"]["source"] == "unresolved":
        raise ValueError("original footprint unresolved: " + str(read["resolved"].get("reason")))
    before = read["pads"]
    numbers = [p["number"] for p in before]
    after, replacements = [], []
    edits = request.get("pads") or {}
    if not isinstance(edits, dict):
        raise ValueError("pads must map pad numbers to field changes")
    for number in edits:
        if numbers.count(number) != 1:
            raise ValueError(f"unknown or ambiguous pad number {number}")
        if not isinstance(edits[number], dict) or set(edits[number]) - PAD_EDITS:
            raise ValueError(f"unsupported pad fields for pad {number}")
    for pad in before:
        new = json.loads(json.dumps(pad))
        for field, value in (edits.get(pad["number"]) or {}).items():
            if not _num(value):
                raise ValueError(f"pad {pad['number']} {field} must be a number")
            old = _pad_value(pad, field)
            if field == "maskExpansion":
                new["mask"]["expansion"] = value
            elif field == "pasteExpansion":
                new["paste"]["expansion"] = value
            else:
                new[field] = value
            if old != value:
                replacements.append({"pad": pad["number"], "field": field, "before": old, "after": value})
        after.append(new)
    layers = read["layers"]

    def section(key, listing, request_key, sides):
        known = layers[key].get(listing) if layers[key]["state"] != "unknown" else "unknown"
        if request_key in request:
            return {"before": known, "after": _covers(request[request_key], after, sides), "changed": True}
        return {"before": known, "after": "unchanged", "changed": False}
    mask = {"expansion": [{"pad": a["number"], "before": b["mask"]["expansion"], "after": a["mask"]["expansion"]}
                          for b, a in zip(before, after)],
            "openings": section("mask", "openings", "maskOpenings", MASK_LAYERS)}
    paste = {"expansion": [{"pad": a["number"], "before": b["paste"]["expansion"], "after": a["paste"]["expansion"]}
                           for b, a in zip(before, after)],
             "apertures": section("paste", "apertures", "pasteApertures", PASTE_LAYERS)}
    silk = ({"before": layers["silk"].get("items", "unknown"), "after": request["silk"], "changed": True}
            if "silk" in request else {"before": layers["silk"].get("items", "unknown"), "after": "unchanged",
                                       "changed": False})
    model_before = read["model3d"]
    model_after = request.get("model3d", model_before)
    if model_before.get("state") == "unknown" and "model3d" not in request:
        aligned = "unknown"
    else:
        aligned = _centroid(before) is not None and _centroid(before) == _centroid(after) and model_after == model_before
    for label, value in (("corner radius", [p["cornerRadius"] for p in before]),
                         ("mask", [p["mask"]["expansion"] for p in before])):
        if any(not _known(v) for v in value):
            reasons.append(f"{label} unknown on some pads")
    selected = request.get("instances") or []
    if not isinstance(selected, list) or len(set(selected)) != len(selected):
        raise ValueError("instances must be a list of distinct component IDs")
    if snapshot is None:
        affected = "unknown"
        reasons.append("no project snapshot: affected instances unknown")
    else:
        affected = _instances(snapshot, read["footprint"])
        ids = {row["id"] for row in affected}
        missing = [i for i in selected if i not in ids]
        if missing:
            raise ValueError("selected instances do not use the original footprint: " + ", ".join(missing))
        for row in affected:
            row["selected"] = row["id"] in selected
    return {"original": {"footprint": read["footprint"], "resolved": read["resolved"],
                         "candidates": read["candidates"], "component": read["component"]},
            "clone": {"library": LIBRARY_PROJECT, "name": clone.get("name"), "creation": "native editor action"},
            "replacements": replacements, "affectedInstances": affected, "selectedInstances": selected,
            "pads": [{k: p[k] for k in ("number", "x", "y", "width", "height", "rotation", "layerIds", "shape")}
                     for p in after],
            "cornerRadii": [{"pad": a["number"], "before": b["cornerRadius"], "after": a["cornerRadius"]}
                            for b, a in zip(before, after)],
            "mask": mask, "paste": paste, "silk": silk,
            "model3d": {"before": model_before, "after": model_after, "aligned": aligned},
            "ownership": {"library": LIBRARY_PROJECT, "libraryUuid": project or LIBRARY_PROJECT,
                          "originalSource": read["resolved"]["source"]},
            "externalAccess": external, "writes": [], "coverage": read["coverage"], "units": UNITS,
            "reasons": reasons, "outcome": "incomplete" if reasons else "complete"}


# ---------------- EB-012: guarded footprint-only binding ----------------
BIND_FIELDS = {"ref", "componentId", "expectFootprint", "newFootprint"}


def _footprint_id(value, label):
    if (not isinstance(value, dict) or set(value) != {"uuid", "libraryUuid"}
            or not all(isinstance(value[k], str) and value[k] for k in value)):
        raise ValueError(f"{label} needs uuid and libraryUuid")
    return {"uuid": value["uuid"], "libraryUuid": value["libraryUuid"]}


def check_spec(spec):
    """Validate a footprint-bind spec. Bindings match by component ID; the designator is only a check."""
    if not isinstance(spec, dict) or any(k in spec for k in REFUSED_KEYS):
        raise ValueError(WRITE_REFUSAL)
    if set(spec) - {"bindings", "evidence"}:
        raise ValueError("unsupported footprint-bind fields: " + ", ".join(sorted(set(spec) - {"bindings", "evidence"})))
    rows = spec.get("bindings")
    if not isinstance(rows, list) or not rows:
        raise ValueError("footprint-bind needs at least one binding")
    out, seen = [], set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != BIND_FIELDS:
            raise ValueError("each binding needs exactly ref, componentId, expectFootprint and newFootprint")
        if not isinstance(row["componentId"], str) or not row["componentId"] or not isinstance(row["ref"], str):
            raise ValueError("binding needs a component ID and designator")
        if row["componentId"] in seen:
            raise ValueError("duplicate component ID " + row["componentId"])
        seen.add(row["componentId"])
        old, new = _footprint_id(row["expectFootprint"], "expectFootprint"), _footprint_id(row["newFootprint"], "newFootprint")
        if old == new:
            raise ValueError("binding for " + row["componentId"] + " keeps the same footprint")
        out.append({"ref": row["ref"], "componentId": row["componentId"], "expectFootprint": old, "newFootprint": new})
    return out


def normal_pads(pads):
    """Same normalisation as the extension: number, x, y, width, height, rotation, sorted layerIds."""
    if not isinstance(pads, list) or not pads:
        raise ValueError("missing footprint pads")
    rows = []
    for p in pads:
        p = p if isinstance(p, dict) else {}
        number = p.get("number", p.get("padNumber"))
        row = {"number": number, "x": p.get("x"), "y": p.get("y"), "width": p.get("width"),
               "height": p.get("height"), "rotation": p.get("rotation"),
               "layerIds": sorted(p["layerIds"]) if isinstance(p.get("layerIds"), list) else None}
        if (not isinstance(number, str) or not all(_num(row[k]) for k in ("x", "y", "width", "height", "rotation"))
                or row["layerIds"] is None or not all(map(_num, row["layerIds"]))):
            raise ValueError("incomplete footprint pad")
        rows.append(row)
    return sorted(rows, key=lambda r: (r["number"], r["x"], r["y"]))


def request_from_footprint_bind(args) -> dict:
    from pathlib import Path
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8-sig"))
    return {"bindings": check_spec(spec)}


def prepare_footprint_bind(rpc, request: dict) -> dict:
    """Read target footprint evidence from the project library. Prior evidence in request is ignored."""
    bindings = check_spec({"bindings": request.get("bindings")})
    call = adapt(rpc)
    project = project_library(call)
    targets = {}
    for row in bindings:
        new = row["newFootprint"]
        if new["libraryUuid"] != LIBRARY_PROJECT and (project is None or new["libraryUuid"] != project):
            raise ValueError("refused: target footprint " + new["uuid"] + " is not in the project library; "
                             + WRITE_REFUSAL)
        found = resolve_geometry(rpc, call, new["uuid"], None, library=LIBRARY_PROJECT)
        if found["resolved"]["source"] != "project":
            raise ValueError("refused: target footprint " + new["uuid"] + " not readable from the project library ("
                             + found["candidates"][0]["geometry"] + ")")
        targets[new["uuid"]] = {"libraryUuid": new["libraryUuid"], "pads": normal_pads(found["geometry"].get("pads"))}
    return {"bindings": bindings, "evidence": {"projectLibraryUuid": project, "targets": targets}}


def build_footprint_bind(state: dict, request: dict) -> dict:
    """One component.modify(set={footprint}) per binding. Never a library write, never a PCB call."""
    bindings = check_spec({"bindings": request.get("bindings")})
    targets = ((request.get("evidence") or {}).get("targets")) or {}
    steps, rows = [], []
    for row in bindings:
        cid, new = row["componentId"], row["newFootprint"]
        comp = state["components"].get(cid)
        if not isinstance(comp, dict):
            raise ValueError("unknown component ID " + cid + " on the active page (bindings match by ID)")
        if comp.get("Designator") != row["ref"]:
            raise ValueError(f"stale binding: component {cid} is {comp.get('Designator')}, not {row['ref']}")
        live = comp.get("Footprint") if isinstance(comp.get("Footprint"), dict) else {}
        if {"uuid": live.get("uuid"), "libraryUuid": live.get("libraryUuid")} != row["expectFootprint"]:
            raise ValueError(f"stale binding: footprint of {row['ref']} ({cid}) changed since the spec was written")
        target = targets.get(new["uuid"])
        if not isinstance(target, dict) or target.get("libraryUuid") != new["libraryUuid"]:
            raise ValueError("missing project footprint evidence for " + new["uuid"])
        steps.append({"op": "component.modify", "id": cid, "before": comp, "set": {"footprint": new},
                      "acceptReassignedFootprint": {"libraryUuid": new["libraryUuid"], "pads": target["pads"]}})
        rows.append({"ref": row["ref"], "componentId": cid, "from": row["expectFootprint"], "to": new,
                     "padNumbers": sorted({p["number"] for p in target["pads"]})})
    review = {"bindings": rows, "libraryWrites": [], "pcbSync": "never", "sourceLibraryUpdates": "refused",
              "matching": "component ID",
              "notes": ["EasyEDA may assign a new project footprint ID on binding; it is accepted only in the same "
                        "library with identical normalised pads and reported as reassigned.",
                        "Verify afterwards with footprint-bind-verify (project snapshots, PCB dumps, original sources)."]}
    return {"steps": steps, "expect": {"pins": {}, "groups": [], "unchanged": "all-other"}, "review": review}


def interpret_footprint_bind(plan: dict, rows: list, verification: dict) -> dict:
    bound = []
    for step, row in zip(plan["steps"], rows):
        requested = step["set"]["footprint"]["uuid"]
        reassigned = row.get("reassigned")
        bound.append({"componentId": step["id"], "status": row["status"], "requested": requested,
                      "bound": (reassigned or {}).get("to", requested) if row["status"] == "completed" else None,
                      "reassigned": reassigned})
    statuses = {row["status"] for row in rows}
    verified = isinstance(verification, dict) and verification.get("state") == "verified"
    state = ("bound" if statuses == {"completed"} and verified else "unchanged" if statuses <= {"unattempted"}
             else "partial" if "unattempted" in statuses else "uncertain")
    return {"bindings": bound, "state": state, "pcbSync": "not triggered",
            "next": ["Do not retry automatically.",
                     "Capture a fresh project snapshot and PCB dump, then run footprint-bind-verify.",
                     "Update the PCB only after review; this plan never synchronizes it."]}


# ---------------- EB-012: offline verification ----------------
PIN_FIELDS = ("number", "name", "x", "y", "net", "nc")
MODEL_KEY = ("model", "3d")


def _index(snapshot):
    comps, wires = {}, {}
    for page in (snapshot or {}).get("pages") or []:
        pid = page.get("id")
        for comp in page.get("components") or []:
            if isinstance(comp, dict):
                comps[comp.get("id")] = (pid, comp)
        for wire in page.get("wires") or []:
            if isinstance(wire, dict):
                wires[(pid, wire.get("id"))] = wire
    return comps, wires


def _pins(comp):
    return sorted((tuple(p.get(k) for k in PIN_FIELDS) for p in comp.get("pins") or [] if isinstance(p, dict)),
                  key=json.dumps)


def _digest(text):
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sources(before, after):
    if before is None and after is None:
        return {"state": "not_supplied"}
    if before is None or after is None:
        return {"state": "incomplete", "reason": "supply both original sources"}
    a, b = _digest(before), _digest(after)
    return {"state": "unchanged" if a == b else "changed", "sha256Before": a, "sha256After": b}


def _raw(dump):
    return dump.get("raw") if isinstance(dump, dict) and isinstance(dump.get("raw"), dict) else dump


def _pcb(before, after):
    import diagnostics
    if before is None and after is None:
        return {"state": "not_supplied"}
    if not isinstance(before, dict) or not isinstance(after, dict):
        return {"state": "incomplete", "reason": "supply both PCB dumps"}
    try:
        if "raw" in before and "raw" in after:
            result = diagnostics.compare(before, after)
            gaps = [g for g in result["incomplete"] if g != "teardrops"]
            if result["changed"]:
                state = "changed"
            elif gaps:
                state = "incomplete"
            else:
                state = "unchanged"  # DRC findings alone do not change the dump
            out = {"state": state, "method": "diagnostics.compare", "changed": [list(c) for c in result["changed"]],
                   "incompleteSections": result["incomplete"]}
            if "teardrops" in result["incomplete"]:
                out["note"] = "teardrops unknown (not enumerable)"
            return out
        (a, ca), (b, cb) = diagnostics.sections(before), diagnostics.sections(after)
        gaps = sorted({k for c in (ca, cb) for k, v in c.items() if v["state"] != "complete" and k != "teardrops"})
        ga, gb = diagnostics.geometry(a), diagnostics.geometry(b)
    except (ValueError, KeyError, TypeError) as exc:
        return {"state": "incomplete", "reason": str(exc)}
    changed = sorted((list(k) for k in ga.keys() | gb.keys() if ga.get(k) != gb.get(k)), key=json.dumps)
    state = "changed" if changed else "incomplete" if gaps else "unchanged"
    teardrops = "teardrops unknown (not enumerable)" if any(c["teardrops"]["state"] != "complete" for c in (ca, cb)) else None
    return {"state": state, "method": "geometry", "changed": changed, "incompleteSections": gaps,
            **({"note": teardrops} if teardrops else {})}


def _models(dump):
    rows = {}
    for comp in (_raw(dump) or {}).get("components") or []:
        if isinstance(comp, dict) and comp.get("PrimitiveId"):
            fields = {k: v for k, v in comp.items() if k != "pads" and any(t in k.lower() for t in MODEL_KEY)}
            if fields:
                rows[comp["PrimitiveId"]] = fields
    return rows


def verify_binding(before, after, plan, pcb_before=None, pcb_after=None, sources_before=None,
                   sources_after=None) -> dict:
    """Offline check of a footprint binding from two project snapshots, matched by component ID."""
    steps = {s["id"]: s for s in (plan or {}).get("steps") or []
             if isinstance(s, dict) and s.get("op") == "component.modify" and "footprint" in (s.get("set") or {})}
    if not steps:
        raise ValueError("plan has no footprint binding steps")
    (a, wa), (b, wb) = _index(before), _index(after)
    issues, unknown, reassigned = [], [], []
    for label, snap in (("before", before), ("after", after)):
        if (snap or {}).get("coverage") != "complete":
            unknown.append(f"{label} snapshot coverage not complete")
    if set(a) != set(b):
        issues.append("component IDs differ: added " + ", ".join(sorted(map(str, set(b) - set(a))))
                      + "; removed " + ", ".join(sorted(map(str, set(a) - set(b)))))
    for cid in steps:
        if cid not in a or cid not in b:
            issues.append(f"bound component {cid} missing from a snapshot")
    only_footprint = not issues
    pins_changed, pins_unknown = [], False
    for cid in sorted(set(a) & set(b), key=str):
        (pa, ca), (pb, cb) = a[cid], b[cid]
        skip = {"pins"} | ({"footprint", "footprintLibrary"} if cid in steps else set())
        if pa != pb or {k: v for k, v in ca.items() if k not in skip} != {k: v for k, v in cb.items() if k not in skip}:
            only_footprint = False
            issues.append(f"component {cid} changed outside the footprint binding")
        if cid in steps:
            target = steps[cid]["set"]["footprint"]
            accept = steps[cid].get("acceptReassignedFootprint")
            if cb.get("footprintLibrary") != target["libraryUuid"]:
                only_footprint = False
                issues.append(f"component {cid} footprint library not as planned")
            elif cb.get("footprint") != target["uuid"]:
                if isinstance(accept, dict) and cb.get("footprint") and cb.get("footprint") != ca.get("footprint"):
                    reassigned.append({"componentId": cid, "from": target["uuid"], "to": cb["footprint"]})
                else:
                    only_footprint = False
                    issues.append(f"component {cid} footprint not as planned")
        pa_pins, pb_pins = _pins(ca), _pins(cb)
        if pa_pins != pb_pins:
            pins_changed.append(cid)
        elif any(p[-1] == "unknown" for p in pa_pins + pb_pins):
            pins_unknown = True
    pins = "changed" if pins_changed else "unknown" if pins_unknown else "unchanged"
    wires = "unchanged" if wa == wb else "changed"
    if pins_changed:
        issues.append("pins changed on " + ", ".join(map(str, pins_changed)))
    if wires == "changed":
        issues.append("wires changed")
    sources = _sources(sources_before, sources_after)
    pcb = _pcb(pcb_before, pcb_after)
    if pcb["state"] == "unchanged":
        model = {"state": "unchanged", "basis": "PCB dump unchanged"}
    else:
        ma, mb = _models(pcb_before), _models(pcb_after)
        model = ({"state": "unknown", "reason": "no 3D model fields in the PCB dumps"} if not (ma or mb) else
                 {"state": "unchanged" if ma == mb else "changed", "basis": "PCB component model fields"})
    states = [sources["state"], pcb["state"], model["state"], pins, wires]
    if not only_footprint or "changed" in states:
        outcome = "failed"
    elif unknown or any(s != "unchanged" for s in states):
        outcome = "incomplete"
    else:
        outcome = "verified"
    return {"outcome": outcome,
            "schematic": {"onlyFootprintChanged": only_footprint, "pins": pins, "wires": wires,
                          "reassigned": reassigned},
            "originalSources": sources, "pcb": pcb, "model3d": model, "issues": issues, "unknown": unknown}
