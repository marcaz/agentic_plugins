"""Live workflows. Every long read is bracketed by fresh document queries."""
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import time

from diagnostics import compare, damaged, drc, sections
from version import PROTOCOL, VERSION

KINDS = ("lines", "arcs", "vias", "pours")


def context(info):
    doc = info.get("doc") or {}
    ctx = info.get("context") or {
        "pcb": doc.get("uuid"), "type": doc.get("documentType"),
        "project": doc.get("parentProjectUuid"), "tab": doc.get("tabId")}
    if ctx.get("type") != 3 or not ctx.get("pcb") or doc.get("uuid") != ctx["pcb"] or doc.get("documentType") != 3:
        raise ValueError("no consistent active PCB")
    if doc.get("parentProjectUuid") and doc["parentProjectUuid"] != ctx.get("project"):
        raise ValueError("project changed")
    if doc.get("tabId") and doc["tabId"] != ctx.get("tab"):
        raise ValueError("tab changed")
    return ctx


def schematic_context(info):
    doc, ctx = info.get("doc") or {}, info.get("context") or {}
    # Protocol 2 calls the document UUID field "pcb" even for schematic tabs.
    if (doc.get("documentType") != 1 or ctx.get("type") != 1 or not doc.get("uuid")
            or ctx.get("pcb") != doc["uuid"] or not ctx.get("project") or not ctx.get("session")
            or doc.get("parentProjectUuid", ctx["project"]) != ctx["project"]
            or doc.get("tabId") != ctx.get("tab")):
        raise ValueError("no consistent active schematic page")
    return dict(project=ctx["project"], page=doc["uuid"], tab=ctx.get("tab"), session=ctx["session"])


def schematic_netlist(rpc, fmt=None):
    info = rpc("info")
    before = schematic_context(info)
    if not info.get("schematicNetlist"):
        raise ValueError("schematic export needs FC Bridge 0.2.1 or later and a supported editor")
    result = rpc("call", path="sch_Netlist.getNetlist", args=[fmt] if fmt else [], timeout=180)
    if before != schematic_context(rpc("info")):
        raise ValueError("schematic or session changed during export")
    if not isinstance(result, str) or not result.strip():
        raise ValueError("missing schematic netlist")
    return {"context": before, "netlist": result}


def schematic_pins(rpc, designator):
    export = schematic_netlist(rpc, "EasyEDA")
    data = json.loads(export["netlist"])
    if data.get("projectId") != export["context"]["project"]:
        raise ValueError("netlist project does not match the active schematic")
    components = data.get("components")
    if not isinstance(components, dict):
        raise ValueError("missing schematic components")
    matches = [item for item in components.values() if item.get("props", {}).get("Designator") == designator]
    if len(matches) != 1:
        raise ValueError(f"expected exactly one component named {designator}, found {len(matches)}")
    pins = matches[0].get("pinInfoMap")
    if not isinstance(pins, dict) or not pins:
        raise ValueError("missing pin data")
    rows = []
    for pin in pins.values():
        if not pin.get("number") or not isinstance(pin.get("net"), str):
            raise ValueError("incomplete pin data")
        rows.append({"number": pin["number"], "name": pin.get("name"), "net": pin["net"]})
    return {"context": export["context"], "designator": designator, "pins": rows}


SAVE_STATE_REASON = "EasyEDA API exposes no save state"
SHEET_EDITS = {"text-replace": ("text.modify",), "nc-wire": ("pin.noConnect", "wire.create"),
               "wire-split": ("wire.modify", "wire.create"), "device-replace": ("component.modify",),
               "footprint-bind": ("component.modify",)}


def _write_auth(http):
    """Token presence and server acceptance, never the token itself."""
    present = bool(os.environ.get("FC_BRIDGE_TOKEN"))
    try:
        reply = http("/auth", {})
        accepted = reply.get("accepted") if isinstance(reply, dict) else None
    except (OSError, SystemExit, ValueError, TypeError, AttributeError):
        accepted = None
    accepts = accepted if isinstance(accepted, bool) else "unknown"
    return {"tokenPresent": present, "serverAccepts": accepts, "writesEnabled": present and accepts is True}


def _handshake(status):
    hello = status.get("hello") if isinstance(status.get("hello"), dict) else {}
    info = hello.get("info") if isinstance(hello.get("info"), dict) else {}
    label = status.get("helloContext") if isinstance(status.get("helloContext"), dict) else {}
    at = label.get("connectedAt", status.get("connected_at"))
    age = label.get("ageSeconds")
    if age is None and isinstance(at, (int, float)):
        age = max(0.0, time.time() - at)
    return {"version": hello.get("version") or info.get("extension"), "connectedAt": at, "ageSeconds": age,
            "source": "connect-time", "context": info.get("context"), "contextIsCurrent": None}


def _live_context(live):
    ctx = live.get("context") if isinstance(live.get("context"), dict) else {}
    doc = live.get("doc") if isinstance(live.get("doc"), dict) else {}
    kind = ctx.get("type") if ctx.get("type") is not None else doc.get("documentType")
    uuid = ctx.get("pcb") or doc.get("uuid")
    # The extension reports project null when the document belongs to another project. Keep it null.
    project = ctx.get("project") if ctx else doc.get("parentProjectUuid")
    result = {"source": "live", "project": project,
              "documentType": kind, "documentUuid": uuid, "tab": ctx.get("tab") or doc.get("tabId"),
              "session": ctx.get("session")}
    # Protocol 2 names the active document "pcb" even on schematic pages. Label it by type here.
    if kind == 1:
        result["page"] = uuid
    elif kind == 3:
        result["pcb"] = uuid
    return result


def _edit_types(live, context):
    sheet = live.get("sheetEdits") if isinstance(live.get("sheetEdits"), dict) else {}
    current = live.get("extension") == VERSION and live.get("protocol") == PROTOCOL
    legacy = bool(live.get("schematicEdits"))
    schematic = {name: legacy for name in ("place", "wire", "rename")}
    for name, ops in SHEET_EDITS.items():
        schematic[name] = current and all(sheet.get(op) is True for op in ops)
    pcb = live.get("protocol") == PROTOCOL and bool(context.get("session") and context.get("project"))
    return {"schematic": schematic, "pcb": {"retag": pcb, "repour": pcb}}


def _save_state(context):
    documents = []
    if context.get("documentUuid"):
        documents.append({"uuid": context["documentUuid"], "type": context.get("documentType"), "unsaved": "unknown"})
    return {"documents": documents, "durable": "unknown", "reason": SAVE_STATE_REASON}


def _ready(report, state):
    kind = (report.get("context") or {}).get("documentType")
    document = {1: "schematic", 3: "pcb"}.get(kind)
    readiness = {"read": "ready" if state in ("ready", "schematic_ready") else "not_ready", "document": document}
    if readiness["read"] != "ready":
        readiness["reason"] = state
    return dict(report, state=state, readiness=readiness)


def doctor(http, rpc, pcb=None, expect_project=None):
    """Read readiness, edit types, write auth and save state are separate fields.
    The project check uses the LIVE info context only, never the connect-time hello."""
    report = {"project": {"expected": expect_project, "matches": None}}
    try:
        status = http("/status")
    except (OSError, SystemExit, ValueError):
        return _ready(report, "server_unavailable")
    if not status.get("connected"):
        return _ready(report, "socket_disconnected")
    report["versions"] = {"client": VERSION, "server": status.get("server"),
                          "server_protocol": status.get("protocol")}
    report["handshake"] = _handshake(status)
    report["writeAuth"] = _write_auth(http)
    try:
        live = report["live"] = rpc("info", timeout=5)
        if not isinstance(live, dict):
            raise OSError()
        report["versions"].update(editor=live.get("editor"), extension=live.get("extension"),
                                  extension_protocol=live.get("protocol"))
    except (OSError, SystemExit, ValueError):
        report.pop("live", None)
        return _ready(report, "editor_unresponsive")
    current = report["context"] = _live_context(live)
    hello = report["handshake"]["context"]
    report["handshake"]["contextIsCurrent"] = isinstance(hello, dict) and hello == live.get("context")
    if expect_project is not None:
        report["project"]["matches"] = current["project"] == expect_project
    report["editTypes"] = _edit_types(live, current)
    report["saveState"] = _save_state(current)
    if report["project"]["matches"] is False:
        return _ready(report, "wrong_project")
    if not pcb and (live.get("doc") or {}).get("documentType") == 1:
        try:
            report["schematic"] = schematic_context(live)
        except ValueError:
            return _ready(report, "inconsistent_schematic")
        return _ready(report, "schematic_ready" if live.get("schematicNetlist") else "unsupported_capability")
    try:
        ctx = context(live)
    except ValueError:
        return _ready(report, "no_active_pcb")
    if pcb and ctx["pcb"] != pcb:
        return _ready(report, "wrong_pcb")
    if live.get("protocol") != PROTOCOL or not ctx.get("session") or not ctx.get("project"):
        return _ready(report, "unsupported_capability")
    return _ready(report, "ready")


def tolerant(rpc):
    """Adapt a plain rpc (exits on failure) to the try_rpc result shape."""
    def call(op, **kw):
        try:
            return {"ok": True, "result": rpc(op, **kw), "error": None, "timeout": False}
        except (TimeoutError, socket.timeout):
            return {"ok": False, "result": None, "error": "client timeout, effects unknown", "timeout": True}
        except SystemExit as exc:
            error = str(exc.code)
            return {"ok": False, "result": None, "error": error, "timeout": "failed: timeout after" in error}
        except OSError as exc:
            return {"ok": False, "result": None, "error": str(exc) or "transport error", "timeout": False}
    return call


NETLIST_STATES = ("complete", "empty", "timeout", "invalid", "error")


class Reader:
    def __init__(self, rpc, try_rpc=None):
        self.rpc = rpc
        self.try_rpc = try_rpc or tolerant(rpc)
        self.ctx = context(rpc("info"))
        self.last_findings = None

    def check(self):
        actual = context(self.rpc("info"))
        if actual != self.ctx:
            raise ValueError(f"document or session changed: {actual}")

    def call(self, path, *args):
        self.check()
        result = self.rpc("call", path=path, args=list(args), timeout=180)
        self.check()
        return result

    def optional(self, path, *args):
        try:
            return self.call(path, *args)
        except (SystemExit, OSError):
            self.check()
            return None

    def dump(self):
        self.check()
        data = self.rpc("dump_pcb", timeout=180)
        self.check()
        if context(data) != self.ctx:
            raise ValueError("dump context mismatch")
        return data

    def strict(self):
        return drc(self.call("pcb_Drc.check", True, False, True))

    def netlist(self, fmt="EasyEDA", timeout_ms=180000, timeout=190):
        """Bounded native netlist. Returns (text or None, state). Timeout, empty and error stay distinct."""
        self.check()
        reply = self.try_rpc("pcb_netlist", params={"format": fmt, "timeoutMs": timeout_ms}, timeout=timeout)
        self.check()
        if reply.get("timeout"):
            return None, {"state": "transport_timeout", "error": reply.get("error")}
        if not reply.get("ok"):
            return None, {"state": "error", "error": reply.get("error")}
        result = reply.get("result")
        if not isinstance(result, dict) or result.get("state") not in NETLIST_STATES:
            return None, {"state": "invalid", "error": "unrecognized pcb_netlist reply"}
        if result.get("context") is not None and result["context"] != self.ctx:
            raise ValueError("document changed during netlist read")
        state = {k: result[k] for k in ("state", "elapsedMs", "error") if k in result}
        if result["state"] != "complete":
            return None, state
        if not isinstance(result.get("text"), str) or not result["text"].strip():
            return None, dict(state, state="invalid", error="complete netlist without text")
        return result["text"], state

    def snapshot(self):
        raw = self.dump()
        shot = dict(raw=raw, context=self.ctx, drc=self.strict(),
                    rules=self.optional("pcb_Drc.getCurrentRuleConfiguration"), timestamp=time.time())
        shot["netlist"], shot["netlistState"] = self.netlist()
        if self.dump() != raw:
            raise ValueError("board changed during snapshot")
        return shot

    def regions(self, net):
        options, seen, items = {"net": net}, set(), []
        while True:
            page = self.optional("pcb_Primitive.findPrimitives", options)
            if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                break
            items.extend(page["items"])
            cursor = page.get("nextCursor")
            if page.get("hasMore") is False and not cursor and page.get("total", len(items)) == len(items):
                return items, "filtered"
            if page.get("hasMore") is not True or not cursor or cursor in seen:
                break
            seen.add(cursor)
            options = dict(options, cursor=cursor)
        return items, "partial"

    def inspect(self, oid, net=None, history=None):
        report = self.strict()
        self.last_findings = report["findings"]
        matches = [f for f in report["findings"] if oid in f.get("objs", [])]
        selected = self.optional("pcb_SelectControl.getAllSelectedPrimitives")
        if not isinstance(selected, list):
            selected = self.optional("pcb_SelectControl.getSelectedPrimitives")
        selection = {x.get("PrimitiveId"): x for x in selected} if isinstance(selected, list) else {}
        objects = {}
        raw, coverage = sections(self.dump())
        pads = [(c["PrimitiveId"], p) for c in raw["components"] if c.get("PrimitiveId") for p in c["pads"]]
        for finding in matches:
            for i, key in enumerate(finding["objs"], 1):
                obj = self.optional("pcb_Primitive.getPrimitiveByPrimitiveId", key)
                if not isinstance(obj, dict) or obj.get("PrimitiveId") != key or damaged(obj):
                    obj = selection.get(key)
                role = (finding.get(f"obj{i}") or {}).get("typeName")
                if not obj and role and "filled" in role.lower():
                    obj = next((p for p in raw["fills"] if p.get("PrimitiveId") == key), None)
                if damaged(obj):
                    obj = None
                entry = objects[key] = dict(role=role, selected=key in selection if isinstance(selected, list) else None,
                                            live=obj, status="resolved" if obj else "unresolved")
                if obj:
                    entry["parent_pour"] = obj.get("PourPrimitiveId")
                    refs = obj.get("Refs") or []
                    entry["pads"] = [p for _, p in pads if p["PrimitiveId"] in refs]
        if history:
            if history["source"]["pcb"] != self.ctx["pcb"]:
                raise ValueError("historical PCB mismatch")
            report["historical_source"] = history["source"]
            for t in history["teardrops"]:
                if t["id"] in objects:
                    entry = objects[t["id"]]
                    entry["historical"] = t
                    entry["candidate_pads"] = [p for cid, p in pads if p["PrimitiveId"] in t["refs"]
                                               or (cid in t["refs"] and p.get("Net") == t["net"])]
                    tracks = {x.get("PrimitiveId") for k in ("lines","arcs") for x in raw[k]}
                    entry["live_track_refs"] = [ref for ref in t["refs"] if isinstance(ref,str) and ref in tracks]
        if net:
            rows, state = self.regions(net)
            candidates = []
            for item in rows:
                if not isinstance(item, dict) or damaged(item) or not item.get("primitiveId"):
                    state = "partial"
                    continue
                if item.get("type") != "Region" or item.get("net") != net:
                    continue
                entry = objects.get(item["primitiveId"])
                corroborated = entry and (entry["role"] or "").lower() == "teardrop"
                candidates.append(dict(item, evidence="DRC teardrop" if corroborated else "candidate only"))
                if corroborated:
                    entry["region"] = item
            report["query"] = {"coverage": state, "candidates": candidates}
        report.update(context=self.ctx, findings=matches, objects=objects, coverage=coverage,
                      target_status="resolved" if objects and all(x["live"] for x in objects.values()) else "unresolved")
        return report


def make_plan(raw, args):
    data, coverage = sections(raw)
    ctx = context(raw)
    if not ctx.get("session") or not ctx.get("project"):
        raise ValueError("updated extension required for plans")
    retag = args.cmd == "retag"
    required = (*KINDS, "nets") if retag else ("pours",)
    if any(coverage[key]["state"] != "complete" for key in required):
        raise ValueError("incomplete input for requested operation")
    steps, pours = [], []
    if retag:
        if not args.old or args.old == args.new or not args.new or args.new not in data["nets"]:
            raise ValueError("use distinct exact nets and an existing destination")
        for kind in KINDS:
            for row in data[kind]:
                if not isinstance(row.get("Net"), str):
                    raise ValueError("missing net data")
                if row["Net"] == args.old:
                    steps.append(dict(action="retag", kind=kind, id=row["PrimitiveId"], before=row, net=args.new))
        if not steps:
            raise ValueError("no matching copper")
        extra = args.rebuild or []
        if len(set(extra)) != len(extra) or set(extra) - {p["PrimitiveId"] for p in data["pours"]}:
            raise ValueError("missing or duplicate dependent pour")
        pours = [dict(p, Net=args.new) if p["Net"] == args.old else p for p in data["pours"]
                 if p["Net"] == args.old or p["PrimitiveId"] in extra]
    else:
        if args.ids == [] or args.net == "":
            raise ValueError("empty pour filter")
        pours = [p for p in data["pours"] if (args.ids is None or p["PrimitiveId"] in args.ids)
                 and (args.net is None or p.get("Net") == args.net)
                 and (args.layer is None or p.get("Layer") == args.layer)]
        if not pours or (args.ids and len(pours) != len(args.ids)):
            raise ValueError("missing, duplicate or unmatched pour")
    for p in sorted(pours, key=lambda x: x.get("PourPriority") or x.get("Order") or 0):
        steps.append(dict(action="repour", kind="pours", id=p["PrimitiveId"], before=p))
    if any(s["before"].get("PrimitiveLock") is not False for s in steps):
        raise ValueError("locked target or unknown lock")
    plan = dict(expected=ctx, steps=steps, evidence="exact net match" if retag else "resolved pour filters",
                affected_pours=[p["PrimitiveId"] for p in pours])
    plan["request"] = vars(args).copy()
    for key in ("out", "fn", "dump_dir"):
        plan["request"].pop(key, None)
    if args.selected:
        plan["selected"] = sorted({s["id"] for s in steps})
    return plan


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def schematic_plan(rpc, request):
    info = rpc("info")
    before = schematic_context(info)
    if not info.get("schematicEdits"):
        raise ValueError("schematic edits require the updated FC Bridge extension and native editing APIs")
    json.dumps(request, allow_nan=False)
    plan = rpc("schematic_plan", params=request, timeout=180)
    if (not isinstance(plan, dict) or plan.get("kind") != "schematic" or not plan.get("steps")
            or plan.get("request") != request or plan.get("expected") != info["context"]
            or before != schematic_context(rpc("info"))):
        raise ValueError("incomplete plan or schematic changed during preview")
    return plan


def apply_reviewed(plan, recovery, rpc):
    import epru
    path = Path(recovery)
    data = path.read_bytes()
    text = epru.read_text(io.BytesIO(data))
    if plan.get("kind") == "schematic":
        page = plan["expected"]["pcb"]
        matches = [d for d in epru.parse_docs(text) if d["type"] == "SCH_PAGE" and d["uuid"] == page]
        if len(matches) != 1:
            raise ValueError("recovery ZIP must contain the reviewed schematic page")
        if plan != schematic_plan(rpc, plan["request"]):
            raise ValueError("reviewed schematic plan no longer matches the editor")
    else:
        epru.load_pcb(text, plan["expected"]["pcb"], path.stat().st_mtime)
        if context(rpc("info")) != plan["expected"]:
            raise ValueError("PCB changed during recovery check")
    recovery_ref = {"file": path.name, "sha256": hashlib.sha256(data).hexdigest()}
    rows = rpc("apply_plan", params=dict(plan, recovery=recovery_ref), timeout=600)
    if (not isinstance(rows, list) or len(rows) != len(plan["steps"]) or
            any(any(row.get(k) != step[k] for k in ("kind","action","id"))
                for row, step in zip(rows, plan["steps"]))):
        raise ValueError("uncertain result, read back before recovery")
    return {"outcome": "completed" if all(r.get("status") == "completed" for r in rows) else "incomplete",
            "steps": rows}


def execute(args, http, rpc, try_rpc=None):
    if args.cmd == "doctor":
        return doctor(http, rpc, args.pcb, getattr(args, "expect_project", None))
    if args.cmd == "schematic-pins":
        import schematic_reads
        return schematic_reads.pins(rpc, args.designator)
    if args.cmd == "schematic-netlist":
        return schematic_netlist(rpc, args.format)
    if args.cmd in ("schematic-place", "schematic-wire", "schematic-rename"):
        return schematic_plan(rpc, {k:v for k,v in vars(args).items() if k not in ("cmd","fn","out")})
    if args.cmd == "apply":
        plan = read(args.plan)
        if plan.get("kind") == "schematic":
            return apply_reviewed(plan, args.recovery, rpc)
        if plan.get("kind") == "sheet-edit":
            import sheet_edit
            return sheet_edit.apply(plan, args.recovery, rpc, getattr(args, "snapshot", None))
    import pcb_inspect
    reader = Reader(rpc, try_rpc)
    if args.cmd == "drc":
        # outcome is the native DRC verdict; overall is the copper verification verdict.
        result = reader.strict()
        result["copper"] = pcb_inspect.copper_verification(None, result)
        result["overall"] = result["copper"]["overall"]
        return result
    if args.cmd in ("inspect-drc", "repair-plan"):
        history = None
        if args.backup:
            import epru
            history = epru.load_pcb(epru.read_text(args.backup), reader.ctx["pcb"], Path(args.backup).stat().st_mtime)
        result = reader.inspect(args.id, args.net, history)
        findings = reader.last_findings if reader.last_findings is not None else result["findings"]
        result["copper"] = pcb_inspect.copper_verification(None, {"outcome": result.get("outcome"),
                                                                   "findings": findings})
        result["overall"] = result["copper"]["overall"]
        if result.get("query"):
            result["query"]["classified"] = pcb_inspect.classify_regions(result["query"]["candidates"],
                                                                         findings, history)
        if args.cmd == "repair-plan":
            result["automatic_edit"] = False
            result["target"] = args.id
            result["affected_pours"] = sorted({obj["parent_pour"] for obj in result["objects"].values()
                                               if obj.get("parent_pour")})
            result["missing_evidence"] = [key for key, obj in result["objects"].items() if not obj["live"]]
            if not result["objects"]:
                result["missing_evidence"].append(args.id)
            result["confidence"] = "live objects only" if result["target_status"] == "resolved" else "insufficient"
            result["expected_changes"] = []
            result["next"] = ("Check document and selection, then requery on a reopened disposable copy"
                              if result["target_status"] == "unresolved" else
                              "Review only the matched objects and parent links in the editor, then rerun strict DRC")
        return result
    if args.cmd == "snapshot":
        shot = reader.snapshot()
        shot["copper"] = pcb_inspect.copper_verification(shot["raw"], shot["drc"])
        shot["overall"] = shot["copper"]["overall"]
        if (damaged(shot["rules"]) or shot["drc"]["outcome"] == "incomplete" or not shot["rules"]
                or shot["netlistState"]["state"] != "complete" or shot["overall"] == "incomplete"
                or any(meta["state"] != "complete" for meta in sections(shot["raw"])[1].values())):
            shot["outcome"] = "incomplete"
        return shot
    if args.cmd == "verify":
        return compare(read(args.before), reader.snapshot(), read(args.plan) if args.plan else None)
    if args.cmd == "apply":
        if plan["expected"] != reader.ctx:
            raise ValueError("plan belongs to another PCB or session")
        from argparse import Namespace
        if plan != make_plan(reader.dump(), Namespace(**plan["request"])):
            raise ValueError("reviewed plan no longer matches live scope")
        return apply_reviewed(plan, args.recovery, rpc)
    return make_plan(reader.dump(), args)

