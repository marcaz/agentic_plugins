"""Guarded wire split and branch reroute (EB-010). Wave-1 stub."""


def request_from_wire_split(args) -> dict:
    raise NotImplementedError("wire_split.request_from_wire_split")


def prepare_wire_split(rpc, request: dict) -> dict:
    raise NotImplementedError("wire_split.prepare_wire_split")


def build_wire_split(state: dict, request: dict) -> dict:
    raise NotImplementedError("wire_split.build_wire_split")


def interpret_wire_split(plan: dict, rows: list, verification: dict) -> dict:
    raise NotImplementedError("wire_split.interpret_wire_split")
