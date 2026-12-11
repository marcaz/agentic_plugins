#!/usr/bin/env python3
"""Place a staggered grid of stitching vias for a net (default GND).

A via lands only where the net's own pour exists (after refill) on EVERY layer that carries a
pour of that net, and it keeps clear of existing vias, plated holes and of tracks on layers
where the net has no pour. Existing copper is never moved.

Usage: python3 stitch.py IN OUT [--net GND] [--pitch 2.0] [--via 0.45] [--drill 0.2] [--margin 0.2]
"""
import argparse, sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pcbnew
from shapely.geometry import Point, LineString
from shapely.ops import unary_union
from common import *

ap = argparse.ArgumentParser(); ap.add_argument('src'); ap.add_argument('dst')
ap.add_argument('--net', default='GND'); ap.add_argument('--pitch', type=float, default=2.0)
ap.add_argument('--via', type=float, default=0.45); ap.add_argument('--drill', type=float, default=0.2)
ap.add_argument('--margin', type=float, default=0.2)
a = ap.parse_args()
b = pcbnew.LoadBoard(a.src); pcbnew.ZONE_FILLER(b).Fill(b.Zones()); mm = pcbnew.FromMM
net = b.GetNetsByName()[a.net]; clr = netclass_clearance(a.src); VR = a.via / 2
fill = {}
for z in b.Zones():
    if z.GetNetname() != a.net or z.GetIsRuleArea(): continue
    for l in copper_ids(b):
        if z.IsOnLayer(l): fill.setdefault(l, []).append(sps_to_shapely(z.GetFilledPolysList(l)))
if not fill: sys.exit('no pours for net ' + a.net)
ok = None
for l, gs in fill.items():
    g = unary_union(gs).buffer(-(VR + a.margin)); ok = g if ok is None else ok.intersection(g)
keep = []
for t in b.GetTracks():
    if t.GetClass() == 'PCB_VIA':
        keep.append(Point(t.GetPosition().x / S, t.GetPosition().y / S).buffer(t.GetWidth(pcbnew.F_Cu) / 2 / S + VR + 0.15))
    elif t.GetLayer() not in fill:
        keep.append(LineString([(t.GetStart().x / S, t.GetStart().y / S), (t.GetEnd().x / S, t.GetEnd().y / S)]).buffer(t.GetWidth() / 2 / S + VR + max(clr(t.GetNetname()), 0.1) + 0.02))
for fp in b.GetFootprints():
    for p in fp.Pads():
        if p.GetDrillSize().x > 0: keep.append(Point(p.GetPosition().x / S, p.GetPosition().y / S).buffer(max(p.GetSize().x, p.GetSize().y) / 2 / S + VR + 0.2))
        elif any(l not in fill and p.IsOnLayer(l) for l in (pcbnew.F_Cu, pcbnew.B_Cu)):
            ps = pcbnew.SHAPE_POLY_SET(); p.TransformShapeToPolygon(ps, p.GetLayer(), 0, 5000, pcbnew.ERROR_INSIDE)
            keep.append(sps_to_shapely(ps).buffer(VR + 0.15))
if keep: ok = ok.difference(unary_union(keep))
minx, miny, maxx, maxy = ok.bounds; n = 0; y = miny; row = 0
while y <= maxy:
    x = minx + (row % 2) * a.pitch / 2
    while x <= maxx:
        if ok.contains(Point(x, y)):
            v = pcbnew.PCB_VIA(b); v.SetPosition(pcbnew.VECTOR2I(mm(x), mm(y))); v.SetWidth(mm(a.via)); v.SetDrill(mm(a.drill))
            v.SetViaType(pcbnew.VIATYPE_THROUGH); v.SetNet(net); b.Add(v); n += 1
        x += a.pitch
    y += a.pitch * 0.866; row += 1
pcbnew.ZONE_FILLER(b).Fill(b.Zones()); pcbnew.SaveBoard(a.dst, b); print('stitch vias', n)
