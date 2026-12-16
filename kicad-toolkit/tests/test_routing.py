"""Small in-memory boards. No projects are opened or written by these tests."""
import json
import unittest
from unittest.mock import patch

import pcbnew as k

from geometry import BoardGeometry
from routing import analyze, propose


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.board = k.BOARD()
        self.board.GetDesignSettings().m_MinClearance = 150_000
        edge = k.PCB_SHAPE(self.board)
        edge.SetShape(k.SHAPE_T_RECT)
        edge.SetLayer(k.Edge_Cuts)
        edge.SetStart(k.VECTOR2I(0, 0))
        edge.SetEnd(k.VECTOR2I(12_000_000, 10_000_000))
        self.board.Add(edge)
        self.net = k.NETINFO_ITEM(self.board, "/bus[3]")
        self.board.Add(self.net)
        self.other = k.NETINFO_ITEM(self.board, "/bus[30]")
        self.board.Add(self.other)
        self.left = self.track((1, 5), (2, 5))
        self.right = self.track((9, 5), (8, 5))

    def track(self, a, b, layer=k.F_Cu, net=None):
        track = k.PCB_TRACK(self.board)
        track.SetNet(net if net is not None else self.net)
        track.SetLayer(layer)
        track.SetWidth(200_000)
        track.SetStart(k.VECTOR2I(*(n * 1_000_000 for n in a)))
        track.SetEnd(k.VECTOR2I(*(n * 1_000_000 for n in b)))
        self.board.Add(track)
        return track

    @staticmethod
    def gap(a, b):
        return {"items": [{"uuid": t.m_Uuid.AsString(), "description": "ignored"} for t in (a, b)]}

    def plans(self, **limits):
        report = {"unconnected_items": [self.gap(self.left, self.right)]}
        return list(propose(self.board, report, limits))

    def test_direct_nearest_endpoints_and_scope(self):
        plan, = self.plans(nets=["/bus[3]"], max_added_length_mm=6)
        self.assertEqual(json.loads(json.dumps(plan)), plan)
        self.assertEqual((plan["net"], plan["objective"]), ("/bus[3]", "opens"))
        self.assertEqual(plan["vias"], [])
        line, = plan["add"]
        self.assertEqual(line["layer"], k.F_Cu)
        self.assertEqual(line["width"], 200_000)
        self.assertEqual(sorted(line["points"]), [[2_000_000, 5_000_000], [8_000_000, 5_000_000]])
        for limits in (dict(nets=["/bus[30]"]), dict(protected_nets=["/bus[3]"]),
                       dict(max_candidates=0), dict(layers=[k.B_Cu]), dict(max_added_length_mm=5.99)):
            self.assertEqual(self.plans(**limits), [])
        self.assertEqual(len(self.board.GetTracks()), 2)

    def test_stale_mixed_duplicate_and_capped(self):
        other = self.track((2, 8), (3, 8), net=self.other)
        third = self.track((9, 7), (9, 8))
        report = {"unconnected_items": [
            {"items": [{"uuid": "missing"}, {"uuid": self.left.m_Uuid.AsString()}]},
            self.gap(other, self.right), self.gap(self.left, self.right),
            self.gap(self.right, self.left), self.gap(self.right, third)]}
        plans = list(propose(self.board, report, {}))
        self.assertEqual(len(plans), 2)
        self.assertEqual(list(propose(self.board, report, {"max_candidates": 1})), plans[:1])

    def test_astar_avoids_obstacle_and_is_deterministic(self):
        self.track((5, 4), (5, 6), net=self.other)
        options = dict(max_added_vias=0, layers=[k.F_Cu])
        first = self.plans(**options)
        self.assertEqual(first, self.plans(**options))
        plan, = first
        line, = plan["add"]
        self.assertGreater(len(line["points"]), 2)
        geometry = BoardGeometry(self.board)
        for a, b in zip(line["points"], line["points"][1:]):
            self.assertTrue(geometry.legal_segment(plan["net"], k.F_Cu, a, b, line["width"], 150_000))
            dx, dy = abs(a[0] - b[0]), abs(a[1] - b[1])
            self.assertTrue(dx == dy or min(dx, dy) == 0)
        self.assertEqual(self.plans(max_added_length_mm=6, **options), [])

    def test_through_via_and_layer_limits(self):
        self.right.SetLayer(k.B_Cu)
        self.assertEqual(self.plans(max_added_vias=0), [])
        self.assertEqual(self.plans(layers=[k.F_Cu]), [])
        plan, = self.plans(max_added_vias=1)
        via, = plan["vias"]
        self.assertGreater(via["diameter"], via["drill"])
        self.assertTrue(BoardGeometry(self.board).legal_via(
            plan["net"], via["at"], via["diameter"], via["drill"], 150_000))
        for line in plan["add"]:
            self.assertIn(via["at"], (line["points"][0], line["points"][-1]))

    def test_island_alternate_anchor_and_diagnostics(self):
        branch = self.track((2, 5), (7, 5))
        self.board.BuildConnectivity()
        limits = dict(max_added_length_mm=1, max_candidates=1, repair_radius_mm=10)
        plan, = self.plans(**limits)
        self.assertIn([7_000_000, 5_000_000], plan["add"][0]["points"])
        self.assertFalse(self.plans(strategy="classic", **limits))
        report = {"unconnected_items": [self.gap(self.left, self.right),
                                          self.gap(self.right, branch)]}
        info = analyze(self.board, report, limits)
        self.assertEqual(info, json.loads(json.dumps(info)))
        gap, = info["gaps"]
        self.assertEqual(gap["distance_nm"], 1_000_000)
        self.assertEqual(sorted(gap["anchors"]), [2, 3])
        self.assertEqual(list(propose(self.board, report, limits)), [plan])
        self.assertEqual(len(self.board.GetTracks()), 3)

    def test_existing_via_reuses_bottom_without_new_via(self):
        via = k.PCB_VIA(self.board)
        via.SetLayerPair(k.F_Cu, k.B_Cu)
        via.SetNet(self.net)
        via.SetPosition(self.left.GetEnd())
        via.SetWidth(600_000)
        via.SetDrill(300_000)
        self.board.Add(via)
        self.right.SetLayer(k.B_Cu)
        self.board.BuildConnectivity()
        plan, = self.plans(layers=[k.B_Cu], max_added_vias=0)
        self.assertEqual(plan["vias"], [])
        self.assertEqual(plan["add"][0]["layer"], k.B_Cu)

    def test_class_rules_and_local_caps(self):
        floors = dict(track_width=320_000, clearance=310_000,
                      via_diameter=860_000, hole_size=420_000)
        with patch("routing.dense.minimums", return_value=floors):
            report = {"unconnected_items": [self.gap(self.left, self.right)]}
            gap, = analyze(self.board, report, {})["gaps"]
            self.assertEqual(gap["clearance_nm"], floors["clearance"])
            self.assertEqual(gap["via_diameter_nm"], floors["via_diameter"])
            self.assertEqual(gap["via_drill_nm"], floors["hole_size"])
            self.assertEqual(self.plans()[0]["add"][0]["width"], floors["track_width"])
        self.assertFalse(self.plans(per_net={"/bus[3]": {"max_added_length_mm": 5}}))
        self.right.SetLayer(k.B_Cu)
        self.assertFalse(self.plans(per_net={"/bus[3]": {"max_added_vias": 0}}))

    def test_alternatives_and_budget(self):
        self.right.SetStart(k.VECTOR2I(9_000_000, 6_000_000))
        self.right.SetEnd(k.VECTOR2I(8_000_000, 6_000_000))
        plans = self.plans(strategy="dense", max_candidates=2)
        self.assertEqual(len(plans), 2)
        self.assertNotEqual(*plans)
        self.assertEqual(plans, self.plans(strategy="dense", max_candidates=2))
        self.assertFalse(self.plans(max_seconds=1e-10))

    def test_expansion_budget_survives_yields_and_resets_per_call(self):
        third = self.track((9, 7), (9, 8))
        report = {"unconnected_items": [self.gap(self.left, self.right),
                                          self.gap(self.right, third)]}
        for strategy in ("dense", "classic"):
            limits = dict(strategy=strategy, max_expansions=1, max_candidates=3)
            stats = {}
            stream = propose(self.board, report, limits, stats=stats)
            first = next(stream)
            self.assertEqual(stats["expansions"], 1)
            self.assertEqual(stats["candidates"], 1)
            self.assertEqual(list(stream), [])
            self.assertEqual(stats["stopped"], "max_expansions")
            self.assertEqual(list(propose(self.board, report, limits)), [first])
            info = analyze(self.board, report, limits)
            self.assertEqual({key: info[key] for key in stats}, stats)
            self.assertEqual([gap["expansions"] for gap in info["gaps"]], [1, 0])
            both = list(propose(self.board, report, dict(limits, max_expansions=2)))
            self.assertEqual(len(both), 2)

    def test_shared_budget_across_direct_search_and_fallback(self):
        # With no usable edges, each attempt can settle only its roots.
        # This reaches the fallback without a large grid search.
        report = {"unconnected_items": [self.gap(self.left, self.right)]}
        with patch.object(BoardGeometry, "legal_segment", return_value=False), \
                patch.object(BoardGeometry, "legal_via", return_value=False):
            full = analyze(self.board, report, {})
            self.assertEqual(full["max_expansions"], 100_000)
            self.assertEqual(full["max_expansions_per_gap"], 5_000)
            self.assertTrue(all(full["expansions_by_method"].values()))
            for cap in (1, 5, full["expansions"] - 1):
                stats = {}
                limits = dict(max_expansions=cap)
                self.assertEqual(list(propose(self.board, report, limits, stats=stats)), [])
                self.assertEqual(stats["expansions"], cap)
                self.assertEqual(sum(stats["expansions_by_method"].values()), cap)
                self.assertEqual(stats["stopped"], "max_expansions")
                info = analyze(self.board, report, limits)
                self.assertEqual(info["gaps"][0]["expansions"], cap)
                self.assertEqual(info["expansions_by_method"], stats["expansions_by_method"])

    def test_local_cap_and_multiple_gaps_share_total(self):
        upper = self.track((1, 8), (2, 8))
        lower = self.track((8, 8), (9, 8))
        report = {"unconnected_items": [self.gap(self.left, self.right), self.gap(upper, lower)]}
        # Small local caps exercise the same exhaustion path as a long search.
        with patch("routing._PER_GAP", 30), \
                patch("routing._Router._plan", return_value=None):
            for strategy in ("dense", "classic"):
                limits = dict(max_expansions=45, strategy=strategy)
                info = analyze(self.board, report, limits)
                counts = [gap["expansions"] for gap in info["gaps"]]
                self.assertEqual(info["expansions"], 45)
                self.assertEqual(sum(counts), 45)
                self.assertLessEqual(max(counts), 30)
                self.assertEqual(info["stopped"], "max_expansions")
                self.assertEqual(info, analyze(self.board, report, limits))

    def test_unresolved_report_items_do_not_spend_budget(self):
        report = {"unconnected_items": [None, {"items": None}, {"items": [None, {}]},
                                          {"items": [{"uuid": None}, {"uuid": "x"}]},
                                          self.gap(self.left, self.right)]}
        for strategy in ("dense", "classic"):
            stats = {}
            limits = dict(strategy=strategy, max_expansions=1)
            self.assertEqual(len(list(propose(self.board, report, limits, stats=stats))), 1)
            self.assertEqual(stats["expansions"], 1)

    def test_bottom_pad_exact_position(self):
        footprint = k.FOOTPRINT(self.board)
        self.board.Add(footprint)
        pad = k.PAD(footprint)
        footprint.Add(pad)
        pad.SetAttribute(k.PAD_ATTRIB_SMD)
        pad.SetSize(k.VECTOR2I(500_000, 500_000))
        layers = k.LSET()
        layers.AddLayer(k.B_Cu)
        pad.SetLayerSet(layers)
        pad.SetNet(self.net)
        pad.SetPosition(k.VECTOR2I(8_123_456, 6_000_001))
        self.left.SetLayer(k.B_Cu)
        self.right = pad
        plan, = self.plans(layers=[k.B_Cu])
        line, = plan["add"]
        self.assertEqual(line["layer"], k.B_Cu)
        self.assertIn([8_123_456, 6_000_001], line["points"])
        self.assertEqual(self.plans(layers=[k.F_Cu]), [])

    def test_rule_areas_remain_obstacles_when_pours_are_refillable(self):
        zone = k.ZONE(self.board)
        zone.SetLayer(k.F_Cu)
        zone.SetNet(self.other)
        zone.AddPolygon(k.VECTOR_VECTOR2I([
            k.VECTOR2I(x * 1_000_000, y * 1_000_000)
            for x, y in ((4, 3), (6, 3), (6, 7), (4, 7))]))
        self.board.Add(zone)
        filled = zone.IsFilled()
        self.assertTrue(self.plans(max_added_length_mm=6, max_added_vias=0))
        self.assertEqual(zone.IsFilled(), filled)
        zone.SetIsRuleArea(True)
        zone.SetDoNotAllowTracks(True)
        self.assertEqual(self.plans(max_added_length_mm=6, max_added_vias=0), [])
        bypass, = self.plans(max_added_length_mm=6, max_added_vias=2)
        self.assertEqual(len(bypass["vias"]), 2)
        self.assertIn(k.B_Cu, [line["layer"] for line in bypass["add"]])


if __name__ == "__main__":
    unittest.main()
