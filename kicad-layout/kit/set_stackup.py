#!/usr/bin/env python3
"""Set a board's copper layer count, layer names/types and physical stackup from a JSON spec.

Existing single-layer zones can be moved between layers (e.g. when going 6 -> 8 layers).
Usage: python3 set_stackup.py IN OUT --spec stackup.json
stackup.json:
{"copper": [{"layer":"F.Cu","type":"signal"}, {"layer":"In1.Cu","type":"power","name":"L2_GND"}, ...],   # top->bottom
 "dielectric": [{"type":"prepreg","thickness":0.1,"er":4.1}, ...],   # len(copper)-1 entries, top->bottom
 "copper_thickness": 0.035, "mask": 0.01, "finish": "ENIG",
 "move_zones": {"In3.Cu":"In4.Cu", "In4.Cu":"In6.Cu"}}
"""
import argparse, json, re
import pcbnew
ap = argparse.ArgumentParser(); ap.add_argument('src'); ap.add_argument('dst'); ap.add_argument('--spec', required=True)
a = ap.parse_args(); sp = json.load(open(a.spec))
b = pcbnew.LoadBoard(a.src)
lid = lambda n: {'F.Cu': pcbnew.F_Cu, 'B.Cu': pcbnew.B_Cu}.get(n) or getattr(pcbnew, n.replace('.', '_'))
zs = [(z, list(z.GetLayerSet().Seq())) for z in b.Zones()]
b.SetCopperLayerCount(len(sp['copper']))
mv = {lid(k): lid(v) for k, v in sp.get('move_zones', {}).items()}
for z, ls in zs:
    if len(ls) == 1 and ls[0] in mv: z.SetLayer(mv[ls[0]])
pcbnew.SaveBoard(a.dst, b)
t = open(a.dst, encoding='utf-8').read()
for c in sp['copper']:
    nm = f' "{c["name"]}"' if c.get('name') else ''
    t = re.sub(r'\((\d+) "%s" [^\n]*\)' % re.escape(c['layer']), lambda m: f'({m.group(1)} "{c["layer"]}" {c.get("type","signal")}{nm})', t, count=1)
cu = sp.get('copper_thickness', 0.035); mask = sp.get('mask', 0.01)
L = lambda n, body: f'\t\t\t(layer "{n}"\n{body}\t\t\t)\n'
st = '\t\t(stackup\n' + L('F.SilkS', '\t\t\t\t(type "Top Silk Screen")\n') + L('F.Paste', '\t\t\t\t(type "Top Solder Paste")\n') + L('F.Mask', f'\t\t\t\t(type "Top Solder Mask")\n\t\t\t\t(thickness {mask})\n')
for i, c in enumerate(sp['copper']):
    st += L(c['layer'], f'\t\t\t\t(type "copper")\n\t\t\t\t(thickness {c.get("thickness", cu)})\n')
    if i < len(sp['dielectric']):
        d = sp['dielectric'][i]
        st += L(f'dielectric {i+1}', f'\t\t\t\t(type "{d["type"]}")\n\t\t\t\t(thickness {d["thickness"]})\n\t\t\t\t(material "{d.get("material","FR4")}")\n\t\t\t\t(epsilon_r {d.get("er",4.4)})\n\t\t\t\t(loss_tangent {d.get("loss",0.02)})\n')
st += L('B.Mask', f'\t\t\t\t(type "Bottom Solder Mask")\n\t\t\t\t(thickness {mask})\n') + L('B.Paste', '\t\t\t\t(type "Bottom Solder Paste")\n') + L('B.SilkS', '\t\t\t\t(type "Bottom Silk Screen")\n')
st += f'\t\t\t(copper_finish "{sp.get("finish","ENIG")}")\n\t\t\t(dielectric_constraints no)\n\t\t)\n'
if '(stackup' in t: t = re.sub(r'\t\t\(stackup\n.*?\n\t\t\)\n', lambda m: st, t, count=1, flags=re.S)
else: t = t.replace('\t(setup\n', '\t(setup\n' + st, 1)
tot = 2 * mask + sum(c.get('thickness', cu) for c in sp['copper']) + sum(d['thickness'] for d in sp['dielectric'])
t = re.sub(r'\(general\n\t\t\(thickness [0-9.]+\)', f'(general\n\t\t(thickness {tot:.4f})', t, count=1)
open(a.dst, 'w', encoding='utf-8').write(t); print(f'{len(sp["copper"])} layers, {tot:.3f} mm')
