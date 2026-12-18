"""PCB netlist, sync and copper verification (EB-007, EB-008). Wave-1 stub: fail closed."""


def netlist_read(rpc, try_rpc, pcb: str | None = None, timeout: float = 60, fmt: str = "EasyEDA") -> dict:
    raise NotImplementedError("pcb_inspect.netlist_read")


def sync_status(schematic_netlist: str | None, pcb_read: dict, dump: dict | None = None) -> dict:
    raise NotImplementedError("pcb_inspect.sync_status")


def classify_regions(regions: list, drc_findings: list, historical: dict | None = None) -> list:
    return [{"id": r.get("primitiveId") or r.get("PrimitiveId"), "class": "unknown", "evidence": "none"}
            for r in regions]


def copper_verification(raw: dict | None, drc: dict) -> dict:
    return {"overall": "incomplete", "drcOutcome": drc.get("outcome"),
            "teardrops": {"state": "unknown", "manualInspection": "pending"},
            "regions": {"state": "unknown"}, "reasons": ["teardrop coverage unknown"]}
