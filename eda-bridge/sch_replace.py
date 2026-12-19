"""Device replacement preview and guarded attribute/footprint plan (EB-001).

EasyEDA Pro 4.1.128 has no API that swaps the device reference of a placed component, and the symbol/footprint
switch of `sch_PrimitiveComponent.modify` is "ADD since EDA v5" and only selects another binding of the SAME
device. So a replacement here keeps the placed symbol, sub-part and device reference, and changes only the
active order attributes (manufacturer, part number, supplier, supplier part number, name), plus the footprint
binding when `adopt` is chosen (verified by readback; on 4.1 it may be a no-op). The plan says so in `limits`.

Request: {designator, libraryUuid, deviceUuid, symbol: "keep", footprint: "keep"|"adopt",
          pinMap: {pins: [{old, new, accept}]}|null, installedPcb: {component, pads}|null}
`prepare` adds `evidence = {device, symbol, footprint}` read live from the library (read-only calls).
"""
import json
import math
import re

import sheet_edit
from workflow import read

REQUEST_KEYS = ("designator", "libraryUuid", "deviceUuid", "symbol", "footprint", "pinMap", "installedPcb")
TARGET_FIELDS = (("manufacturer", "manufacturer"), ("manufacturerId", "manufacturerId"),
                 ("supplier", "supplier"), ("supplierId", "supplierId"))
QUARTERS = (0, 90, 180, 270)
LIMITS = [
    "No EasyEDA Pro 4.1 API swaps the device reference of a placed component: the device reference, symbol and "
    "sub-part are retained and only the order attributes change.",
    "The footprint switch of sch_PrimitiveComponent.modify is 'ADD since EDA v5' and selects another footprint "
    "bound to the same device; on 4.1.128 it may be ignored. Readback decides; nothing is assumed.",
    "PCB placement is not changed and no PCB sync is run; update the PCB from the schematic yourself after review.",
]


def _text(v):
    return isinstance(v, str) and bool(v.strip())


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _natural(value):
    return [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in re.split(r"(\d+)", str(value)) if p]


def _ident(row):
    row = row if isinstance(row, dict) else {}
    return {"uuid": row.get("uuid"), "libraryUuid": row.get("libraryUuid")}


# ---------------- request ----------------
def _pin_map(value):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"pins"} or not isinstance(value["pins"], list):
        raise ValueError("pin map must be {\"pins\": [{\"old\", \"new\", \"accept\"}, ...]}")
    pins = []
    for entry in value["pins"]:
        if (not isinstance(entry, dict) or set(entry) != {"old", "new", "accept"} or not _text(entry["old"])
                or not _text(entry["new"]) or not isinstance(entry["accept"], bool)):
            raise ValueError("each pin map entry needs old, new (pin numbers) and accept (true/false)")
        pins.append({"old": entry["old"], "new": entry["new"], "accept": entry["accept"]})
    return {"pins": pins}


def _installed(value):
    if value is None:
        return None
    if not isinstance(value, dict) or not {"component", "pads"} <= set(value) <= {"component", "pads", "reason"}:
        raise ValueError("installedPcb must be {component, pads[, reason]} or null")
    if not (value["component"] is None or isinstance(value["component"], dict)) or not isinstance(value["pads"], list):
        raise ValueError("installedPcb must be {component, pads[, reason]} or null")
    return json.loads(json.dumps(value))


def _request(request, evidence=True):
    if not isinstance(request, dict) or not set(REQUEST_KEYS) <= set(request) <= set(REQUEST_KEYS) | {"evidence"}:
        raise ValueError("device replacement request needs exactly: " + ", ".join(REQUEST_KEYS))
    for k in ("designator", "libraryUuid", "deviceUuid", "symbol", "footprint"):
        if not _text(request[k]):
            raise ValueError("device replacement request needs " + k)
    out = {k: request[k] for k in ("designator", "libraryUuid", "deviceUuid", "symbol", "footprint")}
    out["pinMap"] = _pin_map(request["pinMap"])
    out["installedPcb"] = _installed(request["installedPcb"])
    if evidence:
        out["evidence"] = request.get("evidence")
    return out


def installed_from_dump(dump, designator):
    """{component, pads[, reason]} for one designator from a dump-pcb / pcb-read dump (offline)."""
    rows = dump.get("components") if isinstance(dump, dict) else None
    state = (((dump or {}).get("coverage") or {}).get("components") or {}).get("state") if isinstance(dump, dict) else None
    if not isinstance(rows, list):
        return {"component": None, "pads": [], "reason": "PCB dump has no component section"}
    found = [c for c in rows if isinstance(c, dict) and (c.get("Designator") or c.get("designator")) == designator]
    if len(found) != 1:
        why = "component absent from the PCB dump" if not found else "designator not unique in the PCB dump"
        if not found and state != "complete":
            why += f" (component coverage {state or 'unknown'})"
        return {"component": None, "pads": [], "reason": why}
    c = found[0]
    pick = lambda row, *names: next((row[n] for n in names if n in row), None)
    component = {"designator": designator, "x": pick(c, "X", "x"), "y": pick(c, "Y", "y"),
                 "rotation": pick(c, "Rotation", "rotation"), "layer": pick(c, "Layer", "layer")}
    pads = [{"number": pick(p, "PadNumber", "padNumber", "number"), "x": pick(p, "X", "x"), "y": pick(p, "Y", "y")}
            for p in (c.get("pads") if isinstance(c.get("pads"), list) else []) if isinstance(p, dict)]
    result = {"component": component, "pads": pads}
    if not isinstance(c.get("pads"), list):
        result["reason"] = "PCB dump has no pads for the component"
    return result


def request_from_device_replace(args) -> dict:
    pin_map = json.loads(sheet_edit.read_text(args.pin_map)) if args.pin_map else None
    installed = installed_from_dump(read(args.pcb_dump), args.designator) if args.pcb_dump else None
    return _request({"designator": args.designator, "libraryUuid": args.library_uuid, "deviceUuid": args.device_uuid,
                     "symbol": args.symbol, "footprint": args.footprint, "pinMap": pin_map, "installedPcb": installed},
                    evidence=False)


# ---------------- live library evidence (read-only) ----------------
def _call(rpc, path, args):
    try:
        return {"ok": True, "value": rpc("call", path=path, args=args)}
    except (SystemExit, Exception) as exc:  # eda_client.rpc exits on an error reply
        detail = exc.code if isinstance(exc, SystemExit) else exc
        return {"ok": False, "error": f"{path} failed: {detail}"}


def _binding(item, kind):
    assoc = item.get("association") if isinstance(item.get("association"), dict) else {}
    rows = assoc.get(kind + "s")
    if isinstance(rows, list) and rows:
        primary = [r for r in rows if isinstance(r, dict) and r.get("isPrimary") is True]
        if len(primary) == 1:
            return _ident(primary[0])
    return _ident(assoc.get(kind)) if isinstance(assoc.get(kind), dict) else {"uuid": None, "libraryUuid": None}


def prepare_device_replace(rpc, request: dict) -> dict:
    """Re-read library evidence every time (never trusts evidence in the request), so regeneration compares."""
    req = _request(request, evidence=False)
    evidence = {"device": {"state": "missing"}, "symbol": {"state": "missing"}, "footprint": {"state": "missing"}}
    got = _call(rpc, "lib_Device.get", [req["deviceUuid"], req["libraryUuid"]])
    item = got.get("value")
    if not got["ok"]:
        evidence["device"] = {"state": "error", "error": got["error"]}
    elif isinstance(item, dict):
        props = item.get("property") if isinstance(item.get("property"), dict) else {}
        evidence["device"] = {"state": "found", "uuid": item.get("uuid"), "libraryUuid": item.get("libraryUuid"),
                              "name": item.get("name"), "subPartNames": item.get("subPartNames"),
                              "property": {k: props.get(k) for k, _ in TARGET_FIELDS},
                              "symbol": _binding(item, "symbol"), "footprint": _binding(item, "footprint")}
    device = evidence["device"]
    if device["state"] == "found" and _text(device["symbol"]["uuid"]) and _text(device["symbol"]["libraryUuid"]):
        names = device["subPartNames"] if isinstance(device["subPartNames"], list) else None
        units, symbol = {}, {"state": "found", **device["symbol"]}
        for unit in (names or [""]) if names is not None else []:
            args = [device["symbol"]["uuid"], device["symbol"]["libraryUuid"]] + ([unit] if unit else [])
            geo = _call(rpc, "lib_Symbol.getGeometry", args)
            if not geo["ok"] or not isinstance(geo["value"], dict) or not isinstance(geo["value"].get("pins"), list):
                symbol = {"state": "error", "error": geo.get("error") or f"no symbol geometry for unit '{unit}'"}
                break
            units[unit] = {"uuid": geo["value"].get("uuid"), "subPartName": geo["value"].get("subPartName", unit),
                           "pins": [{k: p.get(k) for k in ("pinNumber", "pinName", "x", "y")}
                                    for p in geo["value"]["pins"] if isinstance(p, dict)]}
        if names is None:
            symbol = {"state": "error", "error": "device subPartNames unreadable"}
        if symbol["state"] == "found":
            symbol["units"] = units
        evidence["symbol"] = symbol
    if device["state"] == "found" and _text(device["footprint"]["uuid"]) and _text(device["footprint"]["libraryUuid"]):
        fp = device["footprint"]
        geo = _call(rpc, "lib_Footprint.getGeometry", [fp["uuid"], fp["libraryUuid"]])
        if not geo["ok"] or not isinstance(geo["value"], dict) or not isinstance(geo["value"].get("pads"), list):
            evidence["footprint"] = {"state": "error", "error": geo.get("error") or "no footprint geometry"}
        else:
            evidence["footprint"] = {"state": "found", **fp, "pads": [
                {"number": p.get("padNumber"), **{k: p.get(k) for k in ("x", "y", "rotation", "width", "height")},
                 "layerIds": p.get("layerIds")} for p in geo["value"]["pads"] if isinstance(p, dict)]}
    return dict(req, evidence=evidence)


# ---------------- pad displacement ----------------
def _rotate(x, y, quarter):
    return {0: (x, y), 90: (-y, x), 180: (-x, -y), 270: (y, -x)}[quarter]


def _centroids(rows):
    by = {}
    for number, x, y in rows:
        by.setdefault(number, []).append((x, y))
    return {n: (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)) for n, pts in by.items()}


def pad_displacement(installed, target_pads):
    """Same-numbered pad displacement of the target footprint against the installed PCB footprint at 0/90/180/270.

    Installed pads are taken into component-local coordinates: rotate(pad - component, -rotation), X mirrored for
    the bottom layer. The target footprint is rotated by each quarter turn. Unknown when PCB data is missing."""
    def unknown(reason):
        return {"status": "unknown", "reason": reason}
    if installed is None:
        return unknown("no PCB data supplied (use --pcb-dump with a pcb-read or dump-pcb dump)")
    comp = installed.get("component")
    if not isinstance(comp, dict):
        return unknown(installed.get("reason") or "component absent from the PCB data")
    if not all(_num(comp.get(k)) for k in ("x", "y", "rotation")):
        return unknown("installed component lacks placement coordinates")
    pads = installed.get("pads") or []
    if not pads or any(not _text(p.get("number")) or not (_num(p.get("x")) and _num(p.get("y"))) for p in pads):
        return unknown("an installed pad lacks a number or coordinates")
    if not target_pads or any(not _text(p.get("number")) or not (_num(p.get("x")) and _num(p.get("y")))
                              for p in target_pads):
        return unknown("a target footprint pad lacks a number or coordinates")
    angle = math.radians(-comp["rotation"])
    cos, sin = math.cos(angle), math.sin(angle)
    bottom = comp.get("layer") == 2
    local = []
    for p in pads:
        dx, dy = p["x"] - comp["x"], p["y"] - comp["y"]
        x, y = dx * cos - dy * sin, dx * sin + dy * cos
        local.append((p["number"], -x if bottom else x, y))
    old = _centroids(local)
    new = _centroids([(p["number"], p["x"], p["y"]) for p in target_pads])
    common = sorted(set(old) & set(new), key=_natural)
    if not common:
        return unknown("no same-numbered pads between the installed and target footprints")
    rotations = {}
    for q in QUARTERS:
        rows = []
        for n in common:
            tx, ty = _rotate(*new[n], q)
            dx, dy = round(tx - old[n][0], 6), round(ty - old[n][1], 6)
            rows.append({"number": n, "dx": dx, "dy": dy, "distance": round(math.hypot(dx, dy), 6)})
        rotations[str(q)] = {"pads": rows, "maxDistance": max(r["distance"] for r in rows),
                             "meanDistance": round(sum(r["distance"] for r in rows) / len(rows), 6)}
    best = min(QUARTERS, key=lambda q: (rotations[str(q)]["maxDistance"], q))
    return {"status": "known", "rotations": rotations, "best": best, "layer": "bottom" if bottom else "top",
            "missingInTarget": sorted(set(old) - set(new), key=_natural),
            "extraInTarget": sorted(set(new) - set(old), key=_natural),
            "note": "PCB and library coordinates compared as read (both in the editor's PCB units); pads sharing a "
                    "number are compared by centroid; axis conventions are not verified live"}


# ---------------- planner ----------------
def _pins(state, comp_id, ref, target):
    rows = state["pinRows"].get(comp_id)
    if not isinstance(rows, list) or any(not isinstance(r, dict) or not _text(r.get("PinNumber")) for r in rows):
        raise ValueError("installed pin rows unreadable for " + ref)
    old = {r["PinNumber"]: r for r in rows}
    new = {p.get("pinNumber"): p for p in target if _text(p.get("pinNumber"))}
    if len(old) != len(rows) or len(new) != len(target):
        raise ValueError("duplicate or unnumbered pins; refusing the replacement")
    out = []
    for n in sorted(set(old) | set(new), key=_natural):
        o, t = old.get(n), new.get(n)
        status = ("missing-in-target" if t is None else "extra-in-target" if o is None
                  else "match" if o.get("PinName") == t.get("pinName") else "renamed")
        net = state["pins"].get(sheet_pin_key(ref, n), "unknown") if o is not None else None
        out.append({"number": n, "oldName": o.get("PinName") if o else None, "newName": t.get("pinName") if t else None,
                    "x": o.get("X") if o else None, "y": o.get("Y") if o else None, "net": net,
                    "status": status, "mapped": False})
    return out


def sheet_pin_key(ref, number):
    return json.dumps([ref, number], ensure_ascii=False, separators=(",", ":"))


def build_device_replace(state: dict, request: dict) -> dict:
    r = _request(request)
    if r["symbol"] != "keep":
        raise ValueError("only --symbol keep is supported: no API replaces the placed symbol or device reference")
    if r["footprint"] not in ("keep", "adopt"):
        raise ValueError("footprint choice must be keep or adopt")
    found = [(cid, c) for cid, c in sorted(state["components"].items())
             if isinstance(c, dict) and c.get("ComponentType") == "part" and c.get("Designator") == r["designator"]]
    if not found:
        raise ValueError("designator not found on the active schematic page")
    if len(found) > 1:
        raise ValueError("designator not unique on this page; multi-unit replacement is not supported")
    cid, comp = found[0]
    ev = r["evidence"] if isinstance(r["evidence"], dict) else {}
    for part in ("device", "symbol", "footprint"):
        item = ev.get(part) if isinstance(ev.get(part), dict) else {}
        if item.get("state") != "found":
            raise ValueError(f"missing evidence: target {part} ({item.get('error') or item.get('state') or 'not read'})")
    device, symbol, footprint = ev["device"], ev["symbol"], ev["footprint"]
    if (device.get("uuid"), device.get("libraryUuid")) != (r["deviceUuid"], r["libraryUuid"]):
        raise ValueError("library returned a different device")
    values = {name: device["property"].get(key) for name, key in TARGET_FIELDS}
    values["name"] = device.get("name")
    lacking = sorted(k for k, v in values.items() if not _text(v))
    if lacking:
        raise ValueError("target device lacks " + ", ".join(lacking))

    unit = comp.get("SubPartName") or ""
    names = device.get("subPartNames") or []
    if names and unit not in names:
        raise ValueError(f"retained sub-part '{unit}' does not exist in the target device")
    units = symbol.get("units") or {}
    geometry = units.get(unit) if names else (units.get("") or (next(iter(units.values())) if len(units) == 1 else None))
    if not isinstance(geometry, dict):
        raise ValueError("missing evidence: target symbol pins for sub-part '" + unit + "'")
    pins = _pins(state, cid, r["designator"], geometry.get("pins") or [])

    entries = (r["pinMap"] or {}).get("pins", [])
    renumbered = [f"{e['old']}->{e['new']}" for e in entries if e["old"] != e["new"]]
    if renumbered:
        raise ValueError("pin renumbering not supported: " + ", ".join(renumbered))
    accepted = {e["old"] for e in entries if e["accept"]}
    for p in pins:
        p["mapped"] = p["status"] == "match" or p["number"] in accepted
    unmapped = [f"{p['number']} ({p['status']})" for p in pins if not p["mapped"]]
    if unmapped:
        raise ValueError("incompatible pins need an explicit pin map entry with accept true: " + ", ".join(unmapped))

    change = dict(values)
    target_fp = {"uuid": footprint.get("uuid"), "libraryUuid": footprint.get("libraryUuid")}
    if r["footprint"] == "adopt":
        change["footprint"] = target_fp
    current = {"manufacturer": comp.get("Manufacturer"), "manufacturerId": comp.get("ManufacturerId"),
               "supplier": comp.get("Supplier"), "supplierId": comp.get("SupplierId"), "name": comp.get("Name"),
               "footprint": _ident(comp.get("Footprint"))}
    if all(current[k] == v for k, v in change.items()):
        raise ValueError("nothing to change: the component already carries the target attributes")

    old_device = {**_ident(comp.get("Component")), "name": (comp.get("Component") or {}).get("name")}
    new_device = {"uuid": device["uuid"], "libraryUuid": device["libraryUuid"], "name": device["name"]}
    review = {
        "designator": r["designator"], "componentId": cid,
        "old": {"device": old_device, "manufacturer": comp.get("Manufacturer"), "orderCode": comp.get("ManufacturerId"),
                "supplier": comp.get("Supplier"), "supplierId": comp.get("SupplierId"),
                "footprint": _ident(comp.get("Footprint")), "symbol": _ident(comp.get("Symbol")), "subPart": unit},
        "new": {"device": new_device, "manufacturer": values["manufacturer"], "orderCode": values["manufacturerId"],
                "supplier": values["supplier"], "supplierId": values["supplierId"], "footprint": target_fp,
                "symbol": {"uuid": symbol.get("uuid"), "libraryUuid": symbol.get("libraryUuid")}, "subPartNames": names},
        "retained": {"symbol": _ident(comp.get("Symbol")), "subPart": unit, "designator": comp.get("Designator"),
                     "uniqueId": comp.get("UniqueId"), "x": comp.get("X"), "y": comp.get("Y"),
                     "rotation": comp.get("Rotation"), "mirror": comp.get("Mirror"), "bom": comp.get("AddIntoBom"),
                     "pcb": comp.get("AddIntoPcb"), "deviceReference": _ident(comp.get("Component"))},
        "active": {"orderCode": values["manufacturerId"], "supplierId": values["supplierId"]},
        "alternate": {"device": new_device, "linked": False},
        "choices": {"symbol": "keep", "footprint": r["footprint"]},
        "pins": pins,
        "padDisplacement": pad_displacement(r["installedPcb"], footprint.get("pads") or []),
        "expectedErc": ([{"rule": "ATTRMATCHCODE", "inferred": True,
                          "why": "device reference retained while order code changes"}]
                        if old_device["uuid"] != new_device["uuid"] else []),
        "fields": {"orderCode": "manufacturer part number (ManufacturerId)",
                   "supplierId": "supplier part number (the LCSC code when the supplier is LCSC)"},
        "footprintAfter": target_fp if r["footprint"] == "adopt" else _ident(comp.get("Footprint")),
        "notCaptured": [f for f in sheet_edit.PRESERVED if f not in comp],
        "limits": LIMITS,
    }
    step = {"op": "component.modify", "id": cid, "before": comp, "set": change}
    return {"steps": [step], "expect": {"pins": {}, "groups": [], "unchanged": "all-other"}, "review": review}


# ---------------- result ----------------
def interpret_device_replace(plan: dict, rows: list, verification: dict) -> dict:
    review = plan.get("review") or {}
    row = rows[0] if rows else {}
    status = row.get("status", "unattempted")
    verdict = verification.get("state", "unknown") if isinstance(verification, dict) else "unknown"
    issues = [str(i) for i in (verification.get("issues") or [])] if isinstance(verification, dict) else []
    choice = (review.get("choices") or {}).get("footprint")
    if status == "unattempted":
        state = "unchanged"
    elif status == "completed" and verdict == "verified":
        state = "attributes_replaced"
    else:
        state = "uncertain"

    def readback(hit):
        if status == "unattempted":
            return "unchanged"
        if any(hit(i) for i in issues):
            return "changed"
        return "verified" if verdict == "verified" else "unknown"
    footprint = readback(lambda i: "footprint" in i)
    if choice == "adopt":
        footprint = ("reassigned" if row.get("reassigned") else "switched" if footprint == "verified"
                     else "not_switched" if footprint == "changed" else footprint)
    elif footprint == "verified":
        footprint = "kept"
    result = {"state": state, "componentId": review.get("componentId"), "designator": review.get("designator"),
              "readback": {"device": readback(lambda i: "component" in i and "footprint" not in i),
                           "deviceReference": "retained" if verdict == "verified" else "unknown",
                           "footprint": footprint,
                           "netlist": readback(lambda i: any(w in i for w in (
                               "connectivity", "pin set", "pin expectation", "pin group", "pinRows")))},
              "verification": verdict, "limits": review.get("limits") or LIMITS}
    if "reassigned" in row:
        result["reassigned"] = row["reassigned"]
    if state != "attributes_replaced":
        result["recovery"] = (["Nothing was written. Preview a new plan from fresh state if still wanted."]
                              if state == "unchanged" else
                              ["Do not retry automatically.",
                               "Read back with schematic-snapshot and project-diff against the reviewed baseline.",
                               "Check the component attributes and footprint in the editor; restore from the recovery "
                               "ZIP if they differ from the plan review."])
    return result
