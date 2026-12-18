"""Guarded schematic text replacement (EB-004) and No Connect to wire conversion (EB-002). Wave-1 stub."""


def request_from_text_replace(args) -> dict:
    raise NotImplementedError("sch_edit.request_from_text_replace")


def prepare_text_replace(rpc, request: dict) -> dict:
    raise NotImplementedError("sch_edit.prepare_text_replace")


def build_text_replace(state: dict, request: dict) -> dict:
    raise NotImplementedError("sch_edit.build_text_replace")


def interpret_text_replace(plan: dict, rows: list, verification: dict) -> dict:
    raise NotImplementedError("sch_edit.interpret_text_replace")


def request_from_nc_wire(args) -> dict:
    raise NotImplementedError("sch_edit.request_from_nc_wire")


def prepare_nc_wire(rpc, request: dict) -> dict:
    raise NotImplementedError("sch_edit.prepare_nc_wire")


def build_nc_wire(state: dict, request: dict) -> dict:
    raise NotImplementedError("sch_edit.build_nc_wire")


def interpret_nc_wire(plan: dict, rows: list, verification: dict) -> dict:
    raise NotImplementedError("sch_edit.interpret_nc_wire")
