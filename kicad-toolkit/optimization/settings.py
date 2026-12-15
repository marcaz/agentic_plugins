"""Normalize trusted limits separately from proposed edits."""
import math
from core import require


def settings(options):
    require(isinstance(options, dict), "Constraints must be an object")
    unknown = options.keys() - {"nets","protected_nets","movable","layers","objective",
                                "strategy","reroute_nets","repair_radius_mm","per_net","differential_pairs",
                                "beam_width","max_seconds","workers","max_expansions","max_expansions_per_gap",
                                "max_candidates","max_rounds","max_added_length_mm","max_added_vias"}
    require(not unknown, f"Unknown constraints {sorted(unknown)}")
    limits = {"max_candidates": 3, "max_added_length_mm": 25, "max_added_vias": 2,
              "protected_nets": [], "movable": [], "strategy":"dense", "reroute_nets":[],
              "repair_radius_mm":5, "workers":1, "beam_width":1, "max_expansions":100000,
              "max_seconds":0, **options}
    require(type(limits["max_candidates"]) is int and 1 <= limits["max_candidates"] <= 100,
            "Choose 1 to 100 candidates")
    rounds = limits.get("max_rounds", 1)
    require(type(rounds) is int and 1 <= rounds <= 32, "Choose 1 to 32 rounds")
    require(limits.get("objective") in (None,"opens","violations","vias","length","tracks"),
            "Unknown objective")
    length = limits["max_added_length_mm"]
    require(type(length) in (float,int) and math.isfinite(length) and length >= 0,
            "Expected a nonnegative length budget")
    require(type(limits["max_added_vias"]) is int and limits["max_added_vias"] >= 0,
            "Expected a nonnegative via count")
    if "layers" in limits:
        require(isinstance(limits["layers"],list) and limits["layers"]
                and all(type(n) is int for n in limits["layers"]), "Expected copper layer IDs")
    for key in ("nets", "protected_nets", "movable", "reroute_nets"):
        if key in limits:
            require(isinstance(limits[key],list) and all(isinstance(n,str) and n.strip() for n in limits[key]),
                    f"Expected a list of exact names for {key}")
    require("nets" not in limits or limits["nets"], "Empty net selection")
    require(not set(limits.get("nets", [])) & set(limits["protected_nets"]), "Protected net requested")
    require(not set(limits["reroute_nets"]) & set(limits["protected_nets"]), "Protected reroute net")
    require(limits["strategy"] in ("classic","dense","reroute"), "Invalid routing strategy")
    for key, maximum in (("workers",4),("beam_width",8),("max_expansions",250000)):
        require(type(limits[key]) is int and 1 <= limits[key] <= maximum,
                f"Choose 1 to {maximum} for {key}")
    for key in ("repair_radius_mm","max_seconds"):
        value = limits[key]
        require(type(value) in (float,int) and math.isfinite(value) and value >= 0, f"Invalid {key}")
    require(limits["repair_radius_mm"] > 0, "Repair radius must be positive")
    local = limits.get("max_expansions_per_gap", 5000)
    require(type(local) is int and 6 <= local <= 250000, "Invalid per-gap expansion budget")
    if "per_net" in limits or "differential_pairs" in limits:
        from electrical import check_settings
        check_settings(limits)
    return limits
