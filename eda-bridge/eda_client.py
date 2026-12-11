"""Command-line client for the live EasyEDA Pro board, through the eda-bridge server.
Standard library only.

  python eda_client.py status
  python eda_client.py call pcb_PrimitiveLine.getAll '["SPI0_MISO"]'
  python eda_client.py dump [--out f.json]
  python eda_client.py retag OLD NEW [--apply]
  python eda_client.py repour [--net GND] [--layer 15] [--ids ID ...]   (rebuild pours, like Shift+B)
  python eda_client.py api pcb_PrimitivePour | api pcb_PrimitivePour.get --id ID   (list methods)

Edits (retag --apply, call ...modify/create/delete --yes) change the open PCB.
Ctrl+Z in EasyEDA undoes them. Every edit is re-read and its before/after net printed.

Projects can import this module and add their own subcommands:
    ap, sub = eda_client.build_parser(dump_dir=...)
    p = sub.add_parser("mycheck"); p.set_defaults(fn=...)
    a = ap.parse_args(); a.fn(a)
Helpers: rpc, require_connected, live_model, get_model, apply_set_net.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

HTTP = "http://127.0.0.1:" + os.environ.get("FC_BRIDGE_HTTP_PORT", "8767")
SERVER = os.path.join(HERE, "server.py")
WRITE_SUFFIXES = ("modify", "create", "delete")


# ---------------- bridge client ----------------
def _http(path, body=None, timeout=90):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(HTTP + path, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.URLError as e:
        sys.exit(f"bridge server not reachable at {HTTP} ({e.reason}). Start: python \"{SERVER}\"")


def rpc(op, **kw):
    res = _http("/rpc", dict(op=op, **kw), timeout=kw.get("timeout", 60) + 10)
    if not res.get("ok"):
        sys.exit(f"{op} failed: {res.get('error')}")
    return res.get("result")  # undefined results (deleted id, void API) arrive without the key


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
    def arr(x):
        return x if isinstance(x, list) else []

    m = {"lines": [], "arcs": [], "vias": [], "teardrops": [], "pours": [], "pads": [],
         "nets": [n for n in arr(dump.get("nets")) if isinstance(n, str)]}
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

    def add_pad(p, des):
        w, h = _pad_size(p)
        m["pads"].append({"des": des, "num": str(p.get("PadNumber")), "net": p.get("Net") or "",
                          "x": _num(p.get("X")), "y": _num(p.get("Y")), "w": w, "h": h,
                          "angle": _num(p.get("Rotation")), "layer": _layer(p.get("Layer"))})

    comp_pad_ids = set()
    for c in arr(dump.get("components")):
        for p in arr(c.get("pads")):
            comp_pad_ids.add(p.get("PrimitiveId"))
            add_pad(p, c.get("Designator"))
    for p in arr(dump.get("freePads")):
        if p.get("PrimitiveId") not in comp_pad_ids and not p.get("ParentComponentPrimitiveId"):
            add_pad(p, None)
    return m


# ---------------- sources ----------------
def get_model(offline, project=None):
    """Board model from the live PCB, or (offline) from the newest hourly backup of `project`.
    Returns (model, source description, source time)."""
    if offline:
        import epru
        z = epru.newest_backup(project)
        age_h = (time.time() - os.path.getmtime(z)) / 3600
        src = f"backup {os.path.basename(z)} ({age_h:.1f} h old)"
        return epru.load_pcb(epru.read_text(z)), src, os.path.getmtime(z)
    require_connected()
    dump = rpc("dump_pcb", timeout=120)
    doc = dump.get("doc") or {}
    if doc.get("documentType") not in (3, None):
        sys.exit("The active EasyEDA tab is not a PCB. Open the PCB and retry.")
    return live_model(dump), "live PCB", time.time()


def apply_set_net(net, lines, vias, arcs=(), pours=()):
    """Move the given primitives to `net`. Prints each read-back; returns the failed rows."""
    res = rpc("set_net", params={"net": net, "lines": list(lines), "vias": list(vias),
                                 "arcs": list(arcs), "pours": list(pours)}, timeout=120)
    bad = [r for r in res if not r.get("ok")]
    for r in res:
        flag = "ok " if r.get("ok") else "ERR"
        print(f"    {flag} {r['kind'][:-1]} {r['id']}: {r.get('before')} -> {r.get('after')} {r.get('error', '')}")
    return bad


# ---------------- commands ----------------
def cmd_status(a):
    print(json.dumps(_http("/status"), indent=1))


def cmd_call(a):
    args = json.loads(a.args) if a.args else []
    if a.path.endswith(WRITE_SUFFIXES) and not a.yes:
        sys.exit(f"{a.path} changes the design; repeat with --yes")
    require_connected()
    print(json.dumps(rpc("call", path=a.path, args=args, timeout=a.timeout), indent=1, ensure_ascii=False))


def cmd_dump(a):
    require_connected()
    dump = rpc("dump_pcb", timeout=120)
    out = a.out or os.path.join(a.dump_dir, "pcb_dump_" + time.strftime("%Y-%m-%d_%H%M") + ".json")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    m = live_model(dump)
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"raw": dump, "model": m}, f, indent=0, ensure_ascii=False)
    print(f"wrote {out}: " + ", ".join(f"{k}={len(v)}" for k, v in m.items()))


def cmd_retag(a):
    require_connected()
    m = live_model(rpc("dump_pcb", timeout=120))
    pick = {k: [i["id"] for i in m[k] if i["net"] == a.old] for k in ("lines", "arcs", "vias", "pours")}
    print(f"{a.old} -> {a.new}: " + ", ".join(f"{len(v)} {k}" for k, v in pick.items()))
    if not any(pick.values()):
        return
    if not a.apply:
        print("Dry run. Repeat with --apply to change the PCB.")
        return
    bad = apply_set_net(a.new, pick["lines"], pick["vias"], pick["arcs"], pick["pours"])
    print(f"{len(bad)} failed edits")


def cmd_repour(a):
    """Rebuild copper pours (Shift+B equivalent). Needs extension >= 0.1.5."""
    require_connected()
    params = {}
    if a.net:
        params["net"] = a.net
    if a.layer is not None:
        params["layer"] = a.layer
    if a.ids:
        params["ids"] = a.ids
    if not params:
        # Whole board: EasyEDA 4.1 has a namespace call equal to Shift+B (1.6 s vs ~7 s pour by pour).
        res = rpc("call", path="pcb_PrimitivePour.rebuildAllCopperRegions", args=[], timeout=600)
        print(f"rebuildAllCopperRegions: {len(res or [])} pour fills rebuilt")
        return
    rows = rpc("repour", params=params, timeout=600)
    bad = 0
    for r in rows or []:
        bad += 0 if r.get("ok") else 1
        print(f"  {'ok ' if r.get('ok') else 'ERR'} {r.get('name') or r['id']:8} net={r.get('net')} layer={r.get('layer')} "
              f"fills={r.get('fills')} {r.get('ms')} ms {r.get('error', '')}")
    print(f"{len(rows or [])} pours rebuilt, {bad} failed" if rows else "no pours matched")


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
    p.add_argument("--yes", action="store_true")
    p.add_argument("--timeout", type=float, default=60)
    p.set_defaults(fn=cmd_call)
    p = sub.add_parser("dump")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_dump, dump_dir=dump_dir or os.getcwd())
    p = sub.add_parser("retag")
    p.add_argument("old")
    p.add_argument("new")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(fn=cmd_retag)
    p = sub.add_parser("repour")
    p.add_argument("--net")
    p.add_argument("--layer", type=int)
    p.add_argument("--ids", nargs="*")
    p.set_defaults(fn=cmd_repour)
    p = sub.add_parser("api")
    p.add_argument("target", help="namespace (pcb_PrimitivePour) or getter (pcb_PrimitivePour.get) with --id")
    p.add_argument("--id")
    p.set_defaults(fn=cmd_api)
    return ap, sub


def main(argv=None):
    ap, _ = build_parser()
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
