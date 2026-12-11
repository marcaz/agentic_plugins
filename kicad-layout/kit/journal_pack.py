#!/usr/bin/env python3
"""Pack a streaming copper journal (traced_route.py) into a compact replay for the layer monitor.

Writes MON/replay/<id>/index.json + chunk_NNNN.json. Safe to re-run while the pass is still
running (live follow): complete chunks are left untouched, the tail chunk is rewritten.

Usage: python3 journal_pack.py JOURNAL.jsonl MON_DIR --id pass6 --label "6L route pass" \
          --board BOARD.kicad_pcb [--backdrop-step p2_fanout6] [--chunk 2500]
Event row: [seq, t_ms, kind_i, net_i, addS, addV, delS, delV]
  S = flat [x1,y1,x2,y2,w,layer, ...]  (x/y in 0.01 mm from the board bbox origin, w in 0.001 mm)
  V = flat [x,y,d, ...]                (0.01 mm, d = pad diameter in 0.01 mm)
"""
import argparse, json, os
ap = argparse.ArgumentParser()
ap.add_argument('journal'); ap.add_argument('mon'); ap.add_argument('--id', required=True); ap.add_argument('--label', required=True)
ap.add_argument('--board', required=True); ap.add_argument('--backdrop-step', default=''); ap.add_argument('--chunk', type=int, default=2500)
ap.add_argument('--note', default='')
a = ap.parse_args()
import pcbnew
b = pcbnew.LoadBoard(a.board); bb = b.GetBoardEdgesBoundingBox()
ox, oy = bb.GetX() / 1e6, bb.GetY() / 1e6
bbox = [round(ox, 4), round(oy, 4), round(bb.GetWidth() / 1e6, 4), round(bb.GetHeight() / 1e6, 4)]
Q = lambda v, o: int(round((v - o) * 100))
lines = []
for l in open(a.journal):
    try: lines.append(json.loads(l))
    except Exception: pass   # the tail line may be half-written while live
hdr = next((x for x in lines if x['type'] == 'header'), {})
layers = hdr.get('layers', [])
evs = [x for x in lines if x['type'] == 'ev']
t0 = evs[0]['t'] if evs else (hdr.get('t') or 0)
kinds, nets = [], []
ki, ni = {}, {}
def idx(tab, m, v):
    if v not in m: m[v] = len(tab); tab.append(v)
    return m[v]
rows = []
for e in evs:
    S = lambda k: [c for r in e.get(k, []) for c in (Q(r[0], ox), Q(r[1], oy), Q(r[2], ox), Q(r[3], oy), int(round(r[4] * 1000)), r[5])]
    V = lambda k: [c for r in e.get(k, []) for c in (Q(r[0], ox), Q(r[1], oy), int(round(r[2] * 100)))]
    rows.append([e['seq'], int(round((e['t'] - t0) * 1000)), idx(kinds, ki, e.get('event', '?')), idx(nets, ni, e.get('net_name', str(e.get('net', '')))),
                 S('add_s'), V('add_v'), S('del_s'), V('del_v')])
out = os.path.join(a.mon, 'replay', a.id); os.makedirs(out, exist_ok=True)
chunks = []
for k in range(0, len(rows), a.chunk):
    part = rows[k:k + a.chunk]; fn = f'chunk_{k // a.chunk:04d}.json'; p = os.path.join(out, fn)
    blob = json.dumps(part, separators=(',', ':'))
    if not (os.path.exists(p) and os.path.getsize(p) == len(blob)): open(p, 'w').write(blob)
    chunks.append(dict(f=fn, s0=part[0][0], s1=part[-1][0], t0=part[0][1], t1=part[-1][1], n=len(part)))
end = next((x for x in lines if x['type'] == 'end'), None)
stages = [dict(seq=x['seq'], t=int(round((x['t'] - t0) * 1000)), label=x['label']) for x in lines if x['type'] == 'stage']
n_add = sum(len(r[4]) // 6 + len(r[5]) // 3 for r in rows); n_del = sum(len(r[6]) // 6 + len(r[7]) // 3 for r in rows)
index = dict(id=a.id, chunk_size=a.chunk, label=a.label, note=a.note, layers=layers, bbox=bbox, backdrop_step=a.backdrop_step, kinds=kinds, nets=nets,
             n=len(rows), t_end=rows[-1][1] if rows else 0, live=end is None, rc=end.get('rc') if end else None,
             stages=stages, chunks=chunks, adds=n_add, dels=n_del, updated=int(__import__('time').time()))
json.dump(index, open(os.path.join(out, 'index.json'), 'w'), separators=(',', ':'))
reg_p = os.path.join(a.mon, 'data', 'replays.json')
reg = json.load(open(reg_p)) if os.path.exists(reg_p) else []
reg = [r for r in reg if r['id'] != a.id] + [dict(id=a.id, label=a.label, index=f'replay/{a.id}/index.json', n=len(rows), live=index['live'],
                                                  updated=index['updated'], backdrop_step=a.backdrop_step)]
json.dump(reg, open(reg_p, 'w'), indent=1)
print(json.dumps(dict(id=a.id, events=len(rows), chunks=len(chunks), live=index['live'], adds=n_add, dels=n_del,
                      bytes=sum(os.path.getsize(os.path.join(out, c['f'])) for c in chunks))))
