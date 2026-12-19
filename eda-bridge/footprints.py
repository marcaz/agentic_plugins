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


# ---------------- EB-012 (clone preview, binding) ----------------
def clone_preview(rpc, request: dict, snapshot: dict | None = None) -> dict:
    raise NotImplementedError("footprints.clone_preview")


def verify_binding(before, after, plan, pcb_before=None, pcb_after=None, sources_before=None,
                   sources_after=None) -> dict:
    raise NotImplementedError("footprints.verify_binding")


def request_from_footprint_bind(args) -> dict:
    raise NotImplementedError("footprints.request_from_footprint_bind")


def prepare_footprint_bind(rpc, request: dict) -> dict:
    raise NotImplementedError("footprints.prepare_footprint_bind")


def build_footprint_bind(state: dict, request: dict) -> dict:
    raise NotImplementedError("footprints.build_footprint_bind")


def interpret_footprint_bind(plan: dict, rows: list, verification: dict) -> dict:
    raise NotImplementedError("footprints.interpret_footprint_bind")
