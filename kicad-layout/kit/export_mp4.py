#!/usr/bin/env python3
"""Render a routing replay (journal_pack.py output) to MP4 on the server, with ffmpeg.

Same picture as the page's player: the pre-pass board image (zones off) as backdrop, current copper
in layer colours, the last events highlighted (white = laid, amber = restored, red = ripped up).

Usage: python3 export_mp4.py MON_DIR PASS_ID OUT.mp4 [--layer all|F.Cu|In2.Cu...] [--seconds 30]
                              [--fps 30] [--width 1920] [--clock even|real]
"""
import argparse, json, os, subprocess
from PIL import Image, ImageDraw, ImageFont

ap = argparse.ArgumentParser()
ap.add_argument('mon'); ap.add_argument('pass_id'); ap.add_argument('out')
ap.add_argument('--layer', default='all'); ap.add_argument('--seconds', type=float, default=30); ap.add_argument('--fps', type=int, default=30)
ap.add_argument('--width', type=int, default=1920); ap.add_argument('--clock', default='even', choices=['even', 'real'])
a = ap.parse_args()
R = os.path.join(a.mon, 'replay', a.pass_id)
idx = json.load(open(os.path.join(R, 'index.json')))
ev = []
for c in idx['chunks']: ev += json.load(open(os.path.join(R, c['f'])))
step = json.load(open(os.path.join(a.mon, 'data', idx['backdrop_step'] + '.json'))) if idx.get('backdrop_step') else None
layers = idx['layers']; cols = {}
for L in (step or {}).get('copper_layers', []): cols[L['id']] = L['color']
PAL = ['#e5484d', '#3fb68b', '#d9a514', '#b659d6', '#30a3c9', '#e07b39', '#8fb339', '#4f7cff']
col = lambda li: cols.get(layers[li], PAL[min(li, 7)] if li < len(layers) - 1 else '#4f7cff')
lid = 'F.Cu' if a.layer == 'all' else a.layer
bg = None
if step:
    imgs = step.get('images_nozone') or step['images']
    if lid in imgs: bg = Image.open(os.path.join(a.mon, imgs[lid])).convert('RGB')
bgW, bgH = (bg.size if bg else (1040, 740))
sc_img = bgW / idx['bbox'][2]                      # image px per mm
W = a.width - a.width % 2; bar = 60; s = min(W / bgW, 10_000); H = int(round(bgH * s / 2)) * 2 + bar
single = a.layer != 'all'; li0 = layers.index(a.layer) if single else -1; flip = a.layer == 'B.Cu'
k = sc_img / 100 * s
X = (lambda v: W - v * k) if flip else (lambda v: v * k)
Y = lambda v: v * k
base = Image.new('RGB', (W, H), (14, 19, 17))
if bg:
    b2 = bg.resize((W, H - bar)); base.paste(Image.blend(Image.new('RGB', b2.size, (14, 19, 17)), b2, 0.35) if not single else b2, (0, 0))
try: font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf', max(14, W // 64))
except Exception: font = ImageFont.load_default()
segs, vias, erased = {}, {}, {}
def apply(e):
    _, _, _, _, aS, aV, dS, dV = e
    for j in range(0, len(dS), 6):
        key = tuple(dS[j:j + 4]) + (dS[j + 5],)
        if key in segs: del segs[key]
        else: erased[key] = dS[j:j + 6]
    for j in range(0, len(dV), 3): vias.pop((dV[j], dV[j + 1]), None)
    for j in range(0, len(aS), 6):
        key = tuple(aS[j:j + 4]) + (aS[j + 5],); segs[key] = aS[j:j + 6]; erased.pop(key, None)
    for j in range(0, len(aV), 3): vias[(aV[j], aV[j + 1])] = aV[j:j + 3]
def line(d, g, fill, extra=0):
    w = max(1, int(round(g[4] / 1000 * sc_img * s + extra)))
    d.line([(X(g[0]), Y(g[1])), (X(g[2]), Y(g[3]))], fill=fill, width=w)
def stage_at(seq):
    lab = ''
    for st in idx.get('stages', []):
        if st['seq'] <= seq: lab = st['label']
    return lab
N = int(a.seconds * a.fps); applied = 0
ff = subprocess.Popen(['ffmpeg', '-y', '-loglevel', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{W}x{H}', '-r', str(a.fps), '-i', '-',
                       '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-preset', 'medium', '-crf', '20', '-movflags', '+faststart', a.out], stdin=subprocess.PIPE)
tend = idx.get('t_end', 1) or 1
for i in range(N):
    if a.clock == 'real':
        tt = i / max(N - 1, 1) * tend; pos = next((q for q, e in enumerate(ev) if e[1] > tt), len(ev))
    else: pos = round(i / max(N - 1, 1) * len(ev))
    while applied < pos: apply(ev[applied]); applied += 1
    im = base.copy(); d = ImageDraw.Draw(im)
    if single:
        for g in erased.values():
            if g[5] == li0: line(d, g, (14, 19, 17), 2)
    order = [li0] if single else list(range(len(layers)))[::-1]
    for li in order:
        c = col(li)
        for g in segs.values():
            if g[5] == li: line(d, g, c)
    for v in vias.values():
        r = v[2] / 200 * sc_img * s; d.ellipse([X(v[0]) - r, Y(v[1]) - r, X(v[0]) + r, Y(v[1]) + r], fill=(201, 210, 205))
    for q in range(max(0, pos - 12), pos):
        e = ev[q]; kind = idx['kinds'][e[2]]
        for j in range(0, len(e[4]), 6):
            g = e[4][j:j + 6]
            if not single or g[5] == li0: line(d, g, '#ffb86b' if kind == 'restore' else '#ffffff', 2)
        for j in range(0, len(e[6]), 6):
            g = e[6][j:j + 6]
            if not single or g[5] == li0: line(d, g, '#ff5d5d', 2)
    d.rectangle([0, H - bar, W, H], fill=(14, 19, 17))
    e = ev[pos - 1] if pos else None
    d.text((16, H - bar + 18), f"{idx['label']} · {'all layers' if not single else a.layer} · event {pos}/{len(ev)} · {stage_at(e[0]) if e else ''}", fill=(201, 210, 205), font=font)
    ff.stdin.write(im.tobytes())
ff.stdin.close(); ff.wait()
print(a.out, os.path.getsize(a.out), 'bytes')
