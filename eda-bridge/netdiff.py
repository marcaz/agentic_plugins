"""Netlist-level project diff (EB-009). Wave-1 stub: never raises, never claims coverage."""


def compare(before_snap: dict, after_snap: dict, before_netlist: str | None, after_netlist: str | None) -> dict:
    if before_netlist is None and after_netlist is None:
        return {"coverage": "not_supplied", "components": "unknown",
                "netRules": {"coverage": "not_supplied", "changed": "unknown", "lost": "unknown"}, "issues": []}
    return {"coverage": "not_implemented", "components": "unknown",
            "netRules": {"coverage": "not_implemented", "changed": "unknown", "lost": "unknown"},
            "issues": ["netdiff not implemented"]}
