"""Project footprint resolution, clone preview and guarded binding (EB-006, EB-012). Wave-1 stub."""


def inspect(rpc, try_rpc, designator=None, footprint=None, library=None, source=True) -> dict:
    raise NotImplementedError("footprints.inspect")


def clone_preview(rpc, request: dict, snapshot: dict | None = None) -> dict:
    raise NotImplementedError("footprints.clone_preview")


def verify_binding(before, after, plan, pcb_before=None, pcb_after=None, sources_before=None,
                   sources_after=None) -> dict:
    raise NotImplementedError("footprints.verify_binding")


def request_from_footprint_bind(args) -> dict:
    raise NotImplementedError("footprints.request_from_footprint_bind")


def prepare_footprint_bind(rpc, request: dict) -> dict:
    raise NotImplementedError("footprints.prepare_footprint_bind")


def build_footprint_bind(state: dict, request: dict) -> dict:
    raise NotImplementedError("footprints.build_footprint_bind")


def interpret_footprint_bind(plan: dict, rows: list, verification: dict) -> dict:
    raise NotImplementedError("footprints.interpret_footprint_bind")
