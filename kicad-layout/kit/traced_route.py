#!/usr/bin/env python3
"""Run a KiCadRoutingTools router script with a *streaming* copper journal.

The plugin's own trace (KICAD_ROUTE_TRACE=1, py_router/route_trace.py) records every track/via
add, rip and restore in call order but only writes it when the run ends. This wrapper runs the
router in-process and mirrors each event to a JSON-lines journal as it happens, adding wall-clock
time, plus stage markers taken from the router's own console output. The router is not modified.

Usage:
  python3 traced_route.py --journal pass.jsonl --krt ~/krt -- py_router/route.py IN.kicad_pcb OUT.kicad_pcb [route args...]
Journal lines:
  {"type":"header","t":..,"layers":[...],"argv":[...]}
  {"type":"ev","t":..,"seq":..,"event":"route","net":..,"net_name":"..","add_s":[[x1,y1,x2,y2,w,li]],"add_v":[[x,y,d,drill,a,b]],"del_s":..,"del_v":..}
  {"type":"stage","t":..,"seq":..,"label":"phase 3"}
  {"type":"end","t":..,"seq":..,"rc":0}
"""
import argparse, io, json, os, re, runpy, sys, threading, time

ap = argparse.ArgumentParser()
ap.add_argument('--journal', required=True)
ap.add_argument('--krt', default=os.path.expanduser('~/krt'))
ap.add_argument('script'); ap.add_argument('args', nargs=argparse.REMAINDER)
a = ap.parse_args()
args = [x for x in a.args if x != '--']
os.environ['KICAD_ROUTE_TRACE'] = '1'
script = a.script if os.path.isabs(a.script) else os.path.join(a.krt, a.script)
sys.path.insert(0, os.path.dirname(script)); sys.path.insert(0, a.krt)

out = open(a.journal, 'w', buffering=1)
lock = threading.Lock()
state = {'seq': 0, 'last_flush': 0.0}
def write(obj):
    with lock:
        out.write(json.dumps(obj, separators=(',', ':')) + '\n')

class StreamingEvents(list):
    def append(self, ev):
        super().append(ev)
        state['seq'] = ev.get('seq', state['seq'])
        rec = {'type': 'ev', 't': round(time.time(), 3)}; rec.update(ev); write(rec)

import route_trace  # noqa: E402  (the plugin's module)
_orig_init = route_trace.RouteTrace.__init__
def _init(self, layers):
    _orig_init(self, layers)
    self.events = StreamingEvents()
    write({'type': 'header', 't': round(time.time(), 3), 'layers': list(layers), 'argv': [a.script] + args})
route_trace.RouteTrace.__init__ = _init

STAGES = [(r'^Routing \d+ single-ended', 'main loop'), (r'^Phase 3 order', 'phase 3: multi-pin nets'),
          (r'^Final reconciliation', 'final reconciliation'), (r'^Plane finalize', 'plane finalize'),
          (r'KiCad-oracle recheck round (\d+)', 'oracle recheck'), (r'^Routing complete', 'routing complete'),
          (r'^SUMMARY', 'summary')]
class Tee(io.TextIOBase):
    def __init__(self, base): self.base, self.buf = base, ''
    def write(self, s):
        self.base.write(s); self.buf += s
        while '\n' in self.buf:
            line, self.buf = self.buf.split('\n', 1)
            for pat, label in STAGES:
                m = re.search(pat, line)
                if m:
                    write({'type': 'stage', 't': round(time.time(), 3), 'seq': state['seq'],
                           'label': label + (f' {m.group(1)}' if m.groups() else ''), 'line': line[:160]})
                    break
        return len(s)
    def flush(self): self.base.flush()
sys.stdout = Tee(sys.stdout)
sys.argv = [script] + args
rc = 0
try:
    runpy.run_path(script, run_name='__main__')
except SystemExit as e:
    rc = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
finally:
    sys.stdout.flush(); write({'type': 'end', 't': round(time.time(), 3), 'seq': state['seq'], 'rc': rc}); out.close()
sys.exit(rc)
