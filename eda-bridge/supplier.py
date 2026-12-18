"""Supplier-attribute ERC explanations (EB-013). Wave-1 stub: findings pass through unchanged."""


def annotate(result: dict, snapshot: dict | None = None, listings: dict | None = None) -> dict:
    return result


def listings_live(rpc, ids: list[str]) -> dict:
    return {i: "unknown" for i in ids}
