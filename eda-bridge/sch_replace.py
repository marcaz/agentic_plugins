"""Device replacement preview and guarded attribute/footprint plan (EB-001). Wave-1 stub."""


def request_from_device_replace(args) -> dict:
    raise NotImplementedError("sch_replace.request_from_device_replace")


def prepare_device_replace(rpc, request: dict) -> dict:
    raise NotImplementedError("sch_replace.prepare_device_replace")


def build_device_replace(state: dict, request: dict) -> dict:
    raise NotImplementedError("sch_replace.build_device_replace")


def interpret_device_replace(plan: dict, rows: list, verification: dict) -> dict:
    raise NotImplementedError("sch_replace.interpret_device_replace")
