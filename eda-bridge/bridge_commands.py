"""rc.6 commands. Registers only NEW subcommands; existing ones are changed where they are registered.

Reads are read-only RPCs. Edit commands only preview a reviewed plan file; writes go through `apply`.
"""
from workflow import read

import sheet_edit

SECTIONS = ("boards", "pcbs", "schematics", "tabs")
SERVER_TIMEOUT_LIMIT = 1800
NEW_COMMANDS = ("board-inventory", "pcb-read", "pcb-netlist", "schematic-text-replace", "schematic-nc-wire",
                "schematic-wire-split", "schematic-replace", "footprint-inspect", "footprint-clone-preview",
                "footprint-bind", "footprint-bind-verify", "recovery-check")
EDIT_COMMANDS = {"schematic-text-replace": "text-replace", "schematic-nc-wire": "nc-wire",
                 "schematic-wire-split": "wire-split", "schematic-replace": "device-replace",
                 "footprint-bind": "footprint-bind"}


def register(sub, fn):
    def command(name, description, out=True):
        p = sub.add_parser(name, help=description, description=description)
        p.set_defaults(fn=fn, bridge=True)
        if out:
            p.add_argument("--out", help="new output file")
        return p

    command("board-inventory", "List the current project, boards, PCBs, schematics and open tabs (read-only)")
    p = command("pcb-read", "Open one PCB of the current project, read it and restore the prior tab")
    p.add_argument("--pcb", required=True)
    p.add_argument("--dump", action="store_true")
    p.add_argument("--netlist", action="store_true")
    p.add_argument("--format", default="EasyEDA")
    p.add_argument("--timeout", type=float, default=60, help="netlist timeout in seconds (1..600)")
    p.add_argument("--ready-timeout", type=float, default=30, help="document ready timeout in seconds (<=60)")
    p = command("pcb-netlist", "Bounded PCB netlist read with labelled sync status")
    p.add_argument("--pcb")
    p.add_argument("--timeout", type=float, default=60)
    p.add_argument("--format", default="EasyEDA")
    p.add_argument("--schematic-netlist")
    p.add_argument("--dump")
    p = command("schematic-text-replace", "Preview a guarded text replacement")
    p.add_argument("page")
    p.add_argument("text_id")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--expect")
    group.add_argument("--expect-file")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--new")
    group.add_argument("--new-file")
    p = command("schematic-nc-wire", "Preview removing one No Connect flag and wiring the pin")
    p.add_argument("designator")
    p.add_argument("pin")
    p.add_argument("--flag-id", required=True)
    p.add_argument("--line", type=float, nargs="+", required=True, help="x1 y1 x2 y2 ... starting at the pin")
    p.add_argument("--net")
    p = command("schematic-wire-split", "Preview splitting one grouped wire and rerouting a branch")
    p.add_argument("wire_id")
    p.add_argument("--spec", required=True)
    p = command("schematic-replace", "Preview replacing an installed device")
    p.add_argument("designator")
    p.add_argument("library_uuid")
    p.add_argument("device_uuid")
    p.add_argument("--symbol", choices=["keep"], default="keep")
    p.add_argument("--footprint", choices=["keep", "adopt"], default="keep")
    p.add_argument("--pin-map")
    p.add_argument("--pcb-dump")
    p = command("footprint-inspect", "Resolve installed footprint geometry and layer coverage (read-only)")
    p.add_argument("designator", nargs="?")
    p.add_argument("--footprint")
    p.add_argument("--library", help="project or a library UUID")
    p.add_argument("--no-source", action="store_true")
    p = command("footprint-clone-preview", "Preview a project-local footprint clone (read-only)")
    p.add_argument("edits")
    p.add_argument("--snapshot")
    p = command("footprint-bind", "Preview a guarded footprint-only binding change")
    p.add_argument("spec")
    p = command("footprint-bind-verify", "Verify a binding change offline from snapshots", out=False)
    for name in ("before", "after", "plan"):
        p.add_argument(name)
    for name in ("pcb-before", "pcb-after", "sources-before", "sources-after"):
        p.add_argument("--" + name)
    p = command("recovery-check", "Compare a recovery ZIP with the affected page and report other pages", out=False)
    p.add_argument("zip")
    p.add_argument("--page", required=True)
    p.add_argument("--snapshot")
    p.add_argument("--certified")


def _optional(path, loader=read):
    return loader(path) if path else None


def scoped_read_params(a):
    """pcb_scoped_read params and the client timeout. Bounds are checked before any RPC."""
    if not (a.dump or a.netlist):
        raise ValueError("choose --dump and/or --netlist")
    if not 0 < a.ready_timeout <= 60:
        raise ValueError("--ready-timeout must be in (0, 60] seconds")
    if not 1 <= a.timeout <= 600:
        raise ValueError("--timeout must be 1..600 seconds")
    total = a.ready_timeout + a.timeout + 60
    if total > SERVER_TIMEOUT_LIMIT:
        raise ValueError("combined timeout exceeds the server limit")
    params = {"project": None, "pcb": a.pcb, "include": [k for k in ("dump", "netlist") if getattr(a, k)],
              "netlistFormat": a.format, "netlistTimeoutMs": int(a.timeout * 1000),
              "readyTimeoutMs": int(a.ready_timeout * 1000)}
    return params, total


def _sections_outcome(result, keys):
    if not isinstance(result, dict):
        raise ValueError("invalid reply")
    states = {k: (result.get(k) or {}).get("state") if isinstance(result.get(k), dict) else None for k in keys}
    return "complete" if all(s == "complete" for s in states.values()) else "incomplete"


def run(a, http, rpc, try_rpc):
    cmd = a.cmd
    if cmd == "board-inventory":
        result = rpc("board_inventory")
        return dict(result, outcome=_sections_outcome(result, SECTIONS))
    if cmd == "pcb-read":
        params, total = scoped_read_params(a)
        info = rpc("info")
        project = (info.get("context") or {}).get("project") if isinstance(info, dict) else None
        if not project:
            raise ValueError("no current project")
        params["project"] = project
        result = rpc("pcb_scoped_read", params=params, timeout=total)
        if not isinstance(result, dict):
            raise ValueError("invalid reply")
        netlist = result.get("netlist")
        complete = (result.get("stopped") is None and result.get("restored") is not False
                    and ("netlist" not in params["include"]
                         or (isinstance(netlist, dict) and netlist.get("state") == "complete"))
                    and ("dump" not in params["include"] or isinstance(result.get("dump"), dict)))
        return dict(result, outcome="complete" if complete else "incomplete")
    if cmd == "pcb-netlist":
        import pcb_inspect
        reading = pcb_inspect.netlist_read(rpc, try_rpc, a.pcb, a.timeout, a.format)
        if a.schematic_netlist or a.dump:
            schematic = _optional(a.schematic_netlist, sheet_edit.read_text)
            reading = dict(reading, sync=pcb_inspect.sync_status(schematic, reading, _optional(a.dump)))
        return reading
    if cmd in EDIT_COMMANDS:
        edit = EDIT_COMMANDS[cmd]
        return sheet_edit.preview(rpc, edit, sheet_edit.request_from(edit, a))
    if cmd == "footprint-inspect":
        import footprints
        if (a.designator is None) == (a.footprint is None):
            raise ValueError("give a designator or --footprint")
        return footprints.inspect(rpc, try_rpc, a.designator, a.footprint, a.library, not a.no_source)
    if cmd == "footprint-clone-preview":
        import footprints
        return footprints.clone_preview(rpc, read(a.edits), _optional(a.snapshot))
    if cmd == "footprint-bind-verify":
        import footprints
        return footprints.verify_binding(read(a.before), read(a.after), read(a.plan), _optional(a.pcb_before),
                                         _optional(a.pcb_after), _optional(a.sources_before, sheet_edit.read_text),
                                         _optional(a.sources_after, sheet_edit.read_text))
    if cmd == "recovery-check":
        import recovery
        result = recovery.check(a.zip, a.page, _optional(a.snapshot), _optional(a.certified))
        verdict = {"match": "verified", "differs": "failed"}.get(result["affectedPage"], "incomplete")
        return dict(result, outcome=verdict)
    raise ValueError("unsupported operation")
