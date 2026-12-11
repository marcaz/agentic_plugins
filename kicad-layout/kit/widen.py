#!/usr/bin/env python3
"""Clearance-aware widening of routed tracks on selected nets.

Each segment on a target net grows to the largest candidate width (<= its target) that keeps
net-class clearance (+margin) to every other-net pad, track and via on its layer and stays
inside the board outline minus the edge clearance. Zones refill afterwards, so pours yield.

Usage: python3 widen.py IN.kicad_pcb OUT.kicad_pcb --targets targets.json [--edge 0.3] [--margin 0.02]
targets.json: {"widths": {"VBAT": 0.8, "5V": 0.6, ...},
               "keep_thin": [{"pad": "U11.20", "radius": 1.5}]}   # e.g. Kelvin sense lines
"""
import argparse, sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pcbnew
from shapely.geometry import LineString, Point
from common import *

ap = argparse.ArgumentParser(); ap.add_argument('src'); ap.add_argument('dst'); ap.add_argument('--targets', required=True)
ap.add_argument('--edge', type=float, default=0.3); ap.add_argument('--margin', type=float, default=0.02)
a = ap.parse_args()
cfg = load_json(a.targets); T = cfg['widths']
b = pcbnew.LoadBoard(a.src); clr = netclass_clearance(a.src)
board = board_outline(b).buffer(-a.edge)
L = copper_ids(b); obs = {l: [] for l in L}; segs = []
for fp in b.GetFootprints():
    for p in fp.Pads():
        for l in L:
            if not p.IsOnLayer(l): continue
            if p.GetDrillSize().x == 0 and l not in (pcbnew.F_Cu, pcbnew.B_Cu): continue
            ps = pcbnew.SHAPE_POLY_SET(); p.TransformShapeToPolygon(ps, l, 0, pcbnew.FromMM(0.005), pcbnew.ERROR_INSIDE)
            g = sps_to_shapely(ps)
            if p.GetDrillSize().x > 0: g = g.union(Point(p.GetPosition().x / S, p.GetPosition().y / S).buffer(p.GetDrillSize().x / 2 / S + 0.1))
            obs[l].append([g, p.GetNetname(), None])
for t in b.GetTracks():
    if t.GetClass() == 'PCB_VIA':
        g = Point(t.GetPosition().x / S, t.GetPosition().y / S).buffer(t.GetWidth(pcbnew.F_Cu) / 2 / S)
        for l in L: obs[l].append([g, t.GetNetname(), None])
        continue
    l = t.GetLayer()
    if l not in obs: continue
    ls = LineString([(t.GetStart().x / S, t.GetStart().y / S), (t.GetEnd().x / S, t.GetEnd().y / S)])
    rec = [ls.buffer(t.GetWidth() / 2 / S), t.GetNetname(), t]; obs[l].append(rec); segs.append((t, l, ls, rec))
thin = []
for k in cfg.get('keep_thin', []):
    ref, pad = k['pad'].split('.')
    for fp in b.GetFootprints():
        if fp.GetReference() == ref:
            for p in fp.Pads():
                if p.GetNumber() == pad: thin.append((Point(p.GetPosition().x / S, p.GetPosition().y / S), k.get('radius', 1.5), p.GetNetname()))
cands = sorted({0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.25, 0.2, 0.15} | set(T.values()), reverse=True)
hist = {}
for t, l, ls, rec in sorted([s for s in segs if s[0].GetNetname() in T], key=lambda s: -T[s[0].GetNetname()]):
    n = t.GetNetname(); tgt = T[n]; w0 = t.GetWidth() / S
    if w0 >= tgt - 1e-6 or any(n == tn and ls.distance(pt) < r for pt, r, tn in thin): continue
    near = [o for o in obs[l] if o[1] != n and o is not rec and o[0].distance(ls) < tgt + 0.6]
    best = w0
    for w in [x for x in cands if w0 < x <= tgt]:
        g = ls.buffer(w / 2)
        if board.contains(g) and all(g.distance(o[0]) >= max(clr(n), clr(o[1])) + a.margin for o in near):
            best = w; break
    h = hist.setdefault(n, [0, 0])
    if best > w0: t.SetWidth(pcbnew.FromMM(best)); rec[0] = ls.buffer(best / 2); h[0] += 1
    else: h[1] += 1
pcbnew.ZONE_FILLER(b).Fill(b.Zones()); pcbnew.SaveBoard(a.dst, b)
print('widened / left per net:', hist)
