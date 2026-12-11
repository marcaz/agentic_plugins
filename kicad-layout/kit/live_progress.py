#!/usr/bin/env python3
"""Estimate live progress of a running KiCadRoutingTools route.py pass from its log.

Stages (fraction of the pass): main net loop 0-55 %, phase 3 55-65 %, final reconciliation 65-70 %,
plane finalize 70-85 %, KiCad-oracle rechecks 85-98 %, summary written 100 %.
Usage: python3 live_progress.py ROUTE.log [--pid-alive] > live.json
"""
import re, sys, json, os, time, subprocess
log = sys.argv[1]
t = open(log, errors='replace').read()
running = subprocess.run(['pgrep', '-f', 'py_router/route.py'], capture_output=True).returncode == 0
lines = t.splitlines()
def last(pat):
    for i in range(len(lines) - 1, -1, -1):
        if re.search(pat, lines[i]): return i, lines[i]
    return None, None
frac, stage = 0.0, 'starting'
m_total = re.search(r'^Routing (\d+) nets', t, re.M); total = int(m_total.group(1)) if m_total else None
i_main, l_main = last(r'^\[(\d+)/(\d+)\] Routing ')
i_p3, _ = last(r'^Phase 3 order'); i_rec, _ = last(r'^Final reconciliation'); i_pf, _ = last(r'^Plane finalize')
i_or, l_or = last(r'KiCad-oracle recheck round (\d+)'); i_sum, _ = last(r'^JSON_SUMMARY_MIN')
if i_main is not None:
    k, n = map(int, re.match(r'^\[(\d+)/(\d+)\]', l_main).groups()); frac = 0.55 * k / max(n, 1); stage = f'routing nets {k}/{n}'
if i_p3 is not None and (i_main is None or i_p3 > i_main):
    order = [x.strip() for x in lines[i_p3].split(':', 1)[1].split(',') if x.strip()]
    pos = {n: k for k, n in enumerate(order)}; done = 0
    for l in lines[i_p3 + 1:]:
        m = re.match(r'^(\S.*) \(net \d+\):\s*$', l)
        if m and m.group(1) in pos: done = max(done, pos[m.group(1)])
    n3 = max(len(order), 1); frac = 0.55 + 0.10 * min(done, n3) / n3; stage = f'phase 3: multi-pin nets {min(done, n3)}/{n3}'
if i_rec is not None: frac, stage = 0.67, 'final reconciliation'
if i_pf is not None: frac, stage = 0.75, 'plane finalize (GND/3V3 taps)'
if i_or is not None:
    r = int(re.search(r'round (\d+)', l_or).group(1)); frac, stage = min(0.97, 0.86 + 0.04 * r), f'KiCad-oracle recheck round {r}'
if i_sum is not None: frac, stage = 1.0, 'pass finished'
fails = len(re.findall(r'ROUTE FAILED', t))
out = dict(frac=round(frac, 3), stage=stage, running=running and i_sum is None, total_nets=total,
           route_failed_attempts=fails, log_lines=len(lines), at=time.strftime('%H:%M:%S'), at_epoch=int(time.time()))
print(json.dumps(out))
