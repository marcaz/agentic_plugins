"""Synthetic KiCad 10 boards. Run with kicad-toolkit on sys.path."""
import tempfile
import unittest
from pathlib import Path

import pcbnew as k
from shapely.geometry import Point

from geometry import BoardGeometry


MM = 1_000_000
F, B = k.F_Cu, k.B_Cu
I1, I2 = k.In1_Cu, k.In2_Cu


def xy(x, y):
    return x * MM, y * MM


def vec(x, y):
    return k.VECTOR2I(*xy(x, y))


def segment(g, start, end, layer=F, net="A", gap=100_000):
    return g.legal_segment(net, layer, start, end, 200_000, gap)


def via(g, at, net="A"):
    return g.legal_via(net, at, 600_000, 300_000, 100_000)


class GeometryTests(unittest.TestCase):
    def test_scoped_track_update_reuses_only_unchanged_trees(self):
        from geometry import copper_search, routing_snapshot
        with copper_search():
            initial = routing_snapshot(self.board)
            track = k.PCB_TRACK(self.board)
            track.SetLayer(F)
            track.SetNet(self.net)
            track.SetStart(vec(5, 5))
            track.SetEnd(vec(10, 5))
            track.SetWidth(200000)
            self.board.Add(track)
            updated = routing_snapshot(self.board)
            self.assertIsNot(initial._index[F], updated._index[F])
            self.assertIs(initial._index[B], updated._index[B])
            self.assertFalse(initial.copper_at("A", F, xy(7, 5)))
            self.assertTrue(updated.copper_at("A", F, xy(7, 5)))
            self.board.Delete(track)
            cleared = routing_snapshot(self.board)
            self.assertFalse(cleared.copper_at("A", F, xy(7, 5)))
        self.assertIsNot(cleared._index[B], routing_snapshot(self.board)._index[B])

    def setUp(self):
        self.board = k.BOARD()
        self.board.SetCopperLayerCount(4)
        self.net = k.NETINFO_ITEM(self.board, "A")
        self.board.Add(self.net)
        self.edge(0, 0, 25, 20)

    def edge(self, x, y, right, bottom):
        edge = k.PCB_SHAPE(self.board)
        edge.SetShape(k.SHAPE_T_RECT)
        edge.SetLayer(k.Edge_Cuts)
        edge.SetStart(vec(x, y))
        edge.SetEnd(vec(right, bottom))
        self.board.Add(edge)

    def zone(self, layer=F):
        z = k.ZONE(self.board)
        z.SetLayer(layer)
        z.SetNet(self.net)
        z.AddPolygon(k.VECTOR_VECTOR2I([vec(6, 6), vec(9, 6), vec(9, 9), vec(6, 9)]))
        self.board.Add(z)
        return z

    def pad(self, attr):
        fp = k.FOOTPRINT(self.board)
        self.board.Add(fp)
        pad = k.PAD(fp)
        fp.Add(pad)
        pad.SetAttribute(attr)
        layers = k.LSET()
        layers.AddLayer(F)
        pad.SetLayerSet(layers)
        pad.SetPosition(vec(5, 5))
        pad.SetNet(self.net)
        return pad

    def test_stack_outline_cutout_and_edge_clearance(self):
        self.edge(8, 8, 12, 12)
        g = BoardGeometry(self.board)
        self.assertEqual(g.layers, [F, I1, I2, B])
        self.assertEqual(g.outline.area, 484 * MM**2)
        self.assertFalse(segment(g, xy(4, 10), xy(14, 10)))
        self.assertFalse(via(g, xy(10, 10)))
        self.assertFalse(segment(g, (599_999, MM), xy(3, 1)))
        self.assertTrue(segment(g, (600_000, MM), xy(3, 1)))
        self.assertFalse(via(g, (799_999, MM)))
        self.assertTrue(via(g, (800_000, MM)))

    def test_invalid_inputs_and_design_minima(self):
        g = BoardGeometry(self.board)
        self.assertFalse(segment(BoardGeometry(k.BOARD()), xy(1, 1), xy(3, 1)))
        self.assertFalse(segment(g, xy(1, 1), xy(1, 1)))
        self.assertFalse(segment(g, xy(1, 1), xy(3, 1), k.Edge_Cuts))
        self.assertFalse(segment(g, xy(1, 1), xy(3, 1), gap=-1))
        self.assertFalse(g.legal_segment("A", F, xy(1, 1), xy(3, 1), 199_999, 0))
        self.assertFalse(g.legal_via("A", xy(1, 1), 600_000, 450_000, 0))
        self.assertFalse(g.legal_via("A", xy(1, 1), 600_000, 200_000, 0))
        self.assertFalse(via(g, (1.0, 2.0)))

    def test_track_endcaps_clearance_and_exact_net(self):
        track = k.PCB_TRACK(self.board)
        track.SetLayer(F)
        track.SetWidth(400_000)
        track.SetStart(vec(5, 5))
        track.SetEnd(vec(10, 5))
        track.SetNet(self.net)
        self.board.Add(track)
        g = BoardGeometry(self.board)
        self.assertTrue(segment(g, xy(7, 4), xy(7, 6)))
        self.assertFalse(segment(g, xy(7, 4), xy(7, 6), net="a"))
        self.assertTrue(segment(g, xy(7, 4), xy(7, 6), B, "a"))
        self.assertTrue(segment(g, xy(3, 5), (4_600_000, 5 * MM), net="B"))
        self.assertFalse(segment(g, xy(3, 5), (4_600_001, 5 * MM), net="B"))
        self.assertFalse(segment(g, xy(3, 5), (4_700_000, 5 * MM), net="B", gap=0))
        self.assertEqual(g.obstacles("A", F, 100_000), [])
        obs, = g.obstacles("B", F, 100_000)
        self.assertEqual(obs.bounds, (4_700_000, 4_700_000, 10_300_000, 5_300_000))

    def test_graphic_is_unowned_copper(self):
        drawing = k.PCB_SHAPE(self.board)
        drawing.SetLayer(B)
        drawing.SetShape(k.SHAPE_T_SEGMENT)
        drawing.SetStart(vec(5, 5))
        drawing.SetEnd(vec(10, 5))
        drawing.SetWidth(200_000)
        self.board.Add(drawing)
        g = BoardGeometry(self.board)
        self.assertFalse(segment(g, xy(7, 4), xy(7, 6), B))
        self.assertTrue(segment(g, xy(7, 4), xy(7, 6), F))
        self.assertFalse(via(g, xy(7, 5)))

    def test_arc_is_neither_a_chord_nor_a_bounding_box(self):
        arc = k.PCB_ARC(self.board)
        arc.SetLayer(F)
        arc.SetStart(vec(4, 6))
        arc.SetMid(vec(6, 4))
        arc.SetEnd(vec(8, 6))
        arc.SetWidth(200_000)
        arc.SetNet(self.net)
        self.board.Add(arc)
        g = BoardGeometry(self.board)
        self.assertFalse(segment(g, xy(6, 3), xy(6, 5), net="B"))
        self.assertTrue(segment(g, xy(6, 5), xy(6, 7), net="B"))
        self.assertTrue(g.copper_at("A", F, xy(6, 4)))
        self.assertFalse(g.copper_at("A", F, xy(6, 6)))

    def test_rotated_custom_pad_and_local_clearance(self):
        pad = self.pad(k.PAD_ATTRIB_SMD)
        pad.SetShape(k.PAD_SHAPE_CUSTOM)
        pad.SetSize(k.VECTOR2I(500_000, 500_000))
        pad.AddPrimitivePoly(F, k.VECTOR_VECTOR2I([vec(0, 0), vec(3, 0), vec(0, 3)]), 0, True)
        pad.SetOrientationDegrees(90)
        pad.SetLocalClearance(500_000)
        g = BoardGeometry(self.board)
        obs, = g.obstacles("B", F, 0)
        self.assertTrue(obs.covers(Point(xy(6, 4))))
        self.assertFalse(obs.covers(Point(xy(7, 3))))
        self.assertFalse(segment(g, xy(6, 4), xy(6, 5), net="B"))
        self.assertFalse(segment(g, (6 * MM, 5_400_000), xy(6, 7), net="B"))
        self.assertTrue(segment(g, xy(6, 4), xy(6, 5), B, "B"))
        self.assertTrue(segment(g, xy(6, 4), xy(6, 5)))
        self.assertFalse(via(g, xy(6, 4)))

    def test_slot_blocks_inner_layers_even_without_annulus(self):
        pad = self.pad(k.PAD_ATTRIB_NPTH)
        pad.SetDrillShape(k.PAD_DRILL_SHAPE_OBLONG)
        pad.SetDrillSize(vec(4, 1))
        g = BoardGeometry(self.board)
        self.assertFalse(segment(g, xy(6, 4), xy(6, 6), I1))
        self.assertFalse(via(g, xy(6, 5)))
        self.assertTrue(segment(g, xy(4, 6), xy(7, 6), I1))

    def test_buried_via_span_and_drill_exclusion(self):
        self.board.GetDesignSettings().m_HoleToHoleMin = 500_000
        self.board.GetDesignSettings().m_HoleClearance = 400_000
        v = k.PCB_VIA(self.board)
        v.SetViaType(k.VIATYPE_BURIED)
        v.SetLayerPair(I1, I2)
        v.SetPosition(vec(7, 7))
        v.SetWidth(600_000)
        v.SetDrill(300_000)
        v.SetNet(self.net)
        self.board.Add(v)
        g = BoardGeometry(self.board)
        for layer in g.layers:
            self.assertEqual(segment(g, xy(5, 7), xy(9, 7), layer, "B"), layer in (F, B))
        self.assertFalse(via(g, xy(7, 7), "B"))
        self.assertFalse(via(g, xy(7, 7)))
        self.assertFalse(via(g, (7_750_000, 7 * MM)))
        self.assertFalse(segment(g, (7_600_000, 6 * MM), (7_600_000, 8 * MM), I2, "B"))
        self.assertTrue(via(g, xy(9, 7)))
        obs, = g.obstacles("B", I1, 200_000)
        self.assertEqual(obs.bounds, (6_500_000, 6_500_000, 7_500_000, 7_500_000))

    def test_independent_keepout_flags(self):
        z = self.zone(I1)
        z.SetIsRuleArea(True)
        z.SetDoNotAllowTracks(False)
        z.SetDoNotAllowVias(True)
        g = BoardGeometry(self.board)
        self.assertFalse(via(g, xy(7, 7)))
        self.assertTrue(segment(g, xy(5, 7), xy(10, 7), I1))
        z.SetDoNotAllowTracks(True)
        z.SetDoNotAllowVias(False)
        g = BoardGeometry(self.board)
        self.assertTrue(via(g, xy(7, 7)))
        self.assertFalse(segment(g, xy(5, 7), xy(10, 7), I1))
        self.assertTrue(segment(g, xy(5, 7), xy(10, 7), F))
        self.assertEqual(len(g.obstacles("A", I1, 0)), 1)

    def test_stored_plane_and_read_only_snapshot(self):
        z = self.zone()
        g = BoardGeometry(self.board)
        self.assertFalse(z.IsFilled())
        self.assertEqual(g.planes("A", F), [])
        self.assertFalse(segment(g, xy(5, 7), xy(10, 7), net="B"))
        self.assertTrue(segment(g, xy(5, 7), xy(10, 7)))
        k.ZONE_FILLER(self.board).Fill(self.board.Zones())
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp, "synthetic.kicad_pcb")
            k.SaveBoard(str(path), self.board)
            source = path.read_bytes()
            board = k.LoadBoard(str(path))
            g = BoardGeometry(board)
            self.assertTrue(g.copper_at("A", F, xy(7, 7)))
            self.assertFalse(g.copper_at("A", B, xy(7, 7)))
            self.assertTrue(g.planes("A", F)[0].covers(Point(xy(7, 7))))
            self.assertFalse(via(g, xy(7, 7), "B"))
            self.assertEqual(source, path.read_bytes())


if __name__ == "__main__":
    unittest.main()
