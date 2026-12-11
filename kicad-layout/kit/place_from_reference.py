#!/usr/bin/env python3
"""Place schematic parts on a target board at the poses they have on a reference board.

Copies each matched reference footprint (geometry, side, rotation), gives it the schematic identity
(reference, value, symbol path, sheet, fields, description) and assigns pad nets from the netlist,
so the result is schematic-linked (Update PCB from Schematic reports no changes for these parts).
Parts already on the target keep their pose but get their identity refreshed.

Usage: python3 place_from_reference.py TARGET OUT NETLIST REF_BOARD MAP.json [--lib LIBNAME] [--lock REF ...]
"""
import argparse, sys, os, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pcbnew, netlist
ap = argparse.ArgumentParser(); ap.add_argument('target'); ap.add_argument('out'); ap.add_argument('netlist'); ap.add_argument('ref'); ap.add_argument('map')
ap.add_argument('--lib', default=''); ap.add_argument('--lock', nargs='*', default=[])
a = ap.parse_args()
comps, padnet = netlist.load(a.netlist)
mp = json.load(open(a.map)); mp = mp.get('map', mp)
src = {f.GetReference(): f for f in pcbnew.LoadBoard(a.ref).GetFootprints() if f.GetReference()}
b = pcbnew.LoadBoard(a.target); nets = dict(b.GetNetsByName())
def net(n):
    if n not in nets: ni = pcbnew.NETINFO_ITEM(b, n); b.Add(ni); nets[n] = ni
    return nets[n]
SKIP = {'Reference', 'Value', 'Footprint', 'Datasheet', 'Description', 'Sheetname', 'Sheetfile', 'ki_fp_filters', 'ki_keywords', 'ki_description'}
def ident(f, s):
    c = comps[s]; f.SetReference(s); f.SetValue(c['value'] or '')
    f.SetPath(pcbnew.KIID_PATH(c['sheet_ts'] + c['ts'])); f.SetSheetname((c['sheet'] or '/').strip('/')); f.SetSheetfile(c['props'].get('Sheetfile', ''))
    if c['description']:
        fld = f.GetField(pcbnew.FIELD_T_DESCRIPTION) if hasattr(pcbnew, 'FIELD_T_DESCRIPTION') else None
        if fld: fld.SetText(c['description'])
    for k, v in c['props'].items():
        if k not in SKIP: f.SetField(k, v); f.GetField(k).SetVisible(False)
    if c['props'].get('dnp') in ('yes', '1'): f.SetDNP(True)
    for p in f.Pads():
        if p.GetNumber() and (s, p.GetNumber()) in padnet: p.SetNet(net(padnet[(s, p.GetNumber())]))
    if s in a.lock: f.SetLocked(True)
have = {f.GetReference(): f for f in b.GetFootprints()}
n = 0
for s, r in mp.items():
    if s in have: ident(have[s], s); continue
    f = pcbnew.FOOTPRINT(src[r])
    if a.lib: f.SetFPID(pcbnew.LIB_ID(a.lib, src[r].GetFPID().GetLibItemName().wx_str()))
    b.Add(f); ident(f, s); n += 1
pcbnew.SaveBoard(a.out, b); print('placed', n, 'refreshed', len(set(mp) & set(have)))
