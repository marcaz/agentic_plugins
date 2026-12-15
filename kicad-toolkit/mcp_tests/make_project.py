"""Create a small disposable design with a redundant segment on a Unicode net."""

from pathlib import Path
import sys
from uuid import uuid4

import pcbnew as k


def create_project(path):
    board = k.BOARD()
    edge = k.PCB_SHAPE(board)
    edge.SetShape(k.SHAPE_T_RECT)
    edge.SetLayer(k.Edge_Cuts)
    edge.SetStart(k.VECTOR2I(0, 0))
    edge.SetEnd(k.VECTOR2I(20_000_000, 10_000_000))
    edge.SetWidth(50_000)
    board.Add(edge)

    net = k.NETINFO_ITEM(board, "/café[1]")
    board.Add(net)
    points = [k.VECTOR2I(x * 1_000_000, 5_000_000) for x in (4, 10, 16)]
    for index, position in enumerate((points[0], points[-1]), 1):
        footprint = k.FOOTPRINT(board)
        footprint.SetReference(f"J{index}")
        footprint.SetAttributes(k.FP_BOARD_ONLY | k.FP_SMD)
        footprint.SetPosition(position)
        footprint.Reference().SetVisible(False)
        footprint.Value().SetVisible(False)
        board.Add(footprint)

        pad = k.PAD(footprint)
        pad.SetNumber("1")
        pad.SetAttribute(k.PAD_ATTRIB_SMD)
        layers = k.LSET()
        layers.AddLayer(k.F_Cu)
        layers.AddLayer(k.F_Mask)
        pad.SetLayerSet(layers)
        pad.SetSize(k.VECTOR2I(800_000, 800_000))
        pad.SetPosition(position)
        pad.SetNet(net)
        footprint.Add(pad)

    for start, end in zip(points, points[1:]):
        track = k.PCB_TRACK(board)
        track.SetLayer(k.F_Cu)
        track.SetWidth(200_000)
        track.SetStart(start)
        track.SetEnd(end)
        track.SetNet(net)
        board.Add(track)
    if not k.SaveBoard(str(path), board, True):
        raise RuntimeError("Could not save the test board")

    path.with_suffix(".kicad_pro").write_text("{}", encoding="utf-8")
    path.with_suffix(".kicad_sch").write_text(
        f'(kicad_sch (version 20260101) (generator "eeschema") (uuid "{uuid4()}") '
        '(paper "A4") (lib_symbols))',
        encoding="utf-8",
    )


if __name__ == "__main__":
    create_project(Path(sys.argv[1]))
