"""Disposable in-memory KiCad boards. No project or DRC process required."""
import copy
import json
import unittest

import pcbnew as k
from shapely import LineString

import core
from rerouting import analyze, check_scope, propose


MM = 1_000_000
PRIMARY, OTHER = "/pair[1]", "/pair[10]"


def uid(item):
    return item.m_Uuid.AsString()


def xy(x, y):
    return [x*MM, y*MM]


class ReroutingTests(unittest.TestCase):
    def setUp(self):
        self.board = k.BOARD()
        self.board.GetDesignSettings().m_MinClearance = 200_000
        edge = k.PCB_SHAPE(self.board)
        edge.SetLayer(k.Edge_Cuts)
        edge.SetShape(k.SHAPE_T_RECT)
        edge.SetStart(k.VECTOR2I(0, 0))
        edge.SetEnd(k.VECTOR2I(*xy(14, 14)))
        self.board.Add(edge)
        for name in (PRIMARY, OTHER):
            self.board.Add(k.NETINFO_ITEM(self.board, name))
        self.left = self.track((3, 6), (4, 6))
        self.right = self.track((9, 6), (8, 6))
        ids = [{"uuid": uid(t)} for t in (self.left, self.right)]
        self.report = {"unconnected_items": [{"items": ids}]}
        self.limits = dict(nets=[PRIMARY], strategy="reroute", max_added_vias=0,
                           max_candidates=2, layers=[k.F_Cu])

    def track(self, a, b, name=PRIMARY):
        t = k.PCB_TRACK(self.board)
        t.SetLayer(k.F_Cu)
        t.SetWidth(200_000)
        t.SetNet(self.board.FindNet(name))
        t.SetStart(k.VECTOR2I(*xy(*a)))
        t.SetEnd(k.VECTOR2I(*xy(*b)))
        self.board.Add(t)
        return t

    def pad(self, at, name):
        footprint = k.FOOTPRINT(self.board)
        self.board.Add(footprint)
        pad = k.PAD(footprint)
        footprint.Add(pad)
        pad.SetAttribute(k.PAD_ATTRIB_SMD)
        pad.SetSize(k.VECTOR2I(500_000, 500_000))
        layers = k.LSET()
        layers.AddLayer(k.F_Cu)
        pad.SetLayerSet(layers)
        pad.SetPosition(k.VECTOR2I(*xy(*at)))
        pad.SetNet(self.board.FindNet(name))
        return pad

    def plans(self, **options):
        signature = core.geometry_hash(self.board)
        limits = dict(self.limits, **options)
        plans = list(propose(self.board, self.report, limits))
        self.assertEqual(json.loads(json.dumps(plans)), plans)
        self.assertEqual(core.geometry_hash(self.board), signature)
        for plan in plans:
            check_scope(self.board, plan, limits)
        return plans

    def connected(self, *items):
        self.assertTrue(self.board.BuildConnectivity())
        ids = {uid(t) for t in self.board.GetConnectivity().GetConnectedItems(items[0])}
        self.assertTrue(set(map(uid, items[1:])).issubset(ids))

    def test_same_net_reconnect_and_budgets(self):
        plan, = self.plans(max_candidates=1, max_added_length_mm=4)
        self.assertEqual(plan["version"], 2)
        change, = plan["changes"]
        self.assertEqual(change["net"], PRIMARY)
        self.assertEqual(len(change["edits"]), 1)
        self.assertEqual(plan, self.plans()[0])
        for opts in (dict(strategy="dense"), dict(nets=[OTHER]), dict(layers=[k.B_Cu]),
                     dict(protected_nets=[PRIMARY]), dict(max_added_length_mm=3.999999),
                     dict(per_net={PRIMARY: {"max_added_length_mm": 3}}),
                     dict(repair_radius_mm=2), dict(max_seconds=1e-12)):
            self.assertEqual(self.plans(**opts), [])
        core.apply(self.board, plan, self.limits)
        self.connected(self.left, self.right)

    def test_blocker_displaced_and_both_nets_connected(self):
        top = self.track((6, 2), (6, 3), OTHER)
        bottom = self.track((6, 9), (6, 10), OTHER)
        blocker = self.track((6, 3), (6, 9), OTHER)
        self.limits["reroute_nets"] = [OTHER]
        plans = self.plans()
        self.assertEqual(len(plans), 2)
        self.assertEqual(plans, self.plans())
        self.assertIsNot(plans[0]["changes"][0], plans[1]["changes"][0])
        primary, secondary = plans[0]["changes"]
        self.assertEqual([primary["net"], secondary["net"]], [PRIMARY, OTHER])
        path = secondary["edits"][uid(blocker)]
        self.assertEqual((path[0], path[-1]), (xy(6, 3), xy(6, 9)))
        self.assertGreater(len(path), 2)
        self.assertGreaterEqual(LineString(path).distance(LineString(primary["add"][0]["points"])),
                                400_000)
        core.apply(self.board, plans[0], self.limits)
        self.connected(self.left, self.right)
        self.connected(top, blocker, bottom)

    def test_blockers_report_and_exact_permissions(self):
        blocker = self.track((6, 3), (6, 9), OTHER)
        self.left.SetLocked(True)
        self.right.SetLocked(True)
        stats = analyze(self.board, self.report, dict(self.limits, strategy="dense"))
        detail, = json.loads(json.dumps(stats))["blockers"]
        self.assertEqual(detail["uuid"], uid(blocker))
        self.assertFalse(detail["authorized"])
        for opts in (dict(nets=[PRIMARY, OTHER]), dict(reroute_nets=[OTHER.upper()]),
                     dict(reroute_nets=[OTHER], protected_nets=[OTHER]),
                     dict(reroute_nets=[OTHER], max_expansions=1),
                     dict(reroute_nets=[OTHER], per_net={OTHER: {"max_added_length_mm": 0}})):
            self.assertEqual(self.plans(**opts), [])
        self.assertTrue(self.plans(reroute_nets=[OTHER]))
        blocker.SetLocked(True)
        self.assertEqual(self.plans(reroute_nets=[OTHER]), [])
        blocker.SetLocked(False)
        group = k.PCB_GROUP(self.board)
        self.board.Add(group)
        group.AddItem(blocker)
        self.assertEqual(self.plans(reroute_nets=[OTHER]), [])

    def test_no_retraction_at_taps_or_ambiguous_gap(self):
        self.track((4, 6), (4, 5))
        self.track((8, 6), (8, 7))
        self.assertEqual(self.plans(), [])
        self.report["unconnected_items"][0]["items"][0]["uuid"] = "stale"
        self.assertEqual(self.plans(), [])

    def test_split_blocker_and_midpoint_tap(self):
        self.left.SetLocked(True)
        self.right.SetLocked(True)
        upper = self.track((6, 3), (6, 6), OTHER)
        lower = self.track((6, 6), (6, 9), OTHER)
        self.limits["reroute_nets"] = [OTHER]
        plan = self.plans()[0]
        edits = plan["changes"][1]["edits"]
        self.assertEqual(set(edits), {uid(upper), uid(lower)})
        self.assertEqual(sum(not route for route in edits.values()), 1)
        self.track((6, 6), (7, 5), OTHER)
        self.assertEqual(self.plans(), [])

    def test_pad_to_pad_and_blocker_pad_tap(self):
        left, right = self.pad((4, 6), PRIMARY), self.pad((8, 6), PRIMARY)
        self.report["unconnected_items"][0]["items"] = [{"uuid": uid(t)} for t in (left, right)]
        self.track((6, 3), (6, 9), OTHER)
        self.pad((6, 3), OTHER)
        self.pad((6, 9), OTHER)
        self.limits["reroute_nets"] = [OTHER]
        self.assertTrue(self.plans())
        self.pad((6, 4), OTHER)
        self.assertEqual(self.plans(), [])
        analysis = analyze(self.board, self.report, self.limits)
        self.assertEqual(analysis["skipped"]["possible_tap"], 1)

    def test_scope_via_deletion_and_oversize_copper(self):
        via = k.PCB_VIA(self.board)
        via.SetNet(self.board.FindNet(OTHER))
        via.SetLayerPair(k.F_Cu, k.B_Cu)
        via.SetWidth(600_000)
        via.SetDrill(300_000)
        via.SetPosition(k.VECTOR2I(*xy(13, 9)))
        self.board.Add(via)
        self.limits["reroute_nets"] = [OTHER]
        plan = self.plans()[0]
        plan["changes"].append(dict(net=OTHER, edits={uid(via): []}))
        with self.assertRaisesRegex(ValueError, "radius"):
            check_scope(self.board, plan, self.limits)
        plan["changes"][1] = dict(net=OTHER, vias=[dict(at=xy(6, 6), diameter=11*MM)])
        with self.assertRaisesRegex(ValueError, "radius"):
            check_scope(self.board, plan, self.limits)

    def test_scope_cannot_be_centered_on_new_island(self):
        plan = self.plans()[0]
        plan["changes"] = [dict(net=PRIMARY, add=[
            dict(layer=k.F_Cu, width=200_000, points=[xy(11, 12), xy(12, 12)])])]
        with self.assertRaisesRegex(ValueError, "anchor"):
            check_scope(self.board, plan, self.limits)

    def test_through_via_fallback_and_via_limits(self):
        self.left.SetLocked(True)
        self.right.SetLocked(True)
        top = self.track((6, 2), (6, 3), OTHER)
        bottom = self.track((6, 9), (6, 10), OTHER)
        blocker = self.track((6, 3), (6, 9), OTHER)
        self.limits.update(layers=[k.F_Cu, k.B_Cu], reroute_nets=[OTHER],
                           max_added_length_mm=4, max_added_vias=2)
        self.assertEqual(self.plans(max_added_vias=1), [])
        self.assertEqual(self.plans(layers=[k.F_Cu]), [])
        self.assertEqual(self.plans(per_net={OTHER: {"max_added_vias": 1}}), [])
        plan, = self.plans()
        secondary = plan["changes"][1]
        self.assertEqual(secondary["edits"], {uid(blocker): []})
        self.assertEqual(secondary["add"][0]["layer"], k.B_Cu)
        self.assertEqual(len(secondary["vias"]), 2)
        core.apply(self.board, plan, self.limits)
        self.connected(self.left, self.right)
        self.connected(top, bottom)

    def test_unrelated_obstacle_cannot_be_ignored(self):
        self.left.SetLocked(True)
        self.right.SetLocked(True)
        self.track((6, 3), (6, 9), OTHER)
        self.track((7, 3), (7, 9), OTHER)
        self.assertEqual(self.plans(reroute_nets=[OTHER]), [])

    def test_analysis_includes_gaps_beyond_first_candidate(self):
        first = self.track((6, 3), (6, 9), OTHER)
        next_left = self.track((3, 11), (4, 11))
        next_right = self.track((9, 11), (8, 11))
        second = self.track((6, 10), (6, 12), OTHER)
        self.report["unconnected_items"].append({
            "items": [{"uuid": uid(next_right)}, {"uuid": uid(next_left)}]})
        self.limits.update(max_candidates=1, reroute_nets=[OTHER])
        stats = analyze(self.board, self.report, self.limits)
        self.assertEqual(stats["gaps"], 2)
        self.assertEqual(stats["candidates"], 1)
        self.assertEqual({row["uuid"] for row in stats["blockers"]}, {uid(first), uid(second)})

    def test_same_net_real_detour_avoids_fixed_copper(self):
        blocker = self.track((6, 5), (6, 7), OTHER)
        blocker.SetLocked(True)
        plan = self.plans()[0]
        change, = plan["changes"]
        route, = change["edits"].values()
        self.assertGreater(len(route), 2)
        self.assertGreaterEqual(LineString(route).distance(LineString([xy(6, 5), xy(6, 7)])),
                                400_000)
        core.apply(self.board, plan, self.limits)
        self.connected(self.left, self.right)

    def test_remote_deletion_bend_addition_and_via(self):
        self.limits["reroute_nets"] = [OTHER]
        remote = self.track((12, 12), (13, 12), OTHER)
        same = self.track((12, 1), (13, 1))
        base = self.plans()[0]
        for net, extra in ((OTHER, {"edits": {uid(remote): []}}),
                           (PRIMARY, {"edits": {uid(same): [xy(5, 6), xy(6, 7)]}}),
                           (PRIMARY, {"add": [dict(points=[xy(6, 6), xy(12, 10)], width=200_000)]}),
                           (OTHER, {"vias": [dict(at=xy(11, 10), diameter=600_000)]})):
            plan = copy.deepcopy(base)
            if net == PRIMARY:
                for key, val in extra.items():
                    if key == "edits":
                        plan["changes"][0][key].update(val)
                    else:
                        plan["changes"][0][key] = val
            else:
                plan["changes"].append(dict(net=net, **extra))
            with self.assertRaisesRegex(ValueError, "radius"):
                check_scope(self.board, plan, self.limits)
        with self.assertRaisesRegex(ValueError, "radius"):
            check_scope(self.board, base, dict(self.limits, repair_radius_mm=2.599999))
        check_scope(self.board, base, dict(self.limits, repair_radius_mm=2.6))

    def test_shortcut_preserves_endpoints(self):
        a = self.track((5, 3), (7, 3))
        b = self.track((7, 3), (7, 5))
        plan, = self.plans(objective="length")
        change, = plan["changes"]
        self.assertEqual(set(change["edits"]), {uid(a), uid(b)})
        self.assertEqual(sorted(max(change["edits"].values(), key=len)), [xy(5, 3), xy(7, 5)])
        self.track((7, 3), (8, 3))
        self.assertEqual(self.plans(objective="length"), [])


if __name__ == "__main__":
    unittest.main()
