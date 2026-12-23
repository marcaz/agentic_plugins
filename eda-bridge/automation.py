"""Schematic CLI adapter. Offline planning never calls an editor or applies a plan."""
import copy
import hashlib
import io
import json
import secrets
import time
from pathlib import Path

import circuit
import engineering
import epru
import netdiff
import projects
import supplier
from version import PROTOCOL, VERSION
from workflow import SAVE_STATE_REASON, read, schematic_context


def electrical(tree):
    """Normalize native schematic ERC. A missing tree or broken leaf is never clean."""
    findings = []

    def walk(nodes, path):
        if not isinstance(nodes, list):
            raise ValueError("invalid ERC tree")
        for item in nodes:
            if not isinstance(item, dict) or "__error" in item:
                raise ValueError("invalid ERC item")
            groups = [k for k in ("list", "children") if k in item]
            if groups:
                if len(groups) != 1 or not item[groups[0]] or "primitives" in item:
                    raise ValueError("ambiguous ERC group")
                walk(item[groups[0]], path + [item.get("name") or item.get("rule")])
                continue
            refs = item.get("primitives")
            if (item.get("type") not in ("fatalError", "error", "warn")
                    or not isinstance(item.get("rule"), str) or not item["rule"]
                    or not isinstance(refs, list)
                    or any(not isinstance(p, dict) or not p.get("primitiveId") for p in refs)):
                raise ValueError("unrecognized ERC finding")
            leaf = {k: item[k] for k in ("type", "rule", "net", "primitives") if k in item}
            findings.append(dict(leaf, category=path))
    try:
        walk(tree, [])
    except (ValueError, RecursionError) as exc:
        return dict(outcome="incomplete", findings=findings, error=str(exc))
    return dict(outcome="violations" if findings else "clean", findings=findings)


def archive(path):
    data = Path(path).read_bytes()
    docs = epru.parse_docs(epru.read_text(io.BytesIO(data)))
    pages = [d["uuid"] for d in docs if d["type"] == "SCH_PAGE"]
    if not pages or not all(pages) or len(pages) != len(set(pages)):
        raise ValueError("ambiguous or missing schematic pages in recovery ZIP")
    return dict(file=Path(path).name, sha256=hashlib.sha256(data).hexdigest()), set(pages)


def capture(rpc, native=None):
    ctx = schematic_context(rpc("info"))
    shot = rpc("project_snapshot", timeout=330)
    rules = shot.pop("rules")
    if native is not None:
        native.extend(rules)
    if (ctx != schematic_context(rpc("info")) or shot.get("project") != ctx["project"]
            or shot.get("session") != ctx["session"] or shot["expected"]["pcb"] != ctx["page"]):
        raise ValueError("project changed during snapshot")
    groups = {page["schematic"] for page in shot["pages"]}
    if not groups or groups != {r["schematic"] for r in rules} or len(rules) != len(groups):
        raise ValueError("incomplete ERC coverage")
    findings = []
    for group in rules:
        result = electrical(group["tree"])
        findings.extend(result["findings"])
        if result["outcome"] == "incomplete":
            shot["errors"].append({"schematic": group["schematic"], "error": result["error"]})
    shot["erc"] = dict(outcome="violations" if findings else "clean", findings=findings)
    # unsaved stays None for compatibility. None means unknown, never durable.
    shot.update(timestamp=time.time(), unsaved=None, saveState={
        "documents": [{"uuid": page.get("id"), "type": 1, "unsaved": "unknown"} for page in shot["pages"]],
        "durable": "unknown", "reason": SAVE_STATE_REASON})
    if shot["coverage"] != "complete" or shot["errors"]:
        shot.update(coverage="partial", outcome="incomplete")
        shot["erc"]["outcome"] = "incomplete"
    return shot


def stable_capture(rpc, native=None):
    first = capture(rpc)
    if first["coverage"] != "complete":
        return first
    second = capture(rpc, native)
    if any(first[k] != second[k] for k in ("expected", "pages", "erc", "coverage")):
        raise ValueError("unstable project snapshot")
    return second


def certify(source, restored, path):
    """A separately restored snapshot must match the source, including its live nets."""
    evidence, ids = archive(path)
    if source["project"] == restored["project"] or ids != {p["id"] for p in source["pages"]}:
        raise ValueError("recovery requires a separate restored project and exact source page set")
    if restored.get("recovery") != evidence:
        raise ValueError("restored snapshot was not captured for this archive")
    projects.match(source, restored)
    return dict(source, recovery=evidence, unsaved=False)


def review_spec(spec, snapshot):
    if snapshot and spec.get("newPages"):
        snapshot = projects._expand(snapshot, spec)[0]
    return engineering.validate_spec(spec, snapshot)


def checked_spec(snapshot, spec, rpc=None):
    if not spec.get("parts"):
        if spec.get("unresolved"):
            raise ValueError("unresolved engineering questions")
        return
    if rpc:
        spec = copy.deepcopy(spec)
        for part in spec["parts"]:
            result = engineering.inspect_device(rpc, part["device"])
            if result["outcome"] != "verified":
                raise ValueError("live device mapping not verified: " + part["ref"])
            if result["device"] != part["device"]:
                raise ValueError("library evidence changed since review: " + part["ref"])
    result = review_spec(spec, snapshot)
    if result["outcome"] != "verified":
        raise ValueError("engineering checks: " + str(result["failures"] + result["missing"]))


def _current(source, live):
    if (source.get("coverage") != "complete" or live.get("coverage") != "complete"
            or any(source[k] != live[k] for k in ("project", "session", "expected", "pages", "erc"))):
        raise ValueError("the reviewed project or session changed")


def check_marker_support(editor, before, steps):
    """4.1.128 creates a dangling point wire for a bare pin plus a marker."""
    if editor != "4.1.128":
        return
    bare = {(page["id"], pin["x"], pin["y"])
            for page in before["pages"] for part in page["components"] for pin in part["pins"]
            if not pin["net"]}
    for step in steps:
        page = step["page"]
        if step["action"] == "place":
            bare.update((page, p["x"], p["y"]) for p in step["pins"])
        elif step["action"] == "wire":
            for i in (0, len(step["line"])-2):
                bare.discard((page, *step["line"][i:i+2]))
        elif step["action"] in ("port", "flag") and (page, step["x"], step["y"]) in bare:
            raise ValueError(f"{editor} creates a dangling wire for a {step['action']} on an unwired pin")


def execute_project(args, rpc):
    """Only this command executes a project plan. Journal before sending each step."""
    before, proposed = read(args.before), read(args.plan)
    evidence, ids = archive(args.recovery)
    if ids != {p["id"] for p in before["pages"]}:
        raise ValueError("backup page set differs from destination")
    if proposed["kind"] == "transfer":
        if not all((args.original, args.copy_before, args.copy_after, args.copy_plan)):
            raise ValueError("transfer requires original and verified copy evidence")
        expected = projects.transfer(read(args.original), read(args.copy_before), read(args.copy_after),
                                     before, read(args.copy_plan))
        if expected["evidence"]["recovery"] != evidence:
            raise ValueError("transfer recovery mismatch")
        mode = "transfer"
    else:
        expected = projects.plan(before, proposed["request"])
        if args.original:
            original = read(args.original)
            if original["project"] == before["project"]:
                raise ValueError("working copy must have a separate identity")
            projects.match(original, before)
            mode = "working-copy"
        else:
            if len(expected["steps"]) != 1 or expected["steps"][0]["action"] != "wire":
                raise ValueError("use a verified working copy for complex edits")
            mode = "local"
    if expected != proposed:
        raise ValueError("changed plan or stale baseline")
    if before.get("unsaved") is not False or before.get("recovery") != evidence:
        raise ValueError("certify the destination recovery snapshot before applying")
    info = rpc("info")
    if info.get("extension") != VERSION or info.get("protocol") != PROTOCOL:
        raise ValueError("project editing requires the matching extension")
    check_marker_support(info.get("editor"), before, expected["steps"])
    checked_spec(before, expected["request"], rpc)
    rules = []
    _current(before, stable_capture(rpc, rules))
    ticket = secrets.token_hex(16)
    common = dict(expected=before["expected"], runId=ticket)
    projects.start_journal(args.journal, proposed)
    begin = dict(common, kind="project-begin", mode=mode, steps=expected["steps"],
                 recovery=evidence, baseline=before["pages"], rules=rules)
    reply = rpc("apply_plan", params=begin, timeout=1500)
    if reply != {"approved": True, "runId": ticket}:
        raise ValueError("approval not confirmed")
    for index, step in enumerate(expected["steps"]):
        projects.record(args.journal, index, "started")
        try:
            row = rpc("apply_plan", params=dict(common, kind="project-next", index=index), timeout=300)
            if not isinstance(row, dict) or row.get("status") != "completed" or row.get("action") != step["action"]:
                raise ValueError("uncertain step result")
        except (SystemExit, ValueError, OSError, TypeError) as error:
            # A 4.1 page rename may be acknowledged before inventory refreshes.
            # Only reconcile the final creation by independently verifying the
            # whole destination. Never retry a write or continue a partial plan.
            if (step["action"] == "create-page" and index == len(expected["steps"])-1
                    and str(error) == "apply_plan failed: sheet name mismatch"):
                time.sleep(0.6)
                try:
                    after = stable_capture(rpc)
                    proof = projects.verify(before, after, proposed)
                except (SystemExit, ValueError, OSError, TypeError, KeyError):
                    proof = {}
                if proof.get("outcome") == "verified":
                    projects.record(args.journal, index, "completed",
                                    {"reconciled": True, "initialError": str(error)})
                    return dict(proof, journal=args.journal, snapshot=after,
                                reconciled=True, requiresReadback=False)
            projects.record(args.journal, index, "uncertain", {"error": str(error)})
            return dict(outcome="incomplete", journal=args.journal, requiresReadback=True,
                        error=str(error), index=index)
        projects.record(args.journal, index, "completed", row)
    after = stable_capture(rpc)
    result = projects.verify(before, after, proposed)
    return dict(result, journal=args.journal, snapshot=after, requiresReadback=result["outcome"] != "verified")



def commands(sub, fn):
    """Keep live access explicit. All file outputs are exclusive creates."""
    def command(name, description, *positional, optional=()):
        p = sub.add_parser(name, help=description, description=description)
        p.set_defaults(fn=fn, automation=True)
        for arg in positional:
            p.add_argument(arg)
        for option in optional:
            p.add_argument("--"+option)
        p.add_argument("--out", required=name=="circuit-preview", help="new output file")
        return p

    command("schematic-scan", "List live pages, parents and boards")
    command("schematic-snapshot", "Read all pages twice and compare coverage", optional=["restored-from"])
    command("schematic-erc", "Run strict electrical checks on the active schematic",
            optional=["snapshot", "supplier-listings"]).add_argument(
        "--live-supplier", action="store_true", help="read supplier listings for the snapshot's supplier IDs")
    command("schematic-connect", "Preview a pin-to-pin wire in a snapshot", "snapshot", "page", "source", "target", "net")
    command("device-search", "Search the live device library by keyword or LCSC ID", "query")
    command("device-check", "Verify manufacturer, package and pin evidence", "device").add_argument("--live", action="store_true")
    command("device-rank", "Rank qualified alternatives using recorded quotes", "candidates")
    command("circuit-spec", "Validate a structured engineering specification", "spec", optional=["snapshot"])
    for kind in ("circuit","project"):
        command(kind+"-plan", "Plan changes against a complete snapshot", "snapshot", "spec")
        command(kind+"-verify", "Compare a reviewed plan to observed changes", "before", "after", "plan")
    command("circuit-preview", "Render the plan as a local SVG", "before", "plan")
    command("project-diff", "Compare sheets, primitives, pin nets and ERC", "before", "after",
            optional=["before-netlist", "after-netlist"])
    command("recovery-certify", "Compare a restored snapshot with its original", "before","restored","recovery")
    command("transfer-plan", "Rebuild a verified working-copy plan for its original", "original", "copy_before",
            "copy_after", "current", "copy_plan")
    command("recovery-inspect", "Read the operation journal without replaying it", "journal")
    command("project-apply", "Apply an approved plan and verify the resulting snapshot", "before","plan",
            optional=["original","copy-before","copy-after","copy-plan"]).add_argument("--journal",required=True)
    sub.choices["project-apply"].add_argument("--recovery",required=True)


def text(path):
    """UTF-8 text input (BOM tolerated), never stripped."""
    return Path(path).read_text(encoding="utf-8-sig")


def supplier_ids(snapshot):
    ids = set()
    for page in (snapshot or {}).get("pages") or []:
        for part in page.get("components") or []:
            if isinstance(part.get("supplierId"), str) and part["supplierId"]:
                ids.add(part["supplierId"])
    return sorted(ids)


def run(a, rpc):
    cmd = a.cmd
    if cmd == "schematic-scan":
        return rpc("project_scan")
    if cmd == "schematic-snapshot":
        snapshot = stable_capture(rpc)
        if a.restored_from:
            snapshot["recovery"] = archive(a.restored_from)[0]
        return snapshot
    if cmd == "schematic-erc":
        ctx = schematic_context(rpc("info"))
        snapshot = read(a.snapshot) if getattr(a, "snapshot", None) else None
        listings = read(a.supplier_listings) if getattr(a, "supplier_listings", None) else None
        if listings is not None and getattr(a, "live_supplier", False):
            raise ValueError("use either --supplier-listings or --live-supplier")
        result = electrical(rpc("call", path="sch_Drc.check", args=[True,False,True], timeout=180))
        if ctx != schematic_context(rpc("info")):
            raise ValueError("schematic changed during ERC")
        if getattr(a, "live_supplier", False):
            listings = supplier.listings_live(rpc, supplier_ids(snapshot))
        return supplier.annotate(dict(result, context=ctx), snapshot, listings)
    if cmd == "device-search":
        return engineering.search(rpc, a.query)
    if cmd == "device-check":
        device = read(a.device)
        return engineering.inspect_device(rpc,device) if a.live else engineering.check_device(device)
    if cmd == "device-rank":
        data = read(a.candidates)
        return engineering.rank_candidates(data["requirements"],data["candidates"])
    if cmd == "circuit-spec":
        return review_spec(read(a.spec), read(a.snapshot) if a.snapshot else None)
    if cmd in ("schematic-connect","circuit-plan","project-plan"):
        snapshot = read(a.snapshot)
        spec = ({"connections":[{"page":a.page,"from":a.source,"to":a.target,"net":a.net}]}
                if cmd == "schematic-connect" else read(a.spec))
        checked_spec(snapshot,spec)
        if cmd == "circuit-plan":
            if any(spec.get(k) for k in ("ports","flags","newPages")):
                raise ValueError("use project-plan for ports, flags or new pages")
            return circuit.plan(snapshot,spec)
        return projects.plan(snapshot,spec)
    if cmd in ("circuit-verify","project-verify"):
        before, after, plan = read(a.before), read(a.after), read(a.plan)
        verify = projects.verify if cmd=="project-verify" else circuit.verify
        return verify(before,after,plan)
    if cmd == "circuit-preview":
        before, plan = read(a.before),read(a.plan)
        render = circuit.preview if plan["kind"]=="circuit" else projects.preview
        svg = render(before,plan)
        with open(a.out,"x",encoding="utf-8") as f:
            f.write(svg)
        return {"file":a.out}
    if cmd == "project-diff":
        names = getattr(a, "before_netlist", None), getattr(a, "after_netlist", None)
        if (names[0] is None) != (names[1] is None):
            raise ValueError("use --before-netlist and --after-netlist together")
        before, after = read(a.before), read(a.after)
        bn, an = (None, None) if names[0] is None else (text(names[0]), text(names[1]))
        result = projects.diff(before, after)
        result["netlist"] = netdiff.compare(before, after, bn, an)
        if bn is not None and result["netlist"].get("coverage") != "complete":
            result["schematicOutcome"] = result.get("outcome")
            result["outcome"] = "incomplete"
        return result
    if cmd == "recovery-certify":
        return certify(read(a.before),read(a.restored),a.recovery)
    if cmd == "transfer-plan":
        return projects.transfer(read(a.original),read(a.copy_before),read(a.copy_after),
                                 read(a.current),read(a.copy_plan))
    if cmd == "project-apply":
        return execute_project(a,rpc)
    if cmd == "recovery-inspect":
        return projects.inspect_journal(a.journal)
    raise ValueError("unsupported operation")
