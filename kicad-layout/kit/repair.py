"""Evaluate scoped copper edits on disposable copies with KiCad 10's Python."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import pcbnew

CLI = os.environ.get("KICAD_CLI") or str(Path(sys.executable).with_name("kicad-cli.exe"))
DEMO = Path(CLI).parent.parent / "share/kicad/demos/multichannel/multichannel_mixer.kicad_pcb"
SCALE = 1_000_000
SECTIONS = ("violations", "unconnected_items", "schematic_parity")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def copy_project(source, folder):
    # Keep project-relative sheet names and libraries. Never copy other boards or backups.
    for suffix in (".kicad_sch", ".kicad_pro"):
        require(source.with_suffix(suffix).is_file(), f"Missing sibling {suffix}")
    folder.mkdir()
    for file in source.parent.rglob("*"):
        if folder in file.parents:
            continue
        relative = file.relative_to(source.parent)
        if any(s.startswith(".") or s.endswith("-backups") for s in relative.parts):
            continue
        if file not in (source,source.with_suffix(".kicad_pro"),source.with_suffix(".kicad_dru")) and file.suffix not in {
            ".kicad_sch", ".kicad_mod", ".kicad_sym", ".lib"
        } and file.name not in ("fp-lib-table", "sym-lib-table"):
            continue
        if file.is_file():
            require(file.resolve().is_relative_to(source.parent), "External project file")
            dst = folder / relative
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, dst)
    return folder / source.name


def check(path):
    start = time.perf_counter()
    report = path.parent / "drc.json"
    report.unlink(missing_ok=True)
    result = subprocess.run([CLI, "pcb", "drc", "--format", "json", "--refill-zones",
                             "--all-track-errors", "--schematic-parity", "-o", str(report), str(path)],
                            capture_output=True, timeout=300)
    require(result.returncode == 0 and report.is_file(), str(result.stderr[-800:]))
    data = json.loads(report.read_bytes())
    require(all(isinstance(data.get(s), list) for s in SECTIONS), "Incomplete DRC report")
    return data, round(time.perf_counter() - start, 3)


def findings(data):
    # Compare identities with multiplicity. A different violation of the same type still counts.
    return Counter((s, f["severity"], f["type"], f["description"],
                    tuple(sorted((i.get("uuid", ""), str(i.get("pos", ""))) for i in f["items"])))
                   for s in SECTIONS for f in data[s])


def geometry(path):
    board = pcbnew.LoadBoard(str(path))
    require(board is not None, "KiCad could not read board")
    items = {}
    for t in board.GetTracks():
        uid = t.m_Uuid.AsString()
        require(uid not in items, "Duplicate copper UUID")
        kind = t.GetClass()
        items[uid] = dict(net=t.GetNetname(), layer=t.GetLayerName(), kind=kind,
                          locked=bool(t.IsLocked() or t.GetParentGroup()),
                          width=t.GetWidth(t.TopLayer()) if kind == "PCB_VIA" else t.GetWidth(),
                          start=tuple(t.GetStart()), end=tuple(t.GetEnd()), length=round(t.GetLength()),
                          through=kind == "PCB_VIA" and t.GetViaType() == pcbnew.VIATYPE_THROUGH)
    return items


def metrics(items, data, seconds):
    vias = sum(t["kind"] == "PCB_VIA" for t in items.values())
    return dict(vias=vias, tracks=len(items)-vias, length_mm=sum(t["length"] for t in items.values())/SCALE,
                locked_or_grouped=sum(t["locked"] for t in items.values()),
                drc_seconds=seconds, **{s: len(data[s]) for s in SECTIONS},
                by_type=dict(Counter(f"{s}/{f['severity']}/{f['type']}" for s in SECTIONS for f in data[s])))


def point(pair):
    require(len(pair) == 2 and all(type(v) in (float, int) and math.isfinite(v) for v in pair),
            "Expected [x_mm, y_mm]")
    return tuple(round(v*SCALE) for v in pair)


def patch(raw, items, plan):
    """Only splice explicitly named top-level objects. Never round-trip the whole board."""
    edits = plan["edits"]
    require(edits and plan["net"] and plan["net"] not in plan.get("protected_nets", []), "Empty or protected target")
    require(sha256(raw).hexdigest() == plan["sha256"], "Stale board")
    blocks = {}
    for match in re.finditer(rb'(?ms)^\t\((?:segment|via)\b.*?^\t\)\r?$', raw):
        uid = re.search(rb'\(uuid "([0-9a-f-]+)"\)', match[0])
        if uid:
            key = uid[1].decode()
            require(key not in blocks, "Ambiguous UUID")
            blocks[key] = match
    changes = []
    for uid, points in edits.items():
        t = items[uid]
        require(t["net"] == plan["net"] and not t["locked"], f"Out of scope or locked: {uid}")
        require(t["kind"] == "PCB_TRACK" or (t["through"] and points == []), "Unsupported copper")
        block = blocks[uid]
        require(isinstance(points, list) and len(points) != 1, "Use [] to remove or supply a polyline")
        coords = [point(p) for p in points]
        pieces = []
        for index, (a, b) in enumerate(zip(coords, coords[1:])):
            require(a != b, "Zero length segment")
            piece = block[0]
            for name, pos in (("start", a), ("end", b)):
                xy = " ".join(f"{n/SCALE:.6f}" for n in pos)
                piece, count = re.subn(rb'\(' + name.encode() + rb' [^()]+\)', f"({name} {xy})".encode(), piece)
                require(count == 1, "Unexpected segment format")
            if index:
                piece = piece.replace(uid.encode(), str(uuid.uuid4()).encode())
            pieces.append(piece)
        changes.append((block.start(), block.end(), b"\n".join(pieces)))
    for start, end, replacement in sorted(changes, reverse=True):
        raw = raw[:start] + replacement + raw[end:]
    return raw


def evaluate(path, plan, baseline, items):
    raw = path.read_bytes()
    candidate = patch(raw, items, plan)
    path.write_bytes(candidate)
    after = geometry(path)
    for uid, old in items.items():
        if uid not in plan["edits"]:
            require(after.get(uid) == old, "Unrequested geometry change")
    data, elapsed = check(path)
    new = findings(data) - findings(baseline)
    result = metrics(after, data, elapsed)
    old = metrics(items, baseline, 0)
    objective = plan["objective"]
    require(objective in (*SECTIONS[:2], "vias", "length_mm", "tracks"), "Unknown objective")
    accepted = not new and result[objective] < old[objective]
    if objective in ("vias", "length_mm", "tracks"):
        accepted = accepted and result["vias"] <= old["vias"] and result["length_mm"] <= old["length_mm"] + 0.000001
    return dict(accepted=accepted, objective=objective, after=result, new_findings=list(new.elements())[:10],
                new_count=sum(new.values()), edits=list(plan["edits"]))


def mm(pos):
    return [v/SCALE for v in pos]


def proposals(items, raw, net, data=None):
    """Index endpoints once. Propose exact collinear merges and short axial gap repairs."""
    require(net, "Choose one exact net")
    ends = defaultdict(list)
    for uid, t in items.items():
        if t["net"] == net and t["kind"] == "PCB_TRACK" and not t["locked"]:
            for a, b in ((t["start"], t["end"]), (t["end"], t["start"])):
                ends[t["layer"], t["width"], a].append((uid, b))
    digest = sha256(raw).hexdigest()
    for finding in (data or {}).get("violations", []):
        if finding["type"] == "via_dangling":
            for entry in finding["items"]:
                uid = entry["uuid"]
                t = items.get(uid)
                if t and t["net"] == net and t["through"] and not t["locked"]:
                    yield dict(net=net, sha256=digest, objective="vias", edits={uid:[]})
    lines = defaultdict(list)
    for (layer, width, p), group in ends.items():
        if len(group) == 2:
            (u, a), (v, b) = group
            cross = (a[0]-p[0])*(b[1]-p[1]) - (a[1]-p[1])*(b[0]-p[0])
            dot = sum((x-z)*(y-z) for x,y,z in zip(a,b,p))
            if u != v and not cross and dot < 0:
                yield dict(net=net, sha256=digest, objective="tracks", edits={u:[mm(a),mm(b)], v:[]})
        elif len(group) == 1:
            uid, other = group[0]
            for axis in (0, 1):
                if p[1-axis] == other[1-axis]:
                    lines[layer,width,axis,p[1-axis]].append((p[axis], p, uid, other))
    for (_, _, axis, _), row in lines.items():
        row.sort()
        for (x,p,u,a), (y,q,v,b) in zip(row, row[1:]):
            if a[axis] < x < y < b[axis] and y-x <= 2*SCALE:
                yield dict(net=net, sha256=digest, objective="unconnected_items", edits={u:[mm(a),mm(q)]})


def benchmark(path, baseline, items):
    # Straight existing signal trace on the KiCad 10 mixer. Introduce a 1 mm open.
    uid = "eca8cec0-67fd-4798-bda1-5905be28677f"
    t = items[uid]
    original = path.read_bytes()
    a, b = map(mm, (t["start"], t["end"]))
    require(a[0] == b[0] and a[1]-b[1] > 4, "Unexpected mixer revision")
    mid = (a[1]+b[1])/2
    broken = patch(original, items, dict(net=t["net"], sha256=sha256(original).hexdigest(),
                   edits={uid:[a,[a[0],mid+0.5],[a[0],mid-0.5],b]}))
    split = geometry_after_write(path, broken)
    gap = next(
        u for u in split.keys()-items.keys() if split[u]["length"] == SCALE)
    broken = patch(broken, split, dict(net=t["net"], sha256=sha256(broken).hexdigest(), edits={gap:[]}))
    damaged = geometry_after_write(path, broken)
    report, elapsed = check(path)
    require(len(report["unconnected_items"]) > len(baseline["unconnected_items"]), "Defect not detected")
    results = dict(damaged=metrics(damaged, report, elapsed))
    for label, objective in (("repair","unconnected_items"), ("optimize","tracks")):
        current = geometry(path)
        plan = next(p for p in proposals(current, path.read_bytes(), t["net"])
                    if (damaged.keys()-items.keys()) & p["edits"].keys() and p["objective"] == objective)
        results[label] = evaluate(path, plan, report, current)
        require(results[label]["accepted"], f"{label} failed: {results[label]}")
        report = json.loads((path.parent / "drc.json").read_bytes())
    require(findings(baseline) == findings(report), "Baseline findings changed")
    def normalized(t):
        return (t["kind"], t["net"], t["width"], t["layer"], sorted((t["start"], t["end"])))
    require(sorted(map(normalized, items.values())) == sorted(map(normalized, geometry(path).values())), "Geometry mismatch")
    return results


def geometry_after_write(path, raw):
    path.write_bytes(raw)
    return geometry(path)


def choose(path, plans, baseline, items):
    """Compare alternatives against the same immutable input and retain only the best pass."""
    raw = path.read_bytes()
    require(isinstance(plans, list) and plans, "Supply at least one plan")
    require(len({(p["net"],p["objective"]) for p in plans}) == 1, "Compare one net and objective at a time")
    best = None
    trials = []
    for index, plan in enumerate(plans):
        path.write_bytes(raw)
        result = evaluate(path,plan,baseline,items)
        after = result["after"]
        score = (after[result["objective"]],after["vias"],after["length_mm"],after["tracks"])
        trials.append(dict(index=index, accepted=result["accepted"], score=score, new_count=result["new_count"]))
        if result["accepted"] and (best is None or score < best[0]):
            best = (score, index, result, path.read_bytes(), (path.parent/"drc.json").read_bytes())
    if best is None:
        path.write_bytes(raw)
        return dict(result, trials=trials, selected=None)
    _, index, result, candidate, report = best
    path.write_bytes(candidate)
    (path.parent/"drc.json").write_bytes(report)
    return dict(result, trials=trials, selected=index)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board", type=Path, nargs="?", default=DEMO)
    parser.add_argument("--net")
    parser.add_argument("--benchmark", action="store_true")
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    source = args.board.resolve(strict=True)
    require(source.suffix == ".kicad_pcb", "Expected .kicad_pcb")
    require(not args.benchmark or (source == DEMO.resolve() and not args.plan), "Benchmark uses the demo only")
    require(not args.out or (args.plan and not args.out.exists()), "Use --out with --plan and a new folder")
    with tempfile.TemporaryDirectory() as d:
        path = copy_project(source, Path(d)/"project")
        raw = path.read_bytes()
        items = geometry(path)
        data, elapsed = check(path)
        results = dict(kicad=pcbnew.GetBuildVersion(), board=source.name, sha256=sha256(raw).hexdigest(),
                       baseline=metrics(items,data,elapsed))
        if args.benchmark:
            results.update(benchmark(path, data, items))
        elif args.plan:
            plan = json.loads(args.plan.read_bytes())
            results.update(choose(path,plan if isinstance(plan,list) else [plan],data,items))
            if args.out and results["accepted"]:
                require(source.read_bytes() == raw, "Source changed during evaluation")
                shutil.copytree(path.parent,args.out)
                results["candidate"] = str(args.out/path.name)
        elif args.net:
            results["items"] = {u:t for u,t in items.items() if t["net"] == args.net}
            results["proposals"] = list(proposals(items,raw,args.net,data))
        print(json.dumps(results,indent=2))
        return 0 if results.get("accepted", True) else 2


if __name__ == "__main__":
    sys.exit(main())
