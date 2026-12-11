"""Parse a KiCad s-expression netlist (kicad-cli sch export netlist --format kicadsexpr)."""
import sexpdata
S = sexpdata.Symbol
def _f(n, k): return [c for c in n if isinstance(c, list) and c and c[0] == S(k)]
def _v(n, k):
    r = _f(n, k); return str(r[0][1]) if r else None
def load(path):
    d = sexpdata.loads(open(path, encoding='utf-8').read())
    comps = {}
    for c in _f(_f(d, 'components')[0], 'comp'):
        sp = _f(c, 'sheetpath')[0]
        props = {str(p[1][1]): str(p[2][1]) for p in _f(c, 'property') if len(p) > 2}
        ts = _f(c, 'tstamps')
        comps[_v(c, 'ref')] = dict(value=_v(c, 'value'), fp=_v(c, 'footprint') or '', sheet=_v(sp, 'names'),
                                   sheet_ts=_v(sp, 'tstamps'), ts=str(ts[0][1]) if ts else None, props=props,
                                   description=_v(c, 'description') or '')
    padnet = {}
    for n in _f(_f(d, 'nets')[0], 'net'):
        nm = _v(n, 'name')
        for nd in _f(n, 'node'): padnet[(_v(nd, 'ref'), _v(nd, 'pin'))] = nm
    return comps, padnet
