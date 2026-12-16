"""Disposable KiCad boards with a rotated back-side footprint and offset pad."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pcbnew as k

import core
import placement
import validation


def _uid(item):
    return item.m_Uuid.AsString()


class PlacementTests(unittest.TestCase):
    def setUp(self):
        self.board = k.BOARD()
        edge = k.PCB_SHAPE(self.board)
        edge.SetShape(k.SHAPE_T_RECT)
        edge.SetLayer(k.Edge_Cuts)
        edge.SetStart(k.VECTOR2I(0, 0))
        edge.SetEnd(k.VECTOR2I(20_000_000, 14_000_000))
        self.board.Add(edge)
        self.net = k.NETINFO_ITEM(self.board, "/data[1]")
        self.other = k.NETINFO_ITEM(self.board, "/data[10]")
        self.board.Add(self.net)
        self.board.Add(self.other)
        self.a = self.part("J1", 3_000_001, 4_000_000, self.net)
        self.b = self.part("J2", 15_000_001, 4_000_000, self.net)
        self.fp = self.a.GetParentFootprint()
        left = self.part("J3", 3_000_000, 10_000_000, self.other)
        right = self.part("J4", 15_000_000, 10_000_000, self.other)
        self.fixed = self.trace(left, right)
        self.fixed.SetLocked(True)
        self.limits = dict(movable=["J1"], layers=[k.B_Cu], nets=["/data[1]"],
                           max_added_vias=0, max_candidates=1)
        self.report = {"unconnected_items": [{"items": [{"uuid": _uid(self.b)}, {"uuid": _uid(self.a)}]}]}

    def part(self, ref, x, y, net):
        fp = k.FOOTPRINT(self.board)
        fp.SetReference(ref)
        fp.SetAttributes(k.FP_BOARD_ONLY | k.FP_SMD)
        fp.SetLayer(k.B_Cu)
        fp.SetPosition(k.VECTOR2I(x, y - 500_000))
        fp.SetOrientationDegrees(90)
        fp.Reference().SetVisible(False)
        fp.Value().SetVisible(False)
        self.board.Add(fp)
        return self.pad(fp, x, y, net)

    def pad(self, fp, x, y, net):
        pad = k.PAD(fp)
        pad.SetNumber(str(len(list(fp.Pads())) + 1))
        pad.SetAttribute(k.PAD_ATTRIB_SMD)
        pad.SetSize(k.VECTOR2I(800_000, 800_000))
        layers = k.LSET()
        layers.AddLayer(k.B_Cu)
        layers.AddLayer(k.B_Mask)
        pad.SetLayerSet(layers)
        pad.SetPosition(k.VECTOR2I(x, y))
        pad.SetNet(net)
        fp.Add(pad)
        return pad

    def trace(self, a, b):
        t = k.PCB_TRACK(self.board)
        t.SetLayer(k.B_Cu)
        t.SetNet(a.GetNet())
        t.SetWidth(200_000)
        t.SetStart(a.GetPosition())
        t.SetEnd(b.GetPosition())
        self.board.Add(t)
        return t

    def plans(self, **options):
        return list(placement.propose(self.board, self.report, {**self.limits, **options}))

    def test_scoped_read_only_and_budget(self):
        before = core.geometry_hash(self.board)
        plan, = self.plans(max_added_length_mm=3)
        self.assertEqual(json.loads(json.dumps(plan)), plan)
        self.assertEqual(plan["moves"], {"J1": [12_000_001, 3_500_000, 90]})
        self.assertEqual(plan["add"][0]["points"], [[12_000_001, 4_000_000], [15_000_001, 4_000_000]])
        self.assertEqual(self.plans(), [plan])
        for options in (dict(movable=[]), dict(movable=["j1"]), dict(layers=[k.F_Cu]),
                        dict(nets=["/data[10]"]), dict(protected_nets=["/data[1]"]),
                        dict(max_candidates=0), dict(max_added_length_mm=2.999999),
                        dict(objective="vias")):
            with self.subTest(options=options):
                self.assertEqual(self.plans(**options), [])
        self.assertEqual(before, core.geometry_hash(self.board))

    def test_locked_grouped_and_ambiguous(self):
        for item in (self.fp, self.a):
            item.SetLocked(True)
            self.assertFalse(self.plans())
            item.SetLocked(False)
        group = k.PCB_GROUP(self.board)
        self.board.Add(group)
        group.AddItem(self.fp)
        self.assertFalse(self.plans())
        group.RemoveItem(self.fp)
        self.part("J1", 8_000_000, 8_000_000, self.other)
        self.assertFalse(self.plans())

    def test_stale_mixed_and_repeated_gaps(self):
        finding, = self.report["unconnected_items"]
        self.report["unconnected_items"] *= 2
        self.assertEqual(len(self.plans(max_candidates=10)), 3)
        for uid in ("missing", _uid(self.fixed), _uid(self.a)):
            finding["items"][0]["uuid"] = uid
            self.assertFalse(self.plans())

    def test_locked_lead_and_additional_attachment(self):
        self.report = {"unconnected_items": []}
        t = self.trace(self.b, self.a)
        self.assertTrue(self.plans())
        t.SetLocked(True)
        self.assertFalse(self.plans())
        t.SetLocked(False)
        self.trace(self.a, self.part("J5", 3_000_001, 7_000_000, self.net))
        self.assertFalse(self.plans())

    def test_occupied_destinations(self):
        for index, x in enumerate((12_000_001, 9_000_001, 6_000_001)):
            self.part(f"U{index}", x, 4_000_000, self.other)
        self.assertFalse(self.plans())

    def test_other_pad_protected_or_attached(self):
        aux = self.pad(self.fp, 3_000_001, 6_000_000, self.other)
        self.assertTrue(self.plans())
        self.assertFalse(self.plans(protected_nets=[self.other.GetNetname()]))
        self.trace(aux, self.part("J5", 3_000_001, 8_000_000, self.other))
        self.assertFalse(self.plans())

    def test_placement_keepout_and_off_axis_route(self):
        self.b.GetParentFootprint().SetPosition(k.VECTOR2I(15_000_001, 5_500_001))
        plan, = self.plans()
        line, = plan["add"]
        self.assertEqual(len(line["points"]), 3)
        self.assertEqual(line["points"][-1], list(self.b.GetPosition()))
        area = k.ZONE(self.board)
        area.SetLayer(k.B_Cu)
        area.SetIsRuleArea(True)
        area.SetDoNotAllowFootprints(True)
        area.AddPolygon(k.VECTOR_VECTOR2I([k.VECTOR2I(x * 1_000_000, y * 1_000_000)
                                           for x, y in ((5, 2), (13, 2), (13, 7), (5, 7))]))
        self.board.Add(area)
        self.assertFalse(self.plans())

    def connected(self, board):
        self.assertTrue(board.BuildConnectivity())
        a = next(p for p in board.FindFootprintByReference("J1").Pads() if _uid(p) == _uid(self.a))
        return _uid(self.b) in {_uid(i) for i in board.GetConnectivity().GetConnectedItems(a)}

    def verify_candidate(self, objective):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "scratch.kicad_pcb"
            self.assertTrue(k.SaveBoard(str(source), self.board, True))
            original = source.read_bytes()
            board = core.load(source)
            limits = dict(self.limits, objective=objective)
            plan, = placement.propose(board, self.report, limits)
            candidate = Path(folder) / "trial.kicad_pcb"
            candidate.write_bytes(original)
            core.stage(candidate, plan, limits)
            self.assertEqual(source.read_bytes(), original)
            changed = core.load(candidate)
            self.assertTrue(self.connected(changed))
            moved = changed.FindFootprintByReference("J1")
            self.assertEqual((moved.GetLayer(), moved.GetOrientationDegrees()), (k.B_Cu, 90))
            self.assertEqual(next(iter(moved.Pads())).GetNetname(), self.net.GetNetname())
            fixed = next(t for t in changed.GetTracks() if _uid(t) == _uid(self.fixed))
            self.assertTrue(fixed.IsLocked())
            self.assertEqual(tuple(fixed.GetStart()), tuple(self.fixed.GetStart()))
            self.assertEqual(tuple(fixed.GetEnd()), tuple(self.fixed.GetEnd()))
            return changed

    def test_closes_open(self):
        self.assertFalse(self.connected(self.board))
        self.verify_candidate("opens")

    def test_shortens_trace(self):
        self.report = {"unconnected_items": []}
        original = self.trace(self.b, self.a)
        self.assertTrue(self.connected(self.board))
        changed = self.verify_candidate("length")
        shorter = next(t for t in changed.GetTracks() if _uid(t) == _uid(original))
        self.assertEqual(original.GetLength() - shorter.GetLength(), 9_000_000)
        self.assertEqual(original.GetWidth(), shorter.GetWidth())
        self.assertEqual(tuple(original.GetStart()), tuple(shorter.GetStart()))

    def second_terminal(self):
        extra = k.NETINFO_ITEM(self.board, "/extra")
        self.board.Add(extra)
        pad = self.pad(self.fp, 3_000_001, 6_000_000, extra)
        anchor = self.part("J5", 15_000_001, 6_000_000, extra)
        self.limits["nets"].insert(0, extra.GetNetname())
        return pad, anchor

    def test_paired_move_uses_both_leads_or_neither(self):
        aux, anchor = self.second_terminal()
        track = self.trace(anchor, aux)
        before = core.geometry_hash(self.board)
        plan, = self.plans()
        self.assertEqual(plan, self.plans(strategy="classic")[0])
        self.assertEqual(json.loads(json.dumps(plan)), plan)
        self.assertEqual(plan["net"], self.net.GetNetname())
        primary, secondary = plan["changes"]
        self.assertEqual(primary["net"], plan["net"])
        self.assertEqual(secondary["net"], aux.GetNetname())
        self.assertIn(_uid(track), secondary["edits"])
        self.assertEqual(before, core.geometry_hash(self.board))
        for options in (dict(nets=[self.net.GetNetname()]), dict(nets=["/extra"]),
                        dict(protected_nets=["/extra"]), dict(layers=[k.F_Cu]),
                        dict(max_seconds=1e-12), dict(per_net={plan["net"]: {"max_added_length_mm": 1}})):
            with self.subTest(options=options):
                self.assertFalse(self.plans(**options))
        self.assertFalse(list(placement.propose(self.board, self.report, dict(movable=["J1"]))))
        track.SetLocked(True)
        self.assertFalse(self.plans())
        track.SetLocked(False)
        core.apply(self.board, plan, self.limits)
        self.assertTrue(self.connected(self.board))
        self.assertIn(_uid(anchor), {_uid(i) for i in self.board.GetConnectivity().GetConnectedItems(aux)})

    def test_pair_closes_both_airwires_with_scoped_via(self):
        aux, anchor = self.second_terminal()
        self.report["unconnected_items"].append({"items": [{"uuid": _uid(aux)}, {"uuid": _uid(anchor)}]})
        self.b.GetParentFootprint().SetLayer(k.F_Cu)
        layers = k.LSET()
        layers.AddLayer(k.F_Cu)
        self.b.SetLayerSet(layers)
        self.assertFalse(self.plans(max_added_vias=1))
        self.limits["layers"].append(k.F_Cu)
        self.assertFalse(self.plans())
        self.limits["max_added_vias"] = 1
        self.assertFalse(self.plans(per_net={self.net.GetNetname(): {"max_added_vias": 0}}))
        self.assertFalse(self.plans(max_added_length_mm=1))
        plan, = self.plans()
        self.assertEqual(sum(len(c["vias"]) for c in plan["changes"]), 1)
        core.apply(self.board, plan, self.limits)
        self.assertTrue(self.connected(self.board))
        self.assertIn(_uid(anchor), {_uid(i) for i in self.board.GetConnectivity().GetConnectedItems(aux)})

    def test_paired_search_limits_and_tapped_trace(self):
        aux, anchor = self.second_terminal()
        track = self.trace(aux, anchor)
        first, = self.plans(max_expansions=1, max_candidates=5, repair_radius_mm=1)
        self.assertEqual(first["moves"]["J1"], [4_000_001, 3_500_000, 90])
        group = k.PCB_GROUP(self.board)
        self.board.Add(group)
        group.AddItem(track)
        self.assertFalse(self.plans())
        group.RemoveItem(track)
        self.part("J6", 9_000_001, 6_000_000, aux.GetNet())
        self.assertFalse(self.plans())

    def test_validated_two_net_rotation_and_translation(self):
        aux, anchor = self.second_terminal()
        tracks = [self.trace(anchor, aux), self.trace(self.a, self.b)]
        with TemporaryDirectory() as folder:
            source = Path(folder) / "scratch.kicad_pcb"
            self.assertTrue(k.SaveBoard(str(source), self.board, True))
            source.with_suffix(".kicad_pro").write_text("{}")
            # All footprints are board-only, so the matching schematic is empty.
            source.with_suffix(".kicad_sch").write_text(
                '(kicad_sch (version 20250114) (generator "eeschema") (paper "A4") (lib_symbols))')
            original = core.fingerprint(source)
            before = validation.check(source)
            limits = dict(self.limits, objective="length", strategy="dense")
            plan, = placement.propose(core.load(source), before, limits)
            self.assertEqual(plan["version"], 2)
            self.assertEqual(list(plan["moves"]), ["J1"])
            x, y, angle = plan["moves"]["J1"]
            self.assertNotEqual((x, y), tuple(self.fp.GetPosition()))
            self.assertNotEqual(angle, self.fp.GetOrientationDegrees())
            self.assertLessEqual((x-self.fp.GetPosition().x)**2 + (y-self.fp.GetPosition().y)**2,
                                 5_000_000**2)
            self.assertEqual([c["net"] for c in plan["changes"]], limits["nets"])
            self.assertEqual([list(c["edits"]) for c in plan["changes"]], [[_uid(t)] for t in tracks])
            trial = core.copy_project(source, Path(folder) / "trial")
            core.stage(trial, plan, limits)
            verdict = validation.validate(source, trial, before, validation.check(trial), plan, limits)
            self.assertTrue(verdict["accepted"], verdict)
            self.assertLess(verdict["after"]["length_mm"], verdict["before"]["length_mm"])
            for key in ("opens", "violations", "parity", "vias"):
                self.assertEqual(verdict["after"][key], 0)
            self.assertEqual(core.fingerprint(source), original)
