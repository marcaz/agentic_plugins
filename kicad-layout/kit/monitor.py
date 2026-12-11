#!/usr/bin/env python3
"""Snapshot a KiCad board for the layer monitor.

Renders every copper layer (with outline, and fab outlines on the outer layers),
collects per-layer copper statistics, runs KiCad DRC (zones refilled) and writes
<out>/data/<step>.json plus <out>/img/<step>_<layer>.png.

Usage: python3 monitor.py BOARD --out DIR --step ID --label "Name" [--note "..."] [--ref]
Needs KiCad 10 (kicad-cli + pcbnew python), rsvg-convert, Pillow.
"""
import argparse, os, json, re, subprocess, tempfile, collections
import pcbnew
from PIL import Image

PALETTE = ['#e5484d', '#3fb68b', '#d9a514', '#b659d6', '#30a3c9', '#e07b39', '#8fb339', '#4f7cff',
           '#d6588f', '#4fb3a9', '#c9a227', '#7a6ff0']
COSMETIC = {'silk_overlap', 'silk_over_copper', 'text_thickness', 'text_height', 'padstack',
            'lib_footprint_mismatch', 'lib_footprint_issues', 'silk_edge_clearance',
            'nonmirrored_text_on_back_layer'}

def copper_stack(b):
    n = b.GetCopperLayerCount()
    ids = [pcbnew.F_Cu] + [getattr(pcbnew, f'In{i}_Cu') for i in range(1, n - 1)] + [pcbnew.B_Cu]
    out = []
    for k, lid in enumerate(ids):
        std = b.GetStandardLayerName(lid) if hasattr(b, 'GetStandardLayerName') else pcbnew.LayerName(lid)
        user = b.GetLayerName(lid)
        col = PALETTE[k] if k < n - 1 else PALETTE[7]
        out.append(dict(id=std, lid=lid, user=user if user != std else '', idx=k + 1,
                        type=pcbnew.LAYER.ShowType(b.GetLayerType(lid)) if hasattr(pcbnew, 'LAYER') else '', color=col))
    return out

def stackup_from_file(path):
    t = open(path, encoding='utf-8').read()
    m = re.search(r'\(stackup\n(.*?)\n\t\t\)', t, re.S)
    rows = []
    if not m:
        return rows
    for lm in re.finditer(r'\(layer "([^"]+)"(.*?)\n\t\t\t\)', m.group(1), re.S):
        name, body = lm.group(1), lm.group(2)
        g = lambda k: (re.search(r'\(%s "?([^")]+)"?\)' % k, body) or [None, None])[1]
        rows.append(dict(name=name, type=g('type'), thickness=g('thickness'), epsilon_r=g('epsilon_r'), material=g('material')))
    return rows

def render(board, layers, color, out, px_per_mm):
    d = tempfile.mkdtemp(); svg = os.path.join(d, 'a.svg')
    subprocess.run(['kicad-cli', 'pcb', 'export', 'svg', '--mode-single', '-l', ','.join(layers),
                    '--exclude-drawing-sheet', '--page-size-mode', '2', '--black-and-white',
                    '--drill-shape-opt', '2', '-o', svg, board], capture_output=True)
    t = open(svg).read().replace('#000000', color).replace('#FFFFFF', '#0e1311')
    open(svg, 'w').write(t)
    subprocess.run(['rsvg-convert', '-z', str(px_per_mm / 3.7795), '-o', out, svg], check=True)
    return out

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('board'); ap.add_argument('--out', required=True); ap.add_argument('--step', required=True)
    ap.add_argument('--label', required=True); ap.add_argument('--note', default='')
    ap.add_argument('--px-per-mm', type=float, default=20); ap.add_argument('--no-drc', action='store_true'); ap.add_argument('--no-refill', action='store_true')
    ap.add_argument('--nozone-only', action='store_true', help='only (re)render the zones-off images into an existing step')
    a = ap.parse_args()
    os.makedirs(f'{a.out}/img', exist_ok=True); os.makedirs(f'{a.out}/data', exist_ok=True)
    b = pcbnew.LoadBoard(a.board)
    if not a.no_refill:
        # render and measure what KiCad would show after a zone refill, on a temp copy
        pcbnew.ZONE_FILLER(b).Fill(b.Zones())
        tmpb = os.path.join(tempfile.mkdtemp(), os.path.basename(a.board))
        for ext in ('.kicad_pro', '.kicad_dru'):
            sib = os.path.splitext(a.board)[0] + ext
            if os.path.exists(sib):
                open(os.path.splitext(tmpb)[0] + ext, 'w').write(open(sib).read())
        pcbnew.SaveBoard(tmpb, b); src_board = a.board; a.board = tmpb
    stack = copper_stack(b)
    tmp = tempfile.mkdtemp()
    def render_set(board_path, suffix):
        e = render(board_path, ['Edge.Cuts'], '#8a948f', tmp + '/e.png', a.px_per_mm)
        out = {}
        for L in stack:
            cu = render(board_path, [L['id']], L['color'], tmp + '/c.png', a.px_per_mm)
            layers = [cu, e]
            if L['id'] in ('F.Cu', 'B.Cu'):
                layers.insert(0, render(board_path, ['F.Fab' if L['id'] == 'F.Cu' else 'B.Fab'], '#56605b', tmp + '/f.png', a.px_per_mm))
            base = Image.new('RGBA', Image.open(e).size, (14, 19, 17, 255))
            for p in layers:
                im = Image.open(p).convert('RGBA')
                if im.size != base.size: im = im.resize(base.size)
                base.alpha_composite(im)
            if L['id'] == 'B.Cu': base = base.transpose(Image.FLIP_LEFT_RIGHT)
            fn = f"img/{a.step}{suffix}_{L['id'].replace('.', '_')}.png"
            base.convert('RGB').save(os.path.join(a.out, fn), optimize=True)
            out[L['id']] = fn
        return out
    def nozone_board():
        b2 = pcbnew.LoadBoard(a.board)
        for z in list(b2.Zones()): b2.Remove(z)
        p = os.path.join(tempfile.mkdtemp(), 'nozone.kicad_pcb'); pcbnew.SaveBoard(p, b2); return p
    if a.nozone_only:
        dp = f'{a.out}/data/{a.step}.json'; data = json.load(open(dp))
        data['images_nozone'] = render_set(nozone_board(), '_nz'); json.dump(data, open(dp, 'w'), indent=1)
        print(json.dumps(dict(step=a.step, nozone=len(data['images_nozone'])))); return
    images = render_set(a.board, '')
    images_nz = render_set(nozone_board(), '_nz')
    byid = {L['lid']: L['id'] for L in stack}
    stats = {L['id']: dict(tracks=0, length=0.0, zones=0, zone_area=0.0, pads=0) for L in stack}
    vias = 0; vsz = collections.Counter()
    for t in b.GetTracks():
        if t.GetClass() == 'PCB_VIA':
            vias += 1; vsz[f"{t.GetWidth(pcbnew.F_Cu)/1e6:.2f}/{t.GetDrillValue()/1e6:.2f}"] += 1; continue
        L = byid.get(t.GetLayer())
        if L: stats[L]['tracks'] += 1; stats[L]['length'] += t.GetLength() / 1e6
    for z in b.Zones():
        if z.GetIsRuleArea(): continue
        for lid, L in byid.items():
            if z.IsOnLayer(lid):
                stats[L]['zones'] += 1
                try: stats[L]['zone_area'] += z.GetFilledPolysList(lid).Area() / 1e12
                except Exception: pass
    for fp in b.GetFootprints():
        for p in fp.Pads():
            for lid, L in byid.items():
                if p.IsOnLayer(lid): stats[L]['pads'] += 1
    for L in stats.values(): L['length'] = round(L['length'], 1); L['zone_area'] = round(L['zone_area'], 1)
    drc, unc, unc_nets = {}, None, {}
    if not a.no_drc:
        rpt = tempfile.mktemp(suffix='.json')
        subprocess.run(['kicad-cli', 'pcb', 'drc', '--format', 'json', '--severity-error', '--severity-warning',
                        '--refill-zones', '-o', rpt, a.board], capture_output=True)
        dj = json.load(open(rpt))
        drc = dict(collections.Counter(v['type'] for v in dj.get('violations', [])))
        unc = len(dj.get('unconnected_items', []))
        c = collections.Counter()
        for u in dj.get('unconnected_items', []):
            for it in u.get('items', [])[:1]:
                m = re.search(r'\[([^\]]+)\]', it.get('description', ''))
                if m: c[m.group(1)] += 1
        unc_nets = dict(c.most_common(60))
    real = {k: v for k, v in drc.items() if k not in COSMETIC}
    data = dict(step=a.step, label=a.label, note=a.note, images=images, images_nozone=images_nz, stats=stats, vias=vias,
                via_sizes=dict(vsz), drc=drc, real=real, cosm=sum(v for k, v in drc.items() if k in COSMETIC),
                unconnected=unc, unconnected_by_net=unc_nets, parts=len(list(b.GetFootprints())),
                copper_layers=[{k: v for k, v in L.items() if k != 'lid'} for L in stack],
                stackup=stackup_from_file(a.board))
    data['board'] = os.path.basename(src_board if not a.no_refill else a.board)
    json.dump(data, open(f'{a.out}/data/{a.step}.json', 'w'), indent=1)
    idx_p = f'{a.out}/data/index.json'
    idx = json.load(open(idx_p)) if os.path.exists(idx_p) else []
    if a.step not in idx: idx.append(a.step)
    json.dump(idx, open(idx_p, 'w'))
    print(json.dumps(dict(step=a.step, vias=vias, unconnected=unc, real=real, parts=data['parts'])))

if __name__ == '__main__':
    main()
