#!/usr/bin/env python3
"""Wide-path check for high-current rails.

Builds per-net connectivity using ONLY copper at least --min-width wide (plus pours, vias and
plated pads) and reports, for each rail, whether each source part reaches each load part.

Usage: python3 paths.py BOARD --rails rails.json [--min-width 0.5] [--json out.json]
rails.json: {"VBAT": {"from": ["D5","D6"], "to": ["C39","Q6"], "amps": 2.0, "desc": "..."}, ...}
Also writes per-rail copper totals (pour area per layer, widest track, vias) when --summary is given.
"""
import argparse, sys, os, json, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pcbnew
from shapely.geometry import Point, LineString
from common import *

ap = argparse.ArgumentParser(); ap.add_argument('board'); ap.add_argument('--rails', required=True)
ap.add_argument('--min-width', type=float, default=0.5); ap.add_argument('--json'); ap.add_argument('--summary')
a = ap.parse_args()
R = json.load(open(a.rails))
b = pcbnew.LoadBoard(a.board); pcbnew.ZONE_FILLER(b).Fill(b.Zones()); LY = copper_ids(b)
def check(net, src, dst):
    items = []; vg = []
    for f in b.GetFootprints():
        for p in f.Pads():
            if p.GetNetname() != net: continue
            grp = []
            for l in LY:
                if p.IsOnLayer(l):
                    ps = pcbnew.SHAPE_POLY_SET(); p.TransformShapeToPolygon(ps, l, 0, 1000, pcbnew.ERROR_INSIDE)
                    grp.append(len(items)); items.append((l, sps_to_shapely(ps), f.GetReference()))
            vg.append(grp)
    for t in b.GetTracks():
        if t.GetNetname() != net: continue
        if t.GetClass() == 'PCB_VIA':
            g = Point(t.GetPosition().x / S, t.GetPosition().y / S).buffer(t.GetWidth(pcbnew.F_Cu) / 2 / S)
            vg.append(list(range(len(items), len(items) + len(LY)))); items += [(l, g, '') for l in LY]
        elif t.GetWidth() / S >= a.min_width - 1e-6:
            items.append((t.GetLayer(), LineString([(t.GetStart().x / S, t.GetStart().y / S), (t.GetEnd().x / S, t.GetEnd().y / S)]).buffer(t.GetWidth() / 2 / S), ''))
    for z in b.Zones():
        if z.GetNetname() == net and not z.GetIsRuleArea():
            for l in LY:
                if z.IsOnLayer(l): items.append((l, sps_to_shapely(z.GetFilledPolysList(l)), ''))
    par = list(range(len(items)))
    def fd(i):
        while par[i] != i: par[i] = par[par[i]]; i = par[i]
        return i
    for g in vg:
        for k in g[1:]: par[fd(k)] = fd(g[0])
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if items[i][0] == items[j][0] and items[i][1].intersects(items[j][1]): par[fd(i)] = fd(j)
    comp = collections.defaultdict(set)
    for i, (l, g, ref) in enumerate(items):
        if ref: comp[ref].add(fd(i))
    ok, bad = 0, []
    for s in src:
        for d in dst:
            if s in comp and d in comp and comp[s] & comp[d]: ok += 1
            else: bad.append(f'{s}->{d}')
    return dict(ok=ok, bad=bad)
out = {n: check(n, r['from'], r['to']) for n, r in R.items()}
for n, r in out.items(): print(n, 'ok', r['ok'], 'open', r['bad'])
if a.json: json.dump(out, open(a.json, 'w'), indent=1)
if a.summary:
    summ = []
    for n, r in R.items():
        segs = [t for t in b.GetTracks() if t.GetClass() != 'PCB_VIA' and t.GetNetname() == n]
        pour = collections.Counter()
        for z in b.Zones():
            if z.GetNetname() == n and not z.GetIsRuleArea():
                for l in LY:
                    if z.IsOnLayer(l): pour[b.GetStandardLayerName(l)] += z.GetFilledPolysList(l).Area() / 1e12
        summ.append(dict(net=n, desc=r.get('desc', ''), amps=r.get('amps'), plane=r.get('plane', False), tracks=len(segs),
                         wmax=round(max([t.GetWidth() / S for t in segs], default=0), 2), pour={k: round(v, 1) for k, v in pour.items() if v > 0.05},
                         vias=sum(1 for t in b.GetTracks() if t.GetClass() == 'PCB_VIA' and t.GetNetname() == n)))
    json.dump(summ, open(a.summary, 'w'), indent=1)
