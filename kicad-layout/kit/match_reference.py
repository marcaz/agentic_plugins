#!/usr/bin/env python3
"""Match schematic parts to the footprints of a proven reference board.

Designators often differ between a schematic and an older (e.g. Altium-imported) board, so parts
are matched per footprint name by an assignment on: pins whose net names agree (sheet prefix and
case ignored), equal value, and equal designator (tie-break). The mapping is then verified by
comparing net PARTITIONS (which pads share a net), which is name-independent.

Usage: python3 match_reference.py NETLIST REF_BOARD --out map.json [--sheet MCU] [--exclude-sheet Power]
Output: {"map": {sch_ref: board_ref}, "splits": [...], "merges": [...], "unmatched_sch": [...], "unmatched_board": [...]}
Ambiguous groups (identical parts on auto-named nets) show up as splits/merges: resolve them by
what else sits on those nets and edit the map; re-run with --verify-only map.json.
"""
import argparse, sys, os, re, json, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np, pcbnew
from scipy.optimize import linear_sum_assignment
import netlist

ap = argparse.ArgumentParser(); ap.add_argument('netlist'); ap.add_argument('ref'); ap.add_argument('--out', required=True)
ap.add_argument('--sheet', default=''); ap.add_argument('--exclude-sheet', default=''); ap.add_argument('--verify-only')
a = ap.parse_args()
comps, padnet = netlist.load(a.netlist)
norm = lambda n: re.sub(r'^/[^/]*/', '', n or '').lower()
sch = [r for r, c in comps.items() if a.sheet in (c['sheet'] or '') and not (a.exclude_sheet and a.exclude_sheet in (c['sheet'] or ''))]
b = pcbnew.LoadBoard(a.ref)
fps = [f for f in b.GetFootprints() if f.GetReference() and not (a.exclude_sheet and a.exclude_sheet in f.GetSheetfile())]
pf = {f.GetReference(): f for f in fps}
def pp(f): return {p.GetNumber(): norm(p.GetNetname()) for p in f.Pads() if p.GetNumber()}
groups = collections.defaultdict(lambda: ([], []))
for r in sch: groups[comps[r]['fp'].split(':')[-1]][0].append(r)
for f in fps: groups[f.GetFPID().GetLibItemName().wx_str()][1].append(f)
if a.verify_only:
    mp = json.load(open(a.verify_only))['map']
else:
    mp = {}
    for name, (sr, fl) in groups.items():
        if not sr or not fl: continue
        C = np.zeros((len(sr), len(fl)))
        for i, r in enumerate(sr):
            sp = {p: norm(n) for (rr, p), n in padnet.items() if rr == r}
            for j, f in enumerate(fl):
                q = pp(f)
                C[i, j] = -(10 * sum(1 for k, v in sp.items() if v and not v.startswith('unconnected') and q.get(k) == v)
                            + 3 * ((comps[r]['value'] or '').lower() == (f.GetValue() or '').lower()) + 0.5 * (r == f.GetReference()))
        for i, j in zip(*linear_sum_assignment(C)): mp[sr[i]] = fl[j].GetReference()
    # refinement: learn board-net -> schematic-net by majority vote, re-assign with translated names
    for it in range(6):
        vote = collections.defaultdict(collections.Counter)
        for s, p in mp.items():
            for q in pf[p].Pads():
                if (s, q.GetNumber()) in padnet: vote[q.GetNetname()][padnet[(s, q.GetNumber())]] += 1
        bns = [bn for bn in vote if bn]; sns = sorted({s for c in vote.values() for s in c})
        bsize = collections.Counter(q.GetNetname() for p in mp.values() for q in pf[p].Pads())
        ssize = collections.Counter(padnet[k] for k in padnet if k[0] in mp)
        si = {s: i for i, s in enumerate(sns)}
        M = np.zeros((len(bns), len(sns)))
        for i, bn in enumerate(bns):
            for s, v in vote[bn].items(): M[i, si[s]] = -v
            # size compatibility for every candidate the net voted for
            for s in vote[bn]: M[i, si[s]] += 0.6 * abs(bsize[bn] - ssize[s])
        tr = {}
        for i, j in zip(*linear_sum_assignment(M)):
            if M[i, j] < 0: tr[bns[i]] = sns[j]
        changed = 0
        for name, (sr, fl) in groups.items():
            if len(sr) < 2 or not fl: continue
            C = np.zeros((len(sr), len(fl)))
            for i, r in enumerate(sr):
                sp = {p: n for (rr, p), n in padnet.items() if rr == r}
                for j, f in enumerate(fl):
                    C[i, j] = -(10 * sum(1 for q in f.Pads() if q.GetNumber() in sp and tr.get(q.GetNetname()) == sp[q.GetNumber()])
                                + 3 * ((comps[r]['value'] or '').lower() == (f.GetValue() or '').lower()) + 0.5 * (r == f.GetReference()))
            for i, j in zip(*linear_sum_assignment(C)):
                if mp.get(sr[i]) != fl[j].GetReference(): changed += 1
                mp[sr[i]] = fl[j].GetReference()
        if not changed: break
def partition_check(mp):
    m = collections.defaultdict(collections.Counter)
    for s, p in mp.items():
        for q in pf[p].Pads():
            if (s, q.GetNumber()) in padnet: m[q.GetNetname()][padnet[(s, q.GetNumber())]] += 1
    return m
def reassign(mp, tr):
    for name, (sr, fl) in groups.items():
        if len(sr) < 2 or not fl: continue
        C = np.zeros((len(sr), len(fl)))
        for i, r in enumerate(sr):
            sp = {p: n for (rr, p), n in padnet.items() if rr == r}
            for j, f in enumerate(fl):
                C[i, j] = -(10 * sum(1 for q in f.Pads() if q.GetNumber() in sp and tr.get(q.GetNetname()) == sp[q.GetNumber()])
                            + 3 * ((comps[r]['value'] or '').lower() == (f.GetValue() or '').lower()) + 0.5 * (r == f.GetReference()))
        for i, j in zip(*linear_sum_assignment(C)): mp[sr[i]] = fl[j].GetReference()
# ambiguity repair: nets that still split/merge form small clusters; try every translation of each
# cluster, keep the one whose reassignment leaves no split (size-consistent), else the fewest splits
import itertools
if not a.verify_only:
    for _ in range(3):
        m = partition_check(mp)
        bad_b = {n for n, c in m.items() if len(c) > 1 and n}
        if not bad_b: break
        cl_s = sorted({s for n in bad_b for s in m[n]}); cl_b = sorted({n for n, c in m.items() if n and any(s in cl_s for s in c)})
        if len(cl_b) > 7 or len(cl_s) > 7 or len(cl_b) != len(cl_s): break
        base = {n: c.most_common(1)[0][0] for n, c in m.items() if n}
        best = None
        for perm in itertools.permutations(cl_s):
            tr = dict(base); tr.update(dict(zip(cl_b, perm)))
            trial = dict(mp); reassign(trial, tr)
            nb = sum(1 for n, c in partition_check(trial).items() if len(c) > 1 and n)
            if best is None or nb < best[0]: best = (nb, trial)
            if nb == 0: break
        mp = best[1]
m = collections.defaultdict(collections.Counter)
for s, p in mp.items():
    for q in pf[p].Pads():
        if (s, q.GetNumber()) in padnet: m[q.GetNetname()][padnet[(s, q.GetNumber())]] += 1
splits = [[n, dict(c)] for n, c in m.items() if len(c) > 1 and n]
inv = collections.defaultdict(set)
for n, c in m.items():
    for x in c:
        if not x.startswith('unconnected'): inv[x].add(n)
merges = [[x, sorted(v)] for x, v in inv.items() if len(v) > 1]
res = dict(map=mp, splits=splits, merges=merges, unmatched_sch=sorted(set(sch) - set(mp)), unmatched_board=sorted(set(pf) - set(mp.values())))
json.dump(res, open(a.out, 'w'), indent=1)
print(f"matched {len(mp)}  renamed {sum(1 for s,p in mp.items() if s!=p)}  splits {len(splits)}  merges {len(merges)}  unmatched sch {len(res['unmatched_sch'])} board {len(res['unmatched_board'])}")
for s in splits[:10]: print('  split', s)
