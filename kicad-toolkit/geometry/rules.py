"""Conservative floors for a small subset of KiCad custom design rules.

Unsupported conditions, layer selectors and expressions stay with full KiCad DRC.
Overlapping supported rules use the largest minimum for route generation.
"""
from decimal import Decimal, ROUND_CEILING
from functools import lru_cache
from pathlib import Path
import re


_TOKEN = re.compile(r'#.*|"(?:\\.|[^"\\])*"|[()]|[^\s()#"]+')
_UNIT = {"mm": 1000000, "mil": 25400, "in": 25400000}
_ALLOWED = {"clearance", "track_width", "via_diameter", "hole_size"}


@lru_cache(maxsize=8)
def _parse(text):
    root = []
    stack = [root]
    for token in _TOKEN.findall(text):
        if token.startswith("#"):
            continue
        if token == "(":
            child = []
            stack[-1].append(child)
            stack.append(child)
        elif token == ")":
            if len(stack) == 1:
                return ()
            stack.pop()
        else:
            stack[-1].append(token)
    if len(stack) != 1:
        return ()
    result = []
    for rule in root:
        if not isinstance(rule,list) or rule[:1] != ["rule"]:
            continue
        fields = [v for v in rule[2:] if isinstance(v,list) and v]
        if any(f[0] == "layer" or (f[0] == "severity" and f[1:] not in
                                   (["error"],["warning"])) for f in fields):
            continue
        conditions = [f[1:] for f in fields if f[0] == "condition"]
        if len(conditions) > 1 or (conditions and len(conditions[0]) != 1):
            continue
        condition = conditions[0][0] if conditions else None
        if condition is not None and not isinstance(condition,str):
            continue
        for field in fields:
            if len(field) < 3 or field[0] != "constraint" or field[1] not in _ALLOWED:
                continue
            for bound in field[2:]:
                if not isinstance(bound,list) or len(bound) != 2 or bound[0] != "min":
                    continue
                match = re.fullmatch(r"(\d+(?:\.\d+)?|\.\d+)(mm|mil|in)",str(bound[1]))
                if match:
                    value = Decimal(match[1]) * _UNIT[match[2]]
                    result.append((condition,field[1],int(value.to_integral_value(rounding=ROUND_CEILING))))
    return tuple(result)


def minimums(board, net):
    """Match unconditional rules, simple item types and exact A.Net tests."""
    filename = board.GetFileName()
    if not filename:
        return {}
    path = Path(filename).with_suffix(".kicad_dru")
    if not path.is_file():
        return {}
    floors = {}
    for condition, kind, value in _parse(path.read_text(encoding="utf-8-sig")):
        if condition:
            test = re.fullmatch(r'''"A\.(Type|Net)\s*==\s*'([^'\\]+)'"''', condition)
            if not test:
                continue
            if test[1] == "Net" and test[2] != net:
                continue
            if test[1] == "Type" and test[2] != (
                    "Via" if kind in ("hole_size","via_diameter") else "Track"):
                continue
        floors[kind] = max(floors.get(kind,0), value)
    return floors
