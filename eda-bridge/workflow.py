"""Live workflows. Every long read is bracketed by fresh document queries."""
import hashlib
import io
import json
from pathlib import Path
import time

from diagnostics import compare, damaged, drc, sections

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


def doctor(http, rpc, pcb=None):
    report = {}
    try:
        status = http("/status")
    except (OSError, SystemExit, ValueError):
        return {"state": "server_unavailable"}
    if not status.get("connected"):
        return {"state": "socket_disconnected"}
    report["versions"] = {"client":"1.0.0-rc.1", "server":status.get("server"),
                          "server_protocol":status.get("protocol")}
    report["handshake"] = status.get("hello")
    if status.get("connected_at"):
        report["handshake_age_seconds"] = time.time() - status["connected_at"]
    try:
        live = report["live"] = rpc("info", timeout=5)
        if not isinstance(live, dict):
            raise OSError()
        report["versions"].update(editor=live.get("editor"), extension=live.get("extension"),
                                  extension_protocol=live.get("protocol"))
    except (OSError, SystemExit, ValueError):
        return dict(report, state="editor_unresponsive")
    if not pcb and (live.get("doc") or {}).get("documentType") == 1:
        try:
            report["schematic"] = schematic_context(live)
        except ValueError:
            return dict(report, state="inconsistent_schematic")
        return dict(report, state="schematic_ready" if live.get("schematicNetlist") else "unsupported_capability")
    try:
        ctx = context(live)
    except ValueError:
        return dict(report, state="no_active_pcb")
    if pcb and ctx["pcb"] != pcb:
        return dict(report, state="wrong_pcb")
    if live.get("protocol") != 2 or not ctx.get("session") or not ctx.get("project"):
        return dict(report, state="unsupported_capability")
    return dict(report, state="ready")


class Reader:
    def __init__(self, rpc):
        self.rpc = rpc
        self.ctx = context(rpc("info"))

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

    def snapshot(self):
        raw = self.dump()
        shot = dict(raw=raw, context=self.ctx, drc=self.strict(),
                    rules=self.optional("pcb_Drc.getCurrentRuleConfiguration"),
                    netlist=self.optional("pcb_Net.getNetlist"), timestamp=time.time())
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


def execute(args, http, rpc):
    if args.cmd == "doctor":
        return doctor(http, rpc, args.pcb)
    if args.cmd == "schematic-pins":
        return schematic_pins(rpc, args.designator)
    if args.cmd == "schematic-netlist":
        return schematic_netlist(rpc, args.format)
    if args.cmd in ("schematic-place", "schematic-wire", "schematic-rename"):
        return schematic_plan(rpc, {k:v for k,v in vars(args).items() if k not in ("cmd","fn","out")})
    if args.cmd == "apply":
        plan = read(args.plan)
        if plan.get("kind") == "schematic":
            return apply_reviewed(plan, args.recovery, rpc)
    reader = Reader(rpc)
    if args.cmd == "drc":
        return reader.strict()
    if args.cmd in ("inspect-drc", "repair-plan"):
        history = None
        if args.backup:
            import epru
            history = epru.load_pcb(epru.read_text(args.backup), reader.ctx["pcb"], Path(args.backup).stat().st_mtime)
        result = reader.inspect(args.id, args.net, history)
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
        if damaged(shot["rules"]) or shot["drc"]["outcome"] == "incomplete" or not shot["rules"] or not shot["netlist"] or any(
                meta["state"] != "complete" for meta in sections(shot["raw"])[1].values()):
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

