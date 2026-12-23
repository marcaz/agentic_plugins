"""Command-line client for the live EasyEDA Pro board, through the eda-bridge server.
Standard library only.

  Use doctor for live context and --help for commands. Writes require a reviewed plan.

Projects can import this module and add their own subcommands:
    ap, sub = eda_client.build_parser(dump_dir=...)
    p = sub.add_parser("mycheck"); p.set_defaults(fn=...)
    a = ap.parse_args(); a.fn(a)
Helpers: rpc, try_rpc, require_connected, live_model, get_model, apply_set_net.
"""
import argparse
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

HTTP = "http://127.0.0.1:" + os.environ.get("FC_BRIDGE_HTTP_PORT", "8767")
SERVER = os.path.join(HERE, "server.py")



# ---------------- bridge client ----------------
def _request(path, body=None, timeout=90):
    """One HTTP exchange. Raises urllib/OS errors. The token is sent, never returned or printed."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(HTTP + path, data=data, headers={"Content-Type": "application/json"})
    authorized = path == "/auth" or (isinstance(body, dict) and body.get("op") == "apply_plan")
    if authorized and os.environ.get("FC_BRIDGE_TOKEN"):
        req.add_header("Authorization", "Bearer " + os.environ["FC_BRIDGE_TOKEN"])
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _http(path, body=None, timeout=90):
    try:
        return _request(path, body, timeout)
    except urllib.error.URLError as e:
        sys.exit(f"bridge server not reachable at {HTTP} ({e.reason}). Start: python \"{SERVER}\"")


def rpc(op, **kw):
    from policy import classify
    request = dict(op=op, **kw)
    if op != "apply_plan" and classify(request) != "read":
        sys.exit("unsupported or unsafe request")
    res = _http("/rpc", request, timeout=kw.get("timeout", 60) + 10)
    if not res.get("ok"):
        sys.exit(f"{op} failed: {res.get('error')}")
    return res.get("result")  # undefined results (deleted id, void API) arrive without the key


def _timed_out(exc):
    return isinstance(exc, (TimeoutError, socket.timeout)) or (
        isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, (TimeoutError, socket.timeout)))


def try_rpc(op, **kw):
    """Like rpc, but never exits: {"ok", "result", "error", "timeout"}.
    timeout is true for a server-side "timeout after" reply and for a client-side read timeout."""
    from policy import classify
    request = dict(op=op, **kw)
    if op != "apply_plan" and classify(request) != "read":
        return {"ok": False, "result": None, "error": "unsupported or unsafe request", "timeout": False}
    try:
        res = _request("/rpc", request, timeout=kw.get("timeout", 60) + 10)
    except (urllib.error.URLError, OSError) as exc:
        if _timed_out(exc):
            return {"ok": False, "result": None, "error": "client timeout, effects unknown", "timeout": True}
        if isinstance(exc, urllib.error.HTTPError):
            return {"ok": False, "result": None, "error": f"server error {exc.code}", "timeout": False}
        return {"ok": False, "result": None, "error": "server unreachable", "timeout": False}
    except ValueError:
        return {"ok": False, "result": None, "error": "invalid server reply", "timeout": False}
    if not isinstance(res, dict) or not res.get("ok"):
        error = str(res.get("error")) if isinstance(res, dict) else "invalid server reply"
        return {"ok": False, "result": None, "error": error, "timeout": error.startswith("timeout after")}
    return {"ok": True, "result": res.get("result"), "error": None, "timeout": False}


def require_connected():
    st = _http("/status")
    if not st.get("connected"):
        sys.exit("EasyEDA extension is not connected. In EasyEDA: FC Bridge -> Connect "
                 "(and check External interaction is enabled for the extension).")
    return st


# ---------------- live model normalisation ----------------
def _num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _pad_size(p):
    """Pad shape from API: Pad = [shape, w, h, ...] or Width/Height fields."""
    shape = p.get("Pad")
    if isinstance(shape, list) and len(shape) >= 3 and isinstance(shape[1], (int, float)):
        return _num(shape[1]), _num(shape[2])
    if isinstance(shape, list) and len(shape) >= 2 and isinstance(shape[1], (int, float)):
        return _num(shape[1]), _num(shape[1])
    return _num(p.get("Width"), 20), _num(p.get("Height"), 20)


def _layer(v):
    if isinstance(v, (int, float)):
        return int(v)
    names = {"TOP": 1, "TOPLAYER": 1, "BOTTOM": 2, "BOTTOMLAYER": 2, "MULTI": 12, "MULTILAYER": 12}
    return names.get(str(v).upper().replace(" ", ""), v)


def live_model(dump):
    from diagnostics import sections
    dump, coverage = sections(dump)
    def arr(x):
        return x if isinstance(x, list) else []

    m = {k: [] for k in ("lines", "arcs", "vias", "teardrops", "pours", "pads")}
    m.update(nets=dump["nets"], coverage=coverage, doc=dump.get("doc"))
    for t in dump["teardrops"]:
        m["teardrops"].append({"id": t.get("PrimitiveId"), "net": t.get("Net") or "",
                               "layer": _layer(t.get("Layer")), "path": t.get("Path"),
                               "refs": t.get("Refs") or []})
    for l in arr(dump.get("lines")):
        m["lines"].append({"id": l.get("PrimitiveId"), "net": l.get("Net") or "", "layer": _layer(l.get("Layer")),
                           "x1": _num(l.get("StartX")), "y1": _num(l.get("StartY")),
                           "x2": _num(l.get("EndX")), "y2": _num(l.get("EndY")), "width": _num(l.get("LineWidth"))})
    for a in arr(dump.get("arcs")):
        m["arcs"].append({"id": a.get("PrimitiveId"), "net": a.get("Net") or "", "layer": _layer(a.get("Layer")),
                          "x1": _num(a.get("StartX")), "y1": _num(a.get("StartY")),
                          "x2": _num(a.get("EndX")), "y2": _num(a.get("EndY")), "width": _num(a.get("LineWidth"))})
    for v in arr(dump.get("vias")):
        m["vias"].append({"id": v.get("PrimitiveId"), "net": v.get("Net") or "", "x": _num(v.get("X")),
                          "y": _num(v.get("Y")), "diameter": _num(v.get("Diameter"))})
    for p in arr(dump.get("pours")):
        m["pours"].append({"id": p.get("PrimitiveId"), "net": p.get("Net") or "", "layer": _layer(p.get("Layer")),
                           "name": p.get("PourName")})

    def add_pad(p, des, parent=None):
        w, h = _pad_size(p)
        m["pads"].append({"id": p.get("PrimitiveId"), "component_id": parent, "des": des, "num": str(p.get("PadNumber")), "net": p.get("Net") or "",
                          "x": _num(p.get("X")), "y": _num(p.get("Y")), "w": w, "h": h,
                          "angle": _num(p.get("Rotation")), "layer": _layer(p.get("Layer"))})

    comp_pad_ids = set()
    for c in arr(dump.get("components")):
        for p in arr(c.get("pads")):
            comp_pad_ids.add(p.get("PrimitiveId"))
            add_pad(p, c.get("Designator"), c.get("PrimitiveId"))
    for p in arr(dump.get("freePads")):
        if p.get("PrimitiveId") not in comp_pad_ids and not p.get("ParentComponentPrimitiveId"):
            add_pad(p, None)
    return m


# ---------------- sources ----------------
def get_model(offline, project=None, pcb_uuid=None):
    """Board model from the live PCB, or (offline) from the newest hourly backup of `project`.
    Returns (model, source description, source time)."""
    if offline:
        import epru
        z = epru.newest_backup(project)
        age_h = (time.time() - os.path.getmtime(z)) / 3600
        src = f"backup {os.path.basename(z)} ({age_h:.1f} h old)"
        return epru.load_pcb(epru.read_text(z), pcb_uuid, os.path.getmtime(z)), src, os.path.getmtime(z)
    from workflow import Reader
    dump = Reader(rpc).dump()
    return live_model(dump), "live PCB", time.time()


def apply_set_net(net, lines, vias, arcs=(), pours=()):
    raise ValueError("unreviewed set_net disabled, use retag --out and apply")


def cmd_workflow(a):
    import workflow
    from version import PROTOCOL, VERSION
    try:
        import automation
        import bridge_commands
        if getattr(a, "out", None) and os.path.exists(a.out):
            raise ValueError("output already exists")
        if a.cmd=="project-apply" and a.out and os.path.abspath(a.out)==os.path.abspath(a.journal):
            raise ValueError("journal and output must use different paths")
        if a.cmd=="project-apply":
            status = _http("/status")
            if status.get("server")!=VERSION or status.get("protocol")!=PROTOCOL:
                raise ValueError("project editing requires the matching server")
        if getattr(a, "bridge", False):
            result = bridge_commands.run(a, _http, rpc, try_rpc)
        elif getattr(a, "automation", False):
            result = automation.run(a, rpc)
        else:
            result = workflow.execute(a, _http, rpc, try_rpc)
        if getattr(a, "out", None) and a.cmd != "circuit-preview":
            with open(a.out, "x", encoding="utf-8") as f:
                if a.cmd == "schematic-netlist":
                    f.write(result.pop("netlist"))
                    result["file"] = a.out
                else:
                    json.dump(result, f, ensure_ascii=False, indent=2)
        if not isinstance(result,dict):
            raise ValueError("invalid command result")
        if result.get("kind") in ("schematic", "sheet-edit"):
            result = {k:v for k,v in result.items() if k != "baseline"}
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except NotImplementedError:
        print(json.dumps({"outcome": "incomplete", "error": "not implemented"}))
        raise SystemExit(2)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SystemExit, zipfile.BadZipFile) as exc:
        print(json.dumps({"outcome": "incomplete", "error": str(exc),
                          "readback_required": a.cmd in ("apply","project-apply")}, ensure_ascii=False))
        raise SystemExit(2)
    if result.get("target_status") == "unresolved":
        raise SystemExit(2)
    if result.get("outcome") in ("incomplete", "partial") or result.get("state", "ready") not in ("ready", "schematic_ready"):
        raise SystemExit(2)
    if result.get("outcome") in ("violations", "review", "failed", "not_applied"):
        raise SystemExit(1)


def cmd_status(a):
    print(json.dumps(_http("/status"), indent=1))


def cmd_call(a):
    args = json.loads(a.args) if a.args else []
    from policy import classify
    if classify(dict(op="call", path=a.path, args=args)) != "read":
        sys.exit("raw writes and unknown calls disabled")
    require_connected()
    print(json.dumps(rpc("call", path=a.path, args=args, timeout=a.timeout), indent=1, ensure_ascii=False))


def cmd_dump(a):
    require_connected()
    from workflow import Reader
    dump = Reader(rpc).dump()
    out = a.out or os.path.join(a.dump_dir, "pcb_dump_" + time.strftime("%Y-%m-%d_%H%M") + ".json")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    m = live_model(dump)
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"raw": dump, "model": m}, f, indent=0, ensure_ascii=False)
    print(f"wrote {out}: " + summary(m))


def summary(model):
    counts = []
    for key, rows in model.items():
        if isinstance(rows, list):
            state = model["coverage"][key]["state"]
            counts.append(f"{key}={len(rows) if state == 'complete' else state}")
    return ", ".join(counts)


def cmd_api(a):
    """List functions of a namespace, or methods of a primitive (extension >= 0.1.5)."""
    require_connected()
    params = {"ns": a.target} if "." not in a.target else {"get": a.target, "id": a.id}
    print("\n".join(rpc("list_api", params=params) or []))


def build_parser(description=__doc__, dump_dir=None):
    """Parser with the generic subcommands. Returns (parser, subparsers) so callers can add more."""
    ap = argparse.ArgumentParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    p = sub.add_parser("call")
    p.add_argument("path")
    p.add_argument("args", nargs="?")

    p.add_argument("--timeout", type=float, default=60)
    p.set_defaults(fn=cmd_call)
    p = sub.add_parser("dump")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_dump, dump_dir=dump_dir or os.getcwd())
    p = sub.add_parser("retag")
    p.add_argument("old")
    p.add_argument("new")
    p.add_argument("--rebuild", nargs="+", help="additional dependent pour IDs")
    p.add_argument("--out")
    p.add_argument("--selected", action="store_true")
    p.set_defaults(fn=cmd_workflow)
    p = sub.add_parser("repour")
    p.add_argument("--net")
    p.add_argument("--layer", type=int)
    p.add_argument("--ids", nargs="+")
    p.add_argument("--selected", action="store_true")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_workflow)
    for action in ("place", "wire", "rename"):
        p = sub.add_parser("schematic-" + action, help="preview a schematic " + action + " operation")
        p.add_argument("--out", help="write the reviewed plan to a new JSON file")
        if action == "place":
            p.add_argument("libraryUuid")
            p.add_argument("uuid", help="device UUID")
            p.add_argument("x", type=float)
            p.add_argument("y", type=float)
            p.add_argument("--rotation", choices=[0, 90, 180, 270], type=int, default=0)
            p.add_argument("--mirror", action="store_true")
            p.add_argument("--sub-part", dest="subPart")
            p.add_argument("--designator")
        elif action == "wire":
            p.add_argument("net")
            p.add_argument("line", type=float, nargs="+", help="x1 y1 x2 y2 ... in schematic coordinates")
        else:
            p.add_argument("old")
            p.add_argument("net", help="new net name")
        p.set_defaults(fn=cmd_workflow, action=action)
    p = sub.add_parser("schematic-pins", help="read pin nets for one exact schematic designator")
    p.add_argument("designator")
    p.set_defaults(fn=cmd_workflow)
    p = sub.add_parser("schematic-netlist", help="read the active schematic netlist")
    p.add_argument("--format", choices=["EasyEDA", "JLCEDA", "Protel2", "PADS", "Allegro", "DISA", "DSNET"])
    p.add_argument("--out", help="write the native netlist text to a new UTF-8 file")
    p.set_defaults(fn=cmd_workflow)
    for name in ("doctor", "drc", "inspect-drc", "repair-plan", "snapshot", "verify", "apply"):
        p = sub.add_parser(name)
        p.set_defaults(fn=cmd_workflow)
        if name == "doctor":
            p.add_argument("--pcb")
            p.add_argument("--expect-project", help="stop unless the LIVE editor context is this project UUID")
        if name == "drc":
            p.add_argument("--json", action="store_true", help="JSON is the default")
        if name in ("inspect-drc", "repair-plan"):
            p.add_argument("--id", required=True)
            p.add_argument("--net")
            p.add_argument("--backup")
        if name == "repair-plan":
            p.add_argument("--dry-run", action="store_true", required=True)
        if name == "snapshot":
            p.add_argument("--out", required=True)
        if name == "verify":
            p.add_argument("--before", required=True)
            p.add_argument("--plan", help="compare observed changes with the reviewed plan")
        if name == "apply":
            p.add_argument("plan")
            p.add_argument("--recovery", required=True, help="matching .epru backup ZIP")
            p.add_argument("--snapshot", help="current project snapshot for the recovery freshness check")
    p = sub.add_parser("api")
    p.add_argument("target", help="namespace (pcb_PrimitivePour) or getter (pcb_PrimitivePour.get) with --id")
    p.add_argument("--id")
    p.set_defaults(fn=cmd_api)
    import automation
    import bridge_commands
    automation.commands(sub, cmd_workflow)
    bridge_commands.register(sub, cmd_workflow)
    return ap, sub


def main(argv=None):
    ap, _ = build_parser()
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
