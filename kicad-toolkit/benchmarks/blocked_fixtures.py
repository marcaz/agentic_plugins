"""Build small, self-contained KiCad projects with obstructed airwires."""

from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid5

import pcbnew as k


NM = 1_000_000
TARGET = "/Repair"
PROTECTED = "/Protected"


@dataclass(frozen=True)
class Fixture:
    name: str
    description: str
    layers: tuple[int, ...] = (k.F_Cu,)
    length_mm: int = 12
    vias: int = 0

    def constraints(self):
        return {
            "nets": [TARGET], "protected_nets": [PROTECTED], "layers": list(self.layers),
            "objective": "opens", "max_added_length_mm": self.length_mm,
            "max_added_vias": self.vias, "max_candidates": 1, "workers": 1,
        }


FIXTURES = (
    Fixture("locked_crossing", "A locked, grouped signal trace crosses the airwire"),
    Fixture("staggered_gate", "Alternating track keepouts require an S-shaped detour", length_mm=16),
    Fixture("back_bypass", "A full front-side wall forces two layer changes", (k.F_Cu, k.B_Cu), 10, 2),
    Fixture("opposite_sides", "Opposite-side terminals require a via around a front-side wall",
            (k.F_Cu, k.B_Cu), 10, 1),
    Fixture("board_notch", "A concave board outline cuts directly across the airwire", length_mm=14),
    Fixture("refill_clearance", "A protected filled pour shares the repair layer with a track keepout",
            length_mm=14),
)

_FOOTPRINT = """(footprint "Terminal" (version 20240108) (generator pcbnew)
  (layer "F.Cu") (attr smd)
  (pad "1" smd circle (at 0 0) (size 0.8 0.8) (layers "F.Cu" "F.Paste" "F.Mask"))
)"""

_SYMBOL = """(symbol "Benchmark:Terminal"
  (pin_names hide) (pin_numbers hide) (in_bom yes) (on_board yes)
  (property "Reference" "J" (at 0 2.54 0) (effects (font (size 1 1))))
  (property "Value" "Terminal" (at 0 -2.54 0) (effects (font (size 1 1))))
  (symbol "Terminal_1_1"
    (pin passive line (at 0 0 0) (length 2.54)
      (name "~" (effects (font (size 1 1))))
      (number "1" (effects (font (size 1 1)))))))"""


def _uid(name):
    return str(uuid5(NAMESPACE_URL, f"kicad-toolkit/blocked/{name}"))


def _point(x, y):
    return k.VECTOR2I(x, y)


def _rect(left, top, right, bottom):
    return [(left, top), (right, top), (right, bottom), (left, bottom)]


class _Project:
    def __init__(self, path, case):
        self.path = path
        self.case = case
        self.root_id = _uid(f"{case}/sheet")
        self.board = k.BOARD()
        self.board.SetCopperLayerCount(2)
        self.nets = {}
        self.symbols = []
        self.lib = path.parent / "Benchmark.pretty"
        self.lib.mkdir()
        (self.lib / "Terminal.kicad_mod").write_text(_FOOTPRINT, encoding="utf-8")
        (path.parent / "fp-lib-table").write_text(
            '(fp_lib_table (version 7) (lib (name "Benchmark") (type "KiCad")'
            ' (uri "${KIPRJMOD}/Benchmark.pretty") (options "") (descr "")))',
            encoding="utf-8",
        )

    def identify(self, item, name):
        item.SetUuid(k.KIID(_uid(f"{self.case}/{name}")))

    def net(self, name):
        if name not in self.nets:
            net = k.NETINFO_ITEM(self.board, name)
            self.board.Add(net)
            self.nets[name] = net
        return self.nets[name]

    def pad(self, ref, name, xy, layer=k.F_Cu):
        symbol_id = _uid(f"{self.case}/symbol/{ref}")
        footprint = k.FootprintLoad(str(self.lib), "Terminal")
        if footprint is None:
            raise RuntimeError("Cannot load synthetic terminal")
        footprint.SetFPID(k.LIB_ID("Benchmark", "Terminal"))
        footprint.SetPath(k.KIID_PATH(f"/{self.root_id}/{symbol_id}"))
        footprint.SetReference(ref)
        footprint.SetValue("Terminal")
        footprint.Reference().SetVisible(False)
        footprint.Value().SetVisible(False)
        self.board.Add(footprint)
        if layer == k.B_Cu:
            footprint.Flip(footprint.GetPosition(), False)
        footprint.SetPosition(_point(*xy))
        self.identify(footprint, ref)
        for index, field in enumerate(footprint.GetFields()):
            self.identify(field, f"{ref}/field/{index}")
        pad, = footprint.Pads()
        self.identify(pad, f"{ref}/1")
        pad.SetNet(self.net(name))
        y = 30 + 10 * len(self.symbols)
        self.symbols.append(f"""
  (symbol (lib_id "Benchmark:Terminal") (at 30 {y} 0) (unit 1)
    (in_bom yes) (on_board yes) (dnp no) (uuid "{symbol_id}")
    (property "Reference" "{ref}" (at 30 {y - 2} 0) (effects (font (size 1 1))))
    (property "Value" "Terminal" (at 30 {y + 2} 0) (effects (font (size 1 1))))
    (property "Footprint" "Benchmark:Terminal" (at 30 {y} 0) (effects (font (size 1 1)) hide))
    (instances (project "{self.path.stem}" (path "/{self.root_id}" (reference "{ref}") (unit 1)))))
  (label "{name[1:]}" (at 30 {y} 0)
    (effects (font (size 1 1)) (justify left bottom))
    (uuid "{_uid(f'{self.case}/label/{ref}')}"))""")

    def outline(self, points):
        for index, (start, end) in enumerate(zip(points, points[1:] + points[:1])):
            edge = k.PCB_SHAPE(self.board)
            edge.SetShape(k.SHAPE_T_SEGMENT)
            edge.SetLayer(k.Edge_Cuts)
            edge.SetStart(_point(*start))
            edge.SetEnd(_point(*end))
            edge.SetWidth(50_000)
            self.identify(edge, f"edge/{index}")
            self.board.Add(edge)

    def zone(self, name, points, *, keepout=False):
        zone = k.ZONE(self.board)
        zone.SetLayer(k.F_Cu)
        zone.AddPolygon(k.VECTOR_VECTOR2I([_point(*p) for p in points]))
        self.identify(zone, name)
        zone.SetZoneName(name)
        if keepout:
            zone.SetIsRuleArea(True)
            zone.SetDoNotAllowTracks(True)
            zone.SetDoNotAllowVias(True)
            zone.SetDoNotAllowZoneFills(False)
        else:
            zone.SetNet(self.net(PROTECTED))
            zone.SetPadConnection(k.ZONE_CONNECTION_FULL)
        self.board.Add(zone)

    def locked_trace(self, start, end):
        track = k.PCB_TRACK(self.board)
        self.identify(track, "protected-trace")
        track.SetLayer(k.F_Cu)
        track.SetWidth(250_000)
        track.SetStart(_point(*start))
        track.SetEnd(_point(*end))
        track.SetNet(self.net(PROTECTED))
        track.SetLocked(True)
        self.board.Add(track)
        group = k.PCB_GROUP(self.board)
        self.identify(group, "protected-group")
        group.SetName("Protected copper")
        self.board.Add(group)
        group.AddItem(track)

    def save(self):
        self.path.with_suffix(".kicad_pro").write_text("{}", encoding="utf-8")
        self.path.with_suffix(".kicad_dru").write_text("(version 1)\n", encoding="utf-8")
        self.path.with_suffix(".kicad_sch").write_text(
            f'(kicad_sch (version 20250114) (generator eeschema) (uuid "{self.root_id}")'
            f' (paper "A4") (lib_symbols {_SYMBOL})'
            f' {"".join(self.symbols)} (sheet_instances (path "/" (page "1"))))\n',
            encoding="utf-8",
        )
        if not k.SaveBoard(str(self.path), self.board, True):
            raise RuntimeError(f"Cannot save synthetic fixture {self.case}")


def build(fixture, folder):
    """Write an unrouted input, with no reference route, below a new directory."""
    folder.mkdir()
    project = _Project(folder / "blocked.kicad_pcb", fixture.name)
    outline = _rect(0, 0, 12 * NM, 10 * NM)
    start, end = (2 * NM, 5 * NM), (10 * NM, 5 * NM)
    end_layer = k.F_Cu
    if fixture.name == "locked_crossing":
        a, b = (6 * NM, 3 * NM), (6 * NM, 7 * NM)
        project.pad("J3", PROTECTED, a)
        project.pad("J4", PROTECTED, b)
        project.locked_trace(a, b)
    elif fixture.name == "staggered_gate":
        project.zone("upper gate", _rect(4 * NM, 0, 5 * NM, 6 * NM), keepout=True)
        project.zone("lower gate", _rect(7 * NM, 4 * NM, 8 * NM, 10 * NM), keepout=True)
    elif fixture.name in ("back_bypass", "opposite_sides"):
        project.zone("front wall", _rect(5 * NM, 0, 7 * NM, 10 * NM), keepout=True)
        if fixture.name == "opposite_sides":
            end_layer = k.B_Cu
    elif fixture.name == "board_notch":
        outline = [(0, 0), (12 * NM, 0), (12 * NM, 10 * NM), (7 * NM, 10 * NM),
                   (7 * NM, 3 * NM), (5 * NM, 3 * NM), (5 * NM, 10 * NM), (0, 10 * NM)]
        start = (2 * NM + 73_123, 5 * NM + 97_501)
    elif fixture.name == "refill_clearance":
        project.pad("J3", PROTECTED, (3 * NM, 2 * NM))
        project.pad("J4", PROTECTED, (9 * NM, 2 * NM))
        project.zone("protected pour", _rect(NM, NM, 11 * NM, 4 * NM))
        project.zone("tracks only", _rect(5 * NM, 4 * NM, 7 * NM, 8 * NM), keepout=True)
    else:
        raise ValueError(f"Unknown synthetic fixture {fixture.name}")
    project.outline(outline)
    project.pad("J1", TARGET, start)
    project.pad("J2", TARGET, end, end_layer)
    project.save()
    return project.path
