"""Schematic pin reads with No Connect state (EB-003). Wave-1 stub: legacy pass-through."""


def pins(rpc, designator) -> dict:
    import workflow
    return workflow.schematic_pins(rpc, designator)
