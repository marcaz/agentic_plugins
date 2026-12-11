#!/usr/bin/env python3
"""Build the live layer-monitor page from a monitor directory.

Writes OUT_DIR/<name>.html (data embedded, so it renders complete offline) and OUT_DIR/data.json
(the same data). The published page polls data.json every 15 s and re-renders when its "version"
changes, so updating a running monitor = re-run this + republish data.json and new img/ files.

Usage: python3 build_page.py MONITOR_DIR --config config.json --out OUT_DIR/page.html
config.json keys (all optional): title, meta, intro, status, stackup_note, rules_note, reference_step,
  steps (ordered ids), layer_roles, layer_short, layer_details, review [html], extra_chips, path_waivers,
  px_per_mm (default 20). rails.json / paths.json in MONITOR_DIR/data are included when present.
"""
import argparse, json, os, datetime, shutil
here = os.path.dirname(os.path.abspath(__file__))
ap = argparse.ArgumentParser(); ap.add_argument('mon'); ap.add_argument('--config'); ap.add_argument('--out', required=True)
ap.add_argument('--copy-images', action='store_true', help='copy MONITOR_DIR/img next to the page')
ap.add_argument('--live', help='live.json from live_progress.py, attached to the phase with auto=routing')
a = ap.parse_args()
C = json.load(open(a.config)) if a.config else {}
order = C.get('steps') or json.load(open(f'{a.mon}/data/index.json'))
steps = []
for s in order:
    p = f'{a.mon}/data/{s}.json'
    if os.path.exists(p):
        d = json.load(open(p)); d['stamp'] = str(int(os.path.getmtime(p))); steps.append(d)
opt = lambda n: json.load(open(f'{a.mon}/data/{n}.json')) if os.path.exists(f'{a.mon}/data/{n}.json') else None
now = datetime.datetime.now()
if a.live and os.path.exists(a.live):
    lv = json.load(open(a.live))
    for ph in C.get('progress', {}).get('phases', []):
        if ph.get('auto') == 'routing': ph['live'] = lv
C.setdefault('updated', now.strftime('%Y-%m-%d %H:%M:%S'))
data = dict(version=now.strftime('%Y%m%d%H%M%S%f'), steps=steps, rails=opt('rails'), paths=opt('paths'), replays=opt('replays') or [], config=C)
blob = json.dumps(data, separators=(',', ':'))
t = open(f'{here}/page_template.html').read().replace('/*TITLE*/', C.get('title', 'Layer Monitor'))
js = open(f'{here}/page_script.js').read().replace('/*DATA*/null', blob)
os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
open(a.out, 'w').write(t.replace('/*SCRIPT*/', js))
open(os.path.join(os.path.dirname(os.path.abspath(a.out)), 'data.json'), 'w').write(blob)
if a.copy_images:
    dst = os.path.join(os.path.dirname(os.path.abspath(a.out)), 'img'); os.makedirs(dst, exist_ok=True)
    for f in os.listdir(f'{a.mon}/img'): shutil.copy2(f'{a.mon}/img/{f}', dst)
print(a.out, 'version', data['version'])
