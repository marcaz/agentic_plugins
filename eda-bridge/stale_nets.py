"""Stale copper-net detection. Pure functions, no I/O.

Board model (shared by the offline backup reader and the live bridge):
    {"lines":[{id,net,layer,x1,y1,x2,y2,width}], "arcs":[same], "vias":[{id,net,x,y,diameter}],
     "teardrops":[{id,net,layer,refs}], "pours":[{id,net,layer,name}],
     "pads":[{des,num,net,x,y,w,h,layer}]}
Coordinates in mil. Pad layer 12 = multi-layer (through-hole).
Schematic side: {"pins": {des: {num: {"net": ...}}}} as returned by netlist_check.parse().
"""
import math
from collections import defaultdict

MULTI_LAYER = 12
EPS = 0.5  # mil, endpoint coincidence


class _DSU:
    def __init__(self):
        self.p = {}

    def find(self, a):
        self.p.setdefault(a, a)
        while self.p[a] != a:
            self.p[a] = self.p[self.p[a]]
            a = self.p[a]
        return a

    def union(self, a, b):
        self.p[self.find(a)] = self.find(b)


def _near(ax, ay, bx, by, r):
    return (ax - bx) ** 2 + (ay - by) ** 2 <= r * r


def _pad_hits(x, y, layer, pad):
    if pad["layer"] not in (layer, MULTI_LAYER) and layer is not None:
        return False
    return _in_pad(x, y, pad, EPS)


def _in_pad(x, y, pad, margin):
    """Point inside the pad's (rotated) bounding rectangle, grown by margin."""
    a = math.radians(pad.get("angle") or 0)
    dx, dy = x - pad["x"], y - pad["y"]
    u = dx * math.cos(a) + dy * math.sin(a)
    v = -dx * math.sin(a) + dy * math.cos(a)
    return abs(u) <= (pad.get("w") or 0) / 2 + margin and abs(v) <= (pad.get("h") or 0) / 2 + margin


def _sch_net_of(sch_pins):
    return {(des, str(num)): (info.get("net") or "") for des, pins in sch_pins.items() for num, info in pins.items()}


def pad_mismatches(model, sch_pins):
    """PCB pad nets that differ from schematic pin nets. Auto ($) nets compared by membership."""
    sch = _sch_net_of(sch_pins)
    pcb = {(p["des"], str(p["num"])): p["net"] for p in model["pads"] if p.get("des")}

    def groups(m):
        g = defaultdict(set)
        for k, n in m.items():
            if n:
                g[n].add(k)
        return g

    gs, gp = groups(sch), groups(pcb)
    out = []
    for k in sorted(set(sch) | set(pcb)):
        a, b = sch.get(k), pcb.get(k)
        if a is None or b is None:
            out.append({"pad": f"{k[0]}.{k[1]}", "schematic": a, "pcb": b, "why": "missing on one side"})
            continue
        if a.startswith("$") or b.startswith("$"):
            same = (gs.get(a, {k}) if a else {k}) == (gp.get(b, {k}) if b else {k})
        else:
            same = a == b
        if not same:
            out.append({"pad": f"{k[0]}.{k[1]}", "schematic": a, "pcb": b, "why": "net differs"})
    return out


def _islands(lines, vias):
    """Group copper items of one net into connected islands."""
    dsu = _DSU()
    pts = []  # (key, x, y, layer or None for via)
    for l in lines:
        dsu.find(("L", l["id"]))
        pts.append((("L", l["id"]), l["x1"], l["y1"], l["layer"]))
        pts.append((("L", l["id"]), l["x2"], l["y2"], l["layer"]))
    for v in vias:
        dsu.find(("V", v["id"]))
    for i in range(len(pts)):
        ki, xi, yi, li = pts[i]
        for j in range(i + 1, len(pts)):
            kj, xj, yj, lj = pts[j]
            if ki != kj and li == lj and _near(xi, yi, xj, yj, EPS):
                dsu.union(ki, kj)
        for v in vias:
            if _near(xi, yi, v["x"], v["y"], v["diameter"] / 2 + EPS):
                dsu.union(ki, ("V", v["id"]))
    groups = defaultdict(list)
    for k in dsu.p:
        groups[dsu.find(k)].append(k)
    return list(groups.values())


def find_stale(model, sch_pins):
    """Return report dict: pad_mismatches, stale (per net, per island), empty_nets."""
    sch_nets = {info.get("net") for pins in sch_pins.values() for info in pins.values() if info.get("net")}
    pad_nets = {p["net"] for p in model["pads"] if p["net"]}
    copper = defaultdict(lambda: {"lines": [], "arcs": [], "vias": [], "teardrops": [], "pours": []})
    for kind in ("lines", "arcs", "vias", "teardrops", "pours"):
        for item in model.get(kind, []):
            if item["net"]:
                copper[item["net"]][kind].append(item)

    incomplete = [k for k, v in model.get("coverage", {}).items() if v["state"] != "complete"]
    if model.get("source", {}).get("kind") == "historical":
        incomplete.append("historical data requires live confirmation")
    stale, renamed = [], []
    for net, items in sorted(copper.items()):
        if net in sch_nets and net in pad_nets:
            continue
        reason = "not in schematic" if net not in sch_nets else "no pad on this net"
        entry = {"net": net, "reason": reason, "islands": [], "pours": [p["id"] for p in items["pours"]]}
        by_id = {("L", l["id"]): l for l in items["lines"]}
        by_id.update({("V", v["id"]): v for v in items["vias"]})
        for isl in _islands(items["lines"], items["vias"]):
            touched = defaultdict(list)
            for k in isl:
                it = by_id[k]
                if k[0] == "L":
                    ends = [(it["x1"], it["y1"], it["layer"]), (it["x2"], it["y2"], it["layer"])]
                else:
                    ends = [(it["x"], it["y"], None)]
                for x, y, layer in ends:
                    for p in model["pads"]:
                        if p["net"] and (_pad_hits(x, y, layer, p) if layer is not None
                                         else _in_pad(x, y, p, it["diameter"] / 2)):
                            touched[p["net"]].append(f'{p["des"] or "pad"}.{p["num"]}')
            ids = {"lines": sorted(k[1] for k in isl if k[0] == "L"), "vias": sorted(k[1] for k in isl if k[0] == "V")}
            ids_set = set(ids["lines"]) | set(ids["vias"])
            tds = sorted(t["id"] for t in items["teardrops"] if ids_set & {ref for ref in t.get("refs", []) if isinstance(ref, str)})
            nets_touched = {n: sorted(set(v)) for n, v in touched.items()}
            if len(nets_touched) == 1:
                status, target = ("unverified", None) if incomplete else ("fixable", next(iter(nets_touched)))
            elif not nets_touched:
                status, target = "floating", None
            else:
                status, target = "short", None
            entry["islands"].append({"status": status, "target": target, "touches": nets_touched,
                                     "lines": ids["lines"], "vias": ids["vias"], "teardrops": tds})
        if items["arcs"]:
            entry["arcs"] = [a["id"] for a in items["arcs"]]
        # Pads on the PCB carry this name too and every island only touches its own net: the net was
        # renamed after the netlist was exported (pad membership is still checked by pad_mismatches).
        if net in pad_nets and entry["islands"] and all(i["target"] == net for i in entry["islands"]):
            renamed.append(net)
            continue
        stale.append(entry)

    used = set(copper) | pad_nets
    empty = sorted(n for n in model.get("nets", []) if n and n not in used and n not in sch_nets)
    return {"incomplete": incomplete, "pad_mismatches": pad_mismatches(model, sch_pins), "stale": stale, "empty_nets": empty,
            "newer_than_netlist": renamed}


def format_report(rep, source=""):
    out = []
    if rep.get("incomplete"):
        out.append("INCOMPLETE: " + ", ".join(rep["incomplete"]))
    if source:
        out.append(f"Source: {source}")
    pm = rep["pad_mismatches"]
    out.append(f"Pad mismatches: {len(pm)}" + ("  -> run Import Netlist / Update PCB" if pm else ""))
    for m in pm[:50]:
        out.append(f"  {m['pad']}: schematic={m['schematic']} pcb={m['pcb']} ({m['why']})")
    out.append(f"Stale copper nets: {len(rep['stale'])}")
    for s in rep["stale"]:
        out.append(f"  {s['net']} ({s['reason']})")
        for i, isl in enumerate(s["islands"], 1):
            touch = ", ".join(f"{n} [{' '.join(p)}]" for n, p in isl["touches"].items()) or "no pads"
            count = "unknown" if rep.get("incomplete") else len(isl["teardrops"])
            fix = f"-> {isl['target']}" if isl["target"] else f"-> {isl['status'].upper()}, manual"
            out.append(f"    island {i}: {len(isl['lines'])} tracks, {len(isl['vias'])} vias, "
                       f"{count} teardrops; touches {touch} {fix}")
        if s["pours"]:
            out.append(f"    pours on this net: {len(s['pours'])} -> change pour net by hand or `retag`")
        if s.get("arcs"):
            out.append(f"    arcs on this net: {len(s['arcs'])} (not islanded; included by `retag`)")
    if rep["empty_nets"] and not rep.get("incomplete"):
        out.append(f"Empty nets (harmless): {', '.join(rep['empty_nets'])}")
    if rep.get("newer_than_netlist"):
        out.append("Net names on the PCB that the netlist export does not have yet (copper and pads agree; "
                   f"re-export the schematic netlist): {', '.join(rep['newer_than_netlist'])}")
    if not pm and not rep["stale"] and not rep.get("incomplete"):
        out.append("CLEAN")
    return "\n".join(out)
