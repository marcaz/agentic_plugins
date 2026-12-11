#!/usr/bin/env python3
"""Create pours (planes, islands, fills) from a JSON plan, then refill.

Usage: python3 pours.py IN OUT --plan pours.json [--replace]
pours.json: [{"net":"GND","layer":"In1.Cu","shape":"full","priority":0,"clearance":0.2,"name":"L2_GND"},
             {"net":"12V","layer":"In4.Cu","shape":[[x,y],...],"priority":1,"clearance":0.3}, ...]
"full" = board bounding box + 1 mm (KiCad clips to the outline). --replace removes existing zones
with the same name first. Islands are removed; pads connect solid.
"""
import argparse, json
import pcbnew
ap = argparse.ArgumentParser(); ap.add_argument('src'); ap.add_argument('dst'); ap.add_argument('--plan', required=True); ap.add_argument('--replace', action='store_true')
a = ap.parse_args(); plan = json.load(open(a.plan))
b = pcbnew.LoadBoard(a.src); mm = pcbnew.FromMM; nets = b.GetNetsByName()
bb = b.GetBoardEdgesBoundingBox(); x0, y0, x1, y1 = bb.GetX()/1e6-1, bb.GetY()/1e6-1, bb.GetRight()/1e6+1, bb.GetBottom()/1e6+1
lid = lambda n: {'F.Cu': pcbnew.F_Cu, 'B.Cu': pcbnew.B_Cu}.get(n) or getattr(pcbnew, n.replace('.', '_'))
if a.replace:
    names = {p.get('name') for p in plan}
    for z in list(b.Zones()):
        if z.GetZoneName() in names: b.Remove(z)
for p in plan:
    z = pcbnew.ZONE(b); z.SetLayer(lid(p['layer'])); z.SetNet(nets[p['net']])
    pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)] if p['shape'] == 'full' else p['shape']
    o = z.Outline(); o.NewOutline()
    for x, y in pts: o.Append(mm(x), mm(y))
    z.SetAssignedPriority(p.get('priority', 0)); z.SetLocalClearance(mm(p.get('clearance', 0.2))); z.SetMinThickness(mm(p.get('min_width', 0.2)))
    z.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL); z.SetZoneName(p.get('name', f"{p['net']}_{p['layer']}"))
    z.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_ALWAYS); b.Add(z)
pcbnew.ZONE_FILLER(b).Fill(b.Zones()); pcbnew.SaveBoard(a.dst, b); print('pours', len(plan))
