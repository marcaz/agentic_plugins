"""Schematic pin reads with No Connect state (EB-003).

Nets come from the exported schematic netlist (as before). No Connect state comes from the pin rows of the
component on the active page (`sch_PrimitiveComponent.getAll` + `getAllPinsByPrimitiveId`). A pin whose state
cannot be read is reported as the literal "unknown", never "" or false. The No Connect flag ID is the pin
primitive ID (EasyEDA stores the flag as a pin property).
"""
import workflow


def _unknown(pins, why):
    for pin in pins:
        pin.update(nc="unknown", ncFlagId=None, state="unknown")
    return {"nets": "complete", "nc": "unknown", "reason": why}


def _state(net, nc):
    if nc is True:
        return "flagged"
    if isinstance(net, str) and net:
        return "connected"
    if net == "" and nc is False:
        return "floating"
    return "unknown"


def _read_rows(rpc, designator):
    """(componentId, pin rows) of the one part with this designator on the active page."""
    parts = rpc("call", path="sch_PrimitiveComponent.getAll", args=[], timeout=120)
    if not isinstance(parts, list):
        raise ValueError("component list unavailable")
    matches = [c for c in parts if isinstance(c, dict) and c.get("ComponentType", "part") == "part"
               and c.get("Designator") == designator]
    if not matches:
        raise LookupError(f"{designator} is not on the active page")
    if len(matches) > 1:
        raise LookupError(f"{designator} matches {len(matches)} parts on the active page")
    component = matches[0].get("PrimitiveId")
    if not isinstance(component, str) or not component:
        raise ValueError("component has no primitive ID")
    rows = rpc("call", path="sch_PrimitiveComponent.getAllPinsByPrimitiveId", args=[component], timeout=120)
    if not isinstance(rows, list):
        raise ValueError("pin rows unavailable")
    return component, rows


def pins(rpc, designator) -> dict:
    result = workflow.schematic_pins(rpc, designator)
    context = result["context"]
    rows = [dict(pin) for pin in result["pins"]]
    output = {"context": context, "designator": designator, "componentId": None, "coverage": None, "pins": rows}
    try:
        component, native = _read_rows(rpc, designator)
        if workflow.schematic_context(rpc("info")) != context:
            raise ValueError("schematic or session changed during the No Connect read")
    except LookupError as exc:
        output["coverage"] = _unknown(rows, str(exc))
        return output
    except (SystemExit, Exception) as exc:  # eda_client.rpc exits on a failed read
        detail = exc.code if isinstance(exc, SystemExit) else exc
        output["coverage"] = _unknown(rows, "No Connect read failed: " + (str(detail) or type(exc).__name__))
        return output
    output["componentId"] = component
    unknown = []
    for pin in rows:
        found = [r for r in native if isinstance(r, dict) and r.get("PinNumber") is not None
                 and str(r.get("PinNumber")) == str(pin["number"])]
        nc = found[0].get("NoConnected") if len(found) == 1 else None
        if not isinstance(nc, bool):
            nc = "unknown"
            unknown.append(str(pin["number"]))
        flag = found[0].get("PrimitiveId") if nc is True else None
        pin.update(nc=nc, ncFlagId=flag if isinstance(flag, str) and flag else None, state=_state(pin["net"], nc))
    if unknown:
        output["coverage"] = {"nets": "complete", "nc": "partial",
                              "reason": "No Connect state unreadable for pins " + ", ".join(unknown)}
    else:
        output["coverage"] = {"nets": "complete", "nc": "complete"}
    return output
