"""Synthetic, in-memory KiCad boards for electrical screening."""

import json
import unittest

import pcbnew as k

import core
import electrical as e


MM = 1_000_000
PAIR = dict(nets=["D+", "D-"], width_mm=0.2, gap_mm=0.2, max_skew_mm=0.1, max_via_delta=0)


class ElectricalTests(unittest.TestCase):
    def setUp(self):
        self.board = k.BOARD()
        for name in ("D+", "D-", "REF"):
            self.board.Add(k.NETINFO_ITEM(self.board, name))
        self.limits = dict(differential_pairs=[PAIR])

    def line(self, name, y, start=2*MM, end=8*MM, width=200_000, layer=k.F_Cu):
        item = dict(layer=layer, width=width, points=[[start, y], [end, y]])
        core.apply(self.board, dict(net=name, add=[item]), {})

    def pair(self):
        result = e.analyze(self.board, self.limits)
        self.assertEqual(result, json.loads(json.dumps(result, allow_nan=False)))
        return result["differential_pairs"][0]

    def test_strict_settings(self):
        e.check_settings({})
        e.check_settings(dict(self.limits, per_net={"D+": dict(max_added_vias=0)}))
        invalid = [dict(per_net=entry) for entry in (
            [], {"": {"max_added_vias": 1}}, {"D+": {}}, {"D+": {"unknown": 1}},
            {"D+": {"max_added_vias": True}}, {"D+": {"max_added_vias": 1.0}},
            {"D+": {"max_added_length_mm": -1}}, {"D+": {"max_added_length_mm": float("inf")}})]
        invalid.extend([dict(differential_pairs=value) for value in (None, {}, [PAIR, PAIR], [{}])])
        invalid.extend(dict(differential_pairs=[dict(PAIR, **value)]) for value in (
            dict(nets=["D+", "D+"]), dict(nets=["D+"]), dict(nets=["D+", "  "]),
            dict(width_mm=0), dict(width_mm=0.0000001), dict(gap_mm=False),
            dict(max_skew_mm=float("nan")), dict(max_via_delta=-1), dict(extra=0)))
        for limits in invalid:
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                e.check_settings(limits)

    def test_branch_budgets_are_independent_and_nm_exact(self):
        limits = dict(per_net={"D+": dict(max_added_length_mm=1, max_added_vias=2),
                               "D-": dict(max_added_length_mm=0.1)})
        self.line("D-", 2*MM)
        before = e.measure(self.board)
        self.line("D+", 3*MM, end=2_999_999)
        via = dict(at=[2*MM, 3*MM], diameter=600_000, drill=300_000)
        core.apply(self.board, dict(net="D+", vias=[via]), {})
        current = e.measure(self.board)
        self.assertEqual(current["D+"], dict(length_nm=999_999, tracks=1, vias=1))
        remaining = e.remaining_per_net(limits, before, current)
        self.assertEqual(remaining["D+"], dict(max_added_length_mm=0.000001, max_added_vias=1))
        self.assertEqual(e.remaining_per_net(limits, before, {}), limits["per_net"])
        self.assertEqual(limits["per_net"]["D+"]["max_added_vias"], 2)
        self.line("D+", 3*MM, start=2_999_999, end=3_000_001)
        with self.assertRaisesRegex(ValueError, "cumulative"):
            e.remaining_per_net(limits, before, e.measure(self.board))

    def test_savings_on_one_net_cannot_mask_another_nets_growth(self):
        limits = dict(per_net={"D-": dict(max_added_length_mm=0, max_added_vias=0)})
        before = {"D+": dict(length_nm=MM, vias=1)}
        current = {"D-": dict(length_nm=MM, vias=1)}
        reasons = e.violations(self.board, limits, {"D+", "D-"}, before, current)
        self.assertEqual(len(reasons), 2)
        self.assertTrue(all("D-" in reason for reason in reasons))

    def test_split_reversed_pair_with_tail_at_skew_limit(self):
        self.line("D+", 2*MM, end=8_100_000)
        self.line("D-", 2_400_000, start=8*MM, end=5*MM)
        self.line("D-", 2_400_000, end=5*MM)
        before = core.geometry_hash(self.board)
        pair = self.pair()
        self.assertEqual(pair["violations"], [])
        self.assertEqual(pair["min_gap_nm"], 200_000)
        self.assertEqual(pair["skew_nm"], 100_000)
        self.assertEqual(core.geometry_hash(self.board), before)
        self.line("D+", 2*MM, start=8_100_000, end=8_100_001)
        self.assertIn("skew", str(self.pair()["violations"]))

    def test_exact_names_and_nets_without_copper(self):
        result = e.analyze(self.board, {"nets": ["D+", "d+"]})
        self.assertEqual(result["unknown_nets"], ["d+"])
        self.assertEqual(result["per_net"]["D+"]["length_nm"], 0)
        self.assertNotIn("D-", result["per_net"])

    def test_diagonal_pair_and_diverging_end(self):
        for name, points in (("D+", [[2*MM, 2*MM], [5*MM, 6*MM]]),
                             ("D-", [[4_680_000, 6_240_000], [1_680_000, 2_240_000]])):
            line = dict(layer=k.F_Cu, width=200_000, points=points)
            core.apply(self.board, dict(net=name, add=[line]), {})
        self.assertEqual(self.pair()["violations"], [])
        minus = next(t for t in self.board.GetTracks() if t.GetNetname() == "D-")
        minus.SetEnd(k.VECTOR2I(1_670_000, 2_240_000))
        self.assertIn("gap", str(self.pair()["violations"]))

    def test_arc_is_counted_but_unverified_pair_geometry_fails_closed(self):
        self.line("D+", 2*MM)
        arc = k.PCB_ARC(self.board)
        arc.SetLayer(k.F_Cu)
        arc.SetWidth(200_000)
        arc.SetStart(k.VECTOR2I(2*MM, 3*MM))
        arc.SetMid(k.VECTOR2I(5*MM, 6*MM))
        arc.SetEnd(k.VECTOR2I(8*MM, 3*MM))
        arc.SetNet(self.board.FindNet("D-"))
        self.board.Add(arc)
        self.assertEqual(e.measure(self.board)["D-"]["length_nm"], round(arc.GetLength()))
        self.assertIn("curved", str(self.pair()["violations"]))

    def test_exact_width_and_via_delta(self):
        self.line("D+", 2*MM, width=199_999)
        self.line("D-", 2_400_000)
        via = dict(at=[2*MM, 2*MM], diameter=600_000, drill=300_000)
        core.apply(self.board, dict(net="D+", vias=[via]), {})
        pair = self.pair()
        self.assertEqual(pair["via_delta"], 1)
        self.assertIn("width", str(pair["violations"]))
        self.assertIn("via", str(pair["violations"]))
        totals = e.measure(self.board)
        self.assertTrue(e.violations(self.board, self.limits, {"D-"}, totals, totals))
        self.assertFalse(e.violations(self.board, self.limits, {"REF"}, totals, totals))

    def test_missing_partner_layer_and_local_gap_errors(self):
        self.line("D+", 2*MM)
        self.assertIn("Missing", str(self.pair()["violations"]))
        self.line("D-", 2_400_000, end=5*MM)
        self.line("D-", 2_400_001, start=5*MM)
        self.assertIn("gap", str(self.pair()["violations"]))
        mate = next(t for t in self.board.GetTracks() if t.GetStart().y == 2_400_001)
        mate.SetStart(k.VECTOR2I(5*MM, 2_399_999))
        mate.SetEnd(k.VECTOR2I(8*MM, 2_399_999))
        self.assertEqual(self.pair()["min_gap_nm"], 199_999)
        mate.SetStart(k.VECTOR2I(5*MM, 2_400_000))
        mate.SetEnd(k.VECTOR2I(8*MM, 2_400_000))
        mate.SetLayer(k.B_Cu)
        self.assertIn("gap", str(self.pair()["violations"]))

    def test_return_path_checks_stored_fill_without_refilling(self):
        edge = k.PCB_SHAPE(self.board)
        edge.SetShape(k.SHAPE_T_RECT)
        edge.SetLayer(k.Edge_Cuts)
        edge.SetStart(k.VECTOR2I(0, 0))
        edge.SetEnd(k.VECTOR2I(10*MM, 10*MM))
        self.board.Add(edge)
        self.line("D+", 2*MM)
        self.line("D-", 8*MM)
        zone = k.ZONE(self.board)
        zone.SetLayer(k.B_Cu)
        zone.SetNet(self.board.FindNet("REF"))
        zone.AddPolygon(k.VECTOR_VECTOR2I([k.VECTOR2I(x*MM, y*MM)
                                         for x, y in [(1, 1), (9, 1), (9, 6), (1, 6)]]))
        self.board.Add(zone)
        result = e.analyze(self.board, {"nets": ["D+"]})
        self.assertEqual(len(result["return_path_warnings"]), 1)
        self.assertFalse(zone.IsFilled())
        self.assertTrue(k.ZONE_FILLER(self.board).Fill(self.board.Zones()))
        warnings = e.analyze(self.board, {})["return_path_warnings"]
        self.assertEqual([w["net"] for w in warnings], ["D-"])
        self.board.SetCopperLayerCount(4)
        self.assertTrue(e.analyze(self.board, {"nets": ["D+"]})["return_path_warnings"])

    def test_return_reference_switch_and_via_advisory(self):
        from unittest.mock import patch
        from shapely import box

        self.board.SetCopperLayerCount(4)
        self.line("D+", 2*MM, end=5*MM, layer=k.In1_Cu)
        self.line("D+", 2*MM, start=5*MM, layer=k.In1_Cu)
        via = dict(at=[8*MM, 2*MM], diameter=600_000, drill=300_000)
        core.apply(self.board, dict(net="D+", vias=[via]), {})
        zone = k.ZONE(self.board)
        zone.SetLayer(k.F_Cu)
        zone.SetNet(self.board.FindNet("REF"))
        self.board.Add(zone)
        with patch("geometry.BoardGeometry") as view:
            view.return_value.layers = [k.F_Cu, k.In1_Cu, k.In2_Cu, k.B_Cu]
            view.return_value.planes.side_effect = lambda name, layer: {
                k.F_Cu: [box(MM, MM, 5*MM, 3*MM)],
                k.In2_Cu: [box(5*MM, MM, 9*MM, 3*MM)]}.get(layer, [])
            warnings = e.analyze(self.board, {"nets": ["D+"]})["return_path_warnings"]
        self.assertEqual(len(warnings), 2)
        self.assertIn("joint", str(warnings))
        self.assertIn("stitching", str(warnings))


if __name__ == "__main__":
    unittest.main()
