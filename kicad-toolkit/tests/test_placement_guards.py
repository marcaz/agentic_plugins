"""Exercise the writer with real planner output and modified proposals. No DRC."""
import copy
import unittest

import pcbnew as k

import core
from tests import test_placement


class PlacementGuards(unittest.TestCase):
    def setUp(self):
        # Reuse the planner's synthetic back-side footprint with an offset pad.
        self.fixture = f = test_placement.PlacementTests()
        f.setUp()
        self.board, self.fp, self.limits = f.board, f.fp, f.limits
        self.v1, = f.plans()
        line = dict(layer=k.B_Cu, width=200_000,
                    points=[[4_000_001, 4_000_000], list(f.b.GetPosition())])
        self.v2 = dict(version=2, net=self.v1["net"], objective="opens",
                       moves={"J1": [4_000_001, 3_500_000, 90]},
                       changes=[dict(net=self.v1["net"], add=[line])])

    def reject(self, plan, reason, **limits):
        before = core.geometry_hash(self.board)
        with self.assertRaisesRegex(ValueError, reason):
            core.apply(self.board, plan, {**self.limits, **limits})
        self.assertEqual(core.geometry_hash(self.board), before)

    def test_exact_authorization_and_unique_reference(self):
        for plan in (self.v1, self.v2):
            for value in ([], ["j1"], ["J10"], "J10"):
                self.reject(plan, "Unauthorized", movable=value)
            self.reject(dict(plan, moves={"missing": plan["moves"]["J1"]}),
                        "Missing", movable=["missing"])
        self.fixture.part("J1", 8_000_000, 8_000_000, self.fixture.net)
        for plan in (self.v1, self.v2):
            self.reject(plan, "ambiguous")

    def test_pose_must_change_and_v2_translation_is_bounded(self):
        for plan in (self.v1, self.v2):
            for angle in (90, 450, -270):
                self.reject(dict(plan, moves={"J1": [*self.fp.GetPosition(), angle]}), "Unchanged")
        self.reject(self.v2, "radius", repair_radius_mm=0.999999)
        core.apply(self.board, self.v2, dict(self.limits, repair_radius_mm=1))
        self.assertTrue(self.fixture.connected(self.board))

    def test_fractional_full_turn_and_duplicate_pad_identity(self):
        self.fp.SetOrientationDegrees(0.1)
        self.reject(dict(self.v2, moves={"J1": [*self.fp.GetPosition(), 360.1]}), "Unchanged")
        self.fixture.b.SetUuidDirect(self.fixture.a.m_Uuid)
        self.reject(self.v2, "Ambiguous placement pad")

    def test_locked_and_grouped_children(self):
        graphic = k.PCB_SHAPE(self.fp)
        graphic.SetLayer(k.B_SilkS)
        self.fp.Add(graphic)
        for item in (self.fp, self.fixture.a, self.fp.Reference(), graphic):
            item.SetLocked(True)
            for plan in (self.v1, self.v2):
                self.reject(plan, "Locked")
            item.SetLocked(False)
            group = k.PCB_GROUP(self.board)
            self.board.Add(group)
            group.AddItem(item)
            for plan in (self.v1, self.v2):
                self.reject(plan, "grouped")
            group.RemoveItem(item)

    def test_outline_and_footprint_zones(self):
        edge = k.PCB_SHAPE(self.fp)
        edge.SetLayer(k.Edge_Cuts)
        self.fp.Add(edge)
        for plan in (self.v1, self.v2):
            self.reject(plan, "Edge.Cuts")
        edge.SetLayer(k.B_SilkS)
        self.fp.Add(k.ZONE(self.fp))
        for plan in (self.v1, self.v2):
            self.reject(plan, "zones")

    def test_other_pad_requires_protection_and_v2_selection(self):
        self.fixture.second_terminal()
        for plan in (self.v1, self.v2):
            self.reject(plan, "Protected", protected_nets=["/extra"])
        self.reject(self.v2, "selection", nets=[self.v2["net"]], reroute_nets=["/extra"])
        self.reject(dict(self.v1, net=self.fixture.other.GetNetname()), "unrelated")

    def test_edits_must_reconnect_the_original_lead(self):
        f = self.fixture
        local = f.trace(f.a, f.b)
        remote = f.trace(f.b, f.part("J5", 18_000_000, 4_000_000, f.net))
        for plan in (self.v1, self.v2):
            change = plan.get("changes", [plan])[0]
            for track, points in ((remote, [list(f.b.GetPosition()), [17_000_000, 4_000_000]]),
                                  (local, []), (local, [[4_000_001, 4_000_000], [8_000_000, 4_000_000]])):
                change["edits"] = {track.m_Uuid.AsString(): points}
                self.reject(plan, "placement lead edit")

    def test_unrelated_additions_and_vias(self):
        line = dict(layer=k.B_Cu, width=200_000,
                    points=[[7_000_000, 7_000_000], [8_000_000, 7_000_000]])
        via = dict(at=[7_000_000, 7_000_000], diameter=600_000, drill=300_000)
        for original in (self.v1, self.v2):
            for key, extra in (("add", line), ("vias", via)):
                plan = copy.deepcopy(original)
                change = plan.get("changes", [plan])[0]
                change.setdefault(key, []).append(extra)
                self.reject(plan, "Unrelated")

    def test_v2_additions_must_reach_correct_anchor_and_layer(self):
        line = self.v2["changes"][0]["add"][0]
        line["points"][-1] = [9_000_000, 4_000_000]
        self.reject(self.v2, "stationary")
        line["layer"] = k.F_Cu
        self.reject(self.v2, "Unrelated", layers=[k.F_Cu, k.B_Cu])

    def test_v2_rejects_stationary_to_stationary_gap(self):
        f = self.fixture
        stationary = f.part("J5", 18_000_000, 4_000_000, f.net)
        self.v2["changes"][0]["add"][0]["points"][0] = list(stationary.GetPosition())
        self.reject(self.v2, "Unrelated")

    def test_generated_v1_addition(self):
        core.apply(self.board, self.v1, self.limits)
        self.assertTrue(self.fixture.connected(self.board))

    def test_generated_v1_reversed_lead(self):
        f = self.fixture
        f.trace(f.b, f.a)
        f.report["unconnected_items"].clear()
        plan, = f.plans()
        self.assertIn("edits", plan)
        core.apply(self.board, plan, self.limits)
        self.assertTrue(f.connected(self.board))

    def test_generated_v2_rotation_and_replacements(self):
        f = self.fixture
        pad, other = f.second_terminal()
        f.trace(other, pad)
        f.trace(f.a, f.b)
        f.report["unconnected_items"].clear()
        plan, = f.plans()
        self.assertEqual(plan["version"], 2)
        self.assertNotEqual(plan["moves"]["J1"][2], self.fp.GetOrientationDegrees())
        core.apply(self.board, plan, self.limits)
        self.assertTrue(f.connected(self.board))

    def test_generated_v2_mixed_leads_and_invalid_second_edit(self):
        f = self.fixture
        pad, other = f.second_terminal()
        lead = f.trace(other, pad)
        plan, = f.plans()
        bad = copy.deepcopy(plan)
        first, second = bad["changes"]
        self.assertTrue(first["add"])
        second["edits"][lead.m_Uuid.AsString()][0][0] += 1
        self.reject(bad, "Unrelated placement lead")
        lead.SetLocked(True)
        self.reject(plan, "Protected copper")
        lead.SetLocked(False)
        core.apply(self.board, plan, self.limits)
        self.assertTrue(f.connected(self.board))
        connected = self.board.GetConnectivity().GetConnectedItems(pad)
        self.assertIn(other.m_Uuid.AsString(), {p.m_Uuid.AsString() for p in connected})

    def test_generated_v2_through_via(self):
        f = self.fixture
        pad, other = f.second_terminal()
        f.report["unconnected_items"].append(dict(items=[dict(uuid=p.m_Uuid.AsString())
                                                         for p in (pad, other)]))
        layers = k.LSET()
        layers.AddLayer(k.F_Cu)
        f.b.GetParentFootprint().SetLayer(k.F_Cu)
        f.b.SetLayerSet(layers)
        self.limits.update(layers=[k.F_Cu, k.B_Cu], max_added_vias=1)
        plan, = f.plans()
        self.assertEqual(sum(len(c["vias"]) for c in plan["changes"]), 1)
        core.apply(self.board, plan, self.limits)
        self.assertTrue(f.connected(self.board))
