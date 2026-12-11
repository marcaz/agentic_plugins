"""Shared helpers for the kicad_layout_kit tools (KiCad 10 pcbnew + shapely)."""
import json, os, fnmatch
import pcbnew
from shapely.geometry import Polygon
from shapely.ops import unary_union
S = 1e6

def copper_ids(b):
    n = b.GetCopperLayerCount()
    return [pcbnew.F_Cu] + [getattr(pcbnew, f'In{i}_Cu') for i in range(1, n - 1)] + [pcbnew.B_Cu]

def std_name(b, lid):
    return b.GetStandardLayerName(lid)

def sps_to_shapely(ps):
    out = []
    for i in range(ps.OutlineCount()):
        o = ps.Outline(i)
        holes = [[(ps.Hole(i, h).CPoint(k).x / S, ps.Hole(i, h).CPoint(k).y / S) for k in range(ps.Hole(i, h).PointCount())]
                 for h in range(ps.HoleCount(i))]
        out.append(Polygon([(o.CPoint(k).x / S, o.CPoint(k).y / S) for k in range(o.PointCount())], holes).buffer(0))
    return unary_union(out) if out else Polygon()

def netclass_clearance(board_path):
    """Return f(net) -> clearance mm, from the sibling .kicad_pro (classes + patterns)."""
    pro = os.path.splitext(board_path)[0] + '.kicad_pro'
    cls, pats, default = {}, [], 0.1
    if os.path.exists(pro):
        p = json.load(open(pro)); ns = p.get('net_settings', {})
        for c in ns.get('classes', []):
            cls[c['name']] = c.get('clearance', 0.1)
        default = cls.get('Default', 0.1)
        pats = [(x['pattern'], x['netclass']) for x in ns.get('netclass_patterns', []) or []]
    def f(net):
        for pat, c in pats:
            if fnmatch.fnmatchcase(net, pat): return cls.get(c, default)
        return default
    return f

def board_outline(b):
    ol = pcbnew.SHAPE_POLY_SET(); b.GetBoardPolygonOutlines(ol, True)
    return sps_to_shapely(ol)

def load_json(p):
    return json.load(open(p)) if p else {}
