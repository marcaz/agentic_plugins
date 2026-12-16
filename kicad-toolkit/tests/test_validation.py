import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pcbnew as k

import core
import validation as v


def report(opens=(), violations=(), parity=()):
    return dict(unconnected_items=list(opens), violations=list(violations),
                schematic_parity=list(parity))


def cli_report(path, findings):
    return {"$schema": "https://schemas.kicad.org/drc.v1.json",
            "source": path.name, "coordinate_units": "mm", "ignored_checks": [],
            "date": "2026-01-01T10:00:00", "kicad_version": "10.0.8",
            "included_severities": ["error", "warning", "exclusion"], **findings}


def finding(*ids, kind="unconnected_items"):
    return dict(type=kind, severity="error", description="Test finding",
                items=[dict(uuid=uid, description="Pad [GND]", pos=dict(x=1, y=2)) for uid in ids])


def point(index):
    return [index * 10_000_000, 0]


def segment(a, b):
    return dict(layer=k.F_Cu, width=200_000, points=[point(a), point(b)])


class ValidationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name) / "original.kicad_pcb"
        self.trial = Path(temp.name) / "candidate.kicad_pcb"
        for path in (self.base, self.trial):
            path.with_suffix(".kicad_pro").write_text("{}")
            path.with_suffix(".kicad_sch").write_text("(kicad_sch)")
        board = k.BOARD()
        net = k.NETINFO_ITEM(board, "GND")
        board.Add(net)
        self.ids = []
        for i in range(1, 5):
            fp = k.FOOTPRINT(board)
            fp.SetReference(f"J{i}")
            fp.SetPosition(k.VECTOR2I(*point(i)))
            board.Add(fp)
            pad = k.PAD(fp)
            pad.SetNumber("1")
            pad.SetPosition(fp.GetPosition())
            pad.SetSize(k.VECTOR2I(1_000_000, 1_000_000))
            pad.SetNet(net)
            fp.Add(pad)
            self.ids.append(pad.m_Uuid.AsString())
        core.apply(board, dict(net="GND", add=[segment(1, 2)]), {})
        self.track = next(iter(board.GetTracks())).m_Uuid.AsString()
        self.assertTrue(k.SaveBoard(str(self.base), board, True))
        self.plan = dict(net="GND", objective="opens", add=[segment(2, 3)])
        a, b, c, d = self.ids
        self.before = report([finding(b, c), finding(c, d)])
        self.after = report([finding(a, d)])

    def stage(self, **limits):
        shutil.copyfile(self.base, self.trial)
        core.stage(self.trial, self.plan, limits)

    def checked(self, path, findings, *, status=None, during=None):
        # Exercise the real check and binding code with controlled KiCad output.
        def run(args, **kwargs):
            for flag in ("--all-track-errors", "--refill-zones", "--schematic-parity", "--severity-all"):
                self.assertIn(flag, args)
            Path(args[args.index("-o") + 1]).write_text(json.dumps(cli_report(path, findings)))
            if during:
                during()
            return status or subprocess.CompletedProcess(args, 0, "", "")

        with patch.object(v.subprocess, "run", run):
            return v.check(path)

    def verdict(self, **limits):
        return v.validate(self.base, self.trial, self.checked(self.base, self.before),
                          self.checked(self.trial, self.after), self.plan, limits)

    def rejected(self, reason, **limits):
        result = self.verdict(**limits)
        self.assertFalse(result["accepted"], result)
        self.assertIn(reason.lower(), " ".join(result["reasons"]).lower())

    def test_partial_connection_changes_airwire_endpoints(self):
        self.stage()
        result = self.verdict(max_added_length_mm=10)
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["after"], dict(tracks=2, length_mm=20, vias=0,
                                                opens=1, violations=0, parity=0))
        self.assertEqual(result["before"], v.metrics(self.base, self.checked(self.base, self.before)))

    def test_same_net_open_count_falls_but_ground_pad_disconnected(self):
        self.plan.update(edits={self.track: []}, add=[segment(2, 4)])
        self.stage()
        self.rejected("disconnected")

    def test_repeated_pad_ids_preserve_distinct_physical_connections(self):
        data = self.base.read_bytes()
        self.base.write_bytes(data.replace(self.ids[1].encode(), self.ids[0].encode()))
        self.before = report(violations=[finding(self.track, kind="track_dangling")])
        self.after = report()
        self.plan["objective"] = "violations"
        self.stage()
        result = self.verdict()
        self.assertTrue(result["accepted"], result)
        self.plan.update(edits={self.track: []}, add=[segment(2, 4)])
        self.stage()
        self.rejected("disconnected")

    def test_merge_and_preserve_first_segment_identity(self):
        core.stage(self.base, self.plan, {})
        board = core.load(self.base)
        other = next(t.m_Uuid.AsString() for t in board.GetTracks() if t.m_Uuid.AsString() != self.track)
        self.plan = dict(net="GND", objective="tracks",
                         edits={self.track: [point(1), point(3)], other: []})
        self.before = self.after
        self.stage()
        result = self.verdict(max_added_length_mm=0, max_added_vias=0)
        self.assertTrue(result["accepted"], result)
        self.plan["edits"] = {other: [point(1), point(3)], self.track: []}
        self.rejected("geometry")

    def test_via_deletion_requires_allowed_layers(self):
        via = dict(at=point(2), diameter=600_000, drill=300_000)
        core.stage(self.base, dict(net="GND", vias=[via]), {})
        board = core.load(self.base)
        uid = next(t.m_Uuid.AsString() for t in board.GetTracks() if t.GetClass() == "PCB_VIA")
        self.plan = dict(net="GND", objective="vias", edits={uid: []})
        self.after = self.before
        self.stage()
        result = self.verdict()
        self.assertTrue(result["accepted"], result)
        self.rejected("layer", layers=[k.F_Cu])

    def test_duplicate_and_replaced_findings(self):
        self.stage()
        first, second = [finding(uid, kind="clearance") for uid in self.ids[:2]]
        self.before["violations"] = [first, second]
        self.after["violations"] = [first, first]
        self.rejected("new violations")
        self.after["violations"] = []
        self.before["schematic_parity"] = [first]
        self.after["schematic_parity"] = [second]
        self.rejected("new schematic_parity")

    def test_strict_objective_and_budgets(self):
        self.plan["vias"] = [dict(at=point(3), diameter=600_000, drill=300_000)]
        self.stage()
        self.rejected("length budget", max_added_length_mm=9.999999)
        self.rejected("via budget", max_added_vias=0)
        self.plan["objective"] = "length"
        self.rejected("no improvement")
        self.plan["objective"] = "parity"
        self.rejected("unknown objective")

    def multi_net(self):
        board = core.load(self.base)
        net = k.NETINFO_ITEM(board, "SIG")
        board.Add(net)
        for i in (1, 2, 4):
            fp = board.FindFootprintByReference(f"J{i}")
            pad = k.PAD(fp)
            pad.SetNumber("2")
            pad.SetPosition(k.VECTOR2I(point(i)[0], 1_000_000))
            pad.SetSize(k.VECTOR2I(500_000, 500_000))
            pad.SetNet(net)
            fp.Add(pad)
        self.parallel = [[point(i)[0], 1_000_000] for i in (1, 2, 3)]
        line = dict(layer=k.F_Cu, width=200_000, points=self.parallel[:2])
        core.apply(board, dict(net="SIG", add=[line]), {})
        self.other = next(t.m_Uuid.AsString() for t in board.GetTracks() if t.GetNetname() == "SIG")
        self.assertTrue(k.SaveBoard(str(self.base), board, True))
        self.plan = dict(version=2, net="GND", objective="opens", changes=[
            dict(net="GND", add=[segment(2, 3)]),
            dict(net="SIG", edits={self.other: self.parallel[::2]})])
        return dict(nets=["GND"], strategy="reroute", reroute_nets=["SIG"], repair_radius_mm=20)

    def test_v2_whole_plan_replay_and_secondary_scope(self):
        limits = self.multi_net()
        self.stage(**limits)
        result = self.verdict(**limits)
        self.assertTrue(result["accepted"], result)
        self.assertEqual(result["after"]["length_mm"], 40)
        self.rejected("strategy", **dict(limits, strategy="dense"))
        self.rejected("blocker", **dict(limits, reroute_nets=["sig"]))
        self.rejected("protected", **dict(limits, protected_nets=["SIG"]))
        self.plan["changes"][1]["edits"][self.other] = self.parallel[:2]
        self.rejected("geometry", **limits)
        self.plan["changes"][1]["edits"] = {self.track: []}
        self.rejected("scope", **limits)

    def test_secondary_alone_cannot_justify_an_unchanged_primary(self):
        limits = self.multi_net()
        self.plan["changes"][0] = dict(net="GND", edits={self.track:[point(2),point(1)]})
        self.stage(**limits)
        self.rejected("primary net", **limits)

    def test_v2_secondary_budget_and_connectivity(self):
        limits = self.multi_net()
        self.plan["changes"][1]["vias"] = [dict(at=self.parallel[-1], diameter=600_000, drill=300_000)]
        self.stage(**limits)
        self.rejected("per-net length budget for SIG", per_net={"SIG": {"max_added_length_mm": 9.999999}},
                      **limits)
        self.rejected("per-net via budget for SIG", per_net={"SIG": {"max_added_vias": 0}}, **limits)
        result = self.verdict(per_net={"SIG": {"max_added_length_mm": 10, "max_added_vias": 1}}, **limits)
        self.assertTrue(result["accepted"], result)
        self.plan["changes"][1]["edits"][self.other] = self.parallel[1:]
        self.stage(**limits)
        self.rejected("disconnected", **limits)

    def test_v2_pair_assessed_after_both_changes_and_v1_checked(self):
        limits = self.multi_net()
        pair = dict(nets=["GND", "SIG"], width_mm=0.2, gap_mm=0.8, max_skew_mm=0, max_via_delta=0)
        self.stage(**limits)
        result = self.verdict(differential_pairs=[pair], **limits)
        self.assertTrue(result["accepted"], result)
        self.rejected("gap", differential_pairs=[dict(pair, gap_mm=0.799999)], **limits)
        self.plan = dict(self.plan["changes"][0], objective="opens")
        self.stage()
        self.rejected("skew", differential_pairs=[pair])
        self.rejected("per-net length", per_net={"GND": {"max_added_length_mm": 9}})

    def test_v2_move_requires_explicit_selection(self):
        self.multi_net()
        # Move the shared end of both leads, keeping their J1 ends fixed.
        x = point(2)[0] + 1_000_000
        self.plan["moves"] = {"J2": [x, 0, 0]}
        ground, signal = self.plan["changes"]
        ground["edits"] = {self.track: [point(1), [x, 0]]}
        ground["add"][0]["points"] = [[x, 0], point(3)]
        signal["edits"] = {self.other: [self.parallel[0], [x, 1_000_000]]}
        limits = dict(nets=["GND", "SIG"], movable=["J2"])
        self.stage(**limits)
        result = self.verdict(**limits)
        self.assertTrue(result["accepted"], result)
        self.rejected("selection", movable=["J2"])
        self.rejected("selection", movable=["J2"], nets=["GND"], reroute_nets=["SIG"])

    def test_stale_plan_and_snapshot_change_during_validation(self):
        self.stage()
        self.plan["source_hash"] = "stale"
        self.rejected("Stale project")
        self.plan["source_hash"] = core.fingerprint(self.base)
        check_components = v._components

        def mutate(board):
            self.trial.with_suffix(".kicad_dru").touch()
            return check_components(board)

        with patch.object(v, "_components", side_effect=mutate):
            self.rejected("Stale project")

    def test_trusted_scope_and_unplanned_geometry(self):
        self.stage()
        self.rejected("protected", protected_nets=["GND"])
        self.rejected("selection", nets=["gnd"])
        self.rejected("layer", layers=[k.B_Cu])
        self.plan["add"][0]["width"] += 1
        self.rejected("geometry")

    def test_locked_edit(self):
        board = core.load(self.base)
        next(iter(board.GetTracks())).SetLocked(True)
        k.SaveBoard(str(self.base), board, True)
        self.stage()
        self.plan["edits"] = {self.track: []}
        self.rejected("locked")

    def test_moved_footprint_and_pad_net_tampering(self):
        self.plan["moves"] = {"J4": [41_000_000, 0, 90]}
        self.stage(movable=["J4"])
        self.rejected("unauthorized")
        result = self.verdict(movable=["J4"])
        self.assertTrue(result["accepted"], result)
        board = core.load(self.trial)
        next(iter(board.GetPads())).SetNetCode(0)
        k.SaveBoard(str(self.trial), board, True)
        self.rejected("pad", movable=["J4"])

    def test_changed_rules(self):
        self.stage()
        self.trial.with_suffix(".kicad_dru").write_text("(version 1)")
        self.rejected("rules")

    def test_separately_bound_candidate_cannot_change_a_child_sheet(self):
        self.base.with_suffix(".kicad_sch").write_text('(property "Sheetfile" "child.kicad_sch")')
        (self.base.parent / "child.kicad_sch").write_text("(kicad_sch)")
        self.trial = core.copy_project(self.base, self.base.parent / "other")
        core.stage(self.trial, self.plan, {})
        (self.trial.parent / "child.kicad_sch").write_text("(kicad_sch)\n")
        self.rejected("child.kicad_sch")

    def test_embedded_board_setting_and_ignored_checks(self):
        self.stage()
        self.after["ignored_checks"] = [dict(key="clearance", description="Clearance")]
        self.rejected("DRC settings")
        del self.after["ignored_checks"]
        data = self.trial.read_bytes()
        self.assertIn(b"(thickness 1.6)", data)
        self.trial.write_bytes(data.replace(b"(thickness 1.6)", b"(thickness 2.0)", 1))
        self.rejected("board rules")

    def test_unbound_reports_cannot_claim_no_op_improvement(self):
        noop = dict(net="GND", objective="opens")
        for before, after in ((self.before, self.after),
                              (cli_report(self.base, self.before), cli_report(self.base, self.after))):
            result = v.validate(self.base, self.base, before, after, noop, {})
            self.assertFalse(result["accepted"], result)
            with self.assertRaises(ValueError):
                v.metrics(self.base, before)

    def test_bound_reports_survive_json_and_project_copy(self):
        self.stage()
        before = self.checked(self.base, self.before)
        after = self.checked(self.trial, self.after)
        cached = json.loads(json.dumps(before, sort_keys=True))
        other = core.copy_project(self.base, self.base.parent / "other")
        result = v.validate(other, self.trial, cached, after, self.plan, {})
        self.assertTrue(result["accepted"], result)
        self.assertEqual(v.metrics(other, cached), result["before"])
        self.assertEqual(cached, before)

    def test_incomplete_or_modified_reports_fail_on_either_side(self):
        self.stage()
        before = self.checked(self.base, self.before)
        after = self.checked(self.trial, self.after)
        for index in (0, 1):
            for field, reason in (("violations", "Missing DRC"), ("date", "incomplete"),
                                  ("unconnected_items", "modified DRC")):
                with self.subTest(index=index, field=field):
                    pair = json.loads(json.dumps([before, after]))
                    if field == "unconnected_items":
                        pair[index][field][0]["items"][0]["pos"]["x"] += 1
                    else:
                        del pair[index][field]
                    result = v.validate(self.base, self.trial, *pair, self.plan, {})
                    self.assertFalse(result["accepted"], result)
                    self.assertIn(reason, " ".join(result["reasons"]))

    def test_stale_board_and_project_inputs(self):
        self.stage()
        before = self.checked(self.base, self.before)
        after = self.checked(self.trial, self.after)
        for path in (self.base, self.trial, self.base.with_suffix(".kicad_pro"),
                     self.trial.with_suffix(".kicad_sch")):
            with self.subTest(path=path):
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                result = v.validate(self.base, self.trial, before, after, self.plan, {})
                self.assertFalse(result["accepted"], result)
                self.assertIn("Stale project", " ".join(result["reasons"]))
                path.write_bytes(original)
        self.base.with_suffix(".kicad_dru").write_text("(version 1)")
        with self.assertRaisesRegex(ValueError, "Stale project"):
            v.metrics(self.base, before)

    def test_project_changes_during_check(self):
        with self.assertRaisesRegex(ValueError, "changed during DRC"):
            self.checked(self.base, self.before, during=lambda: self.base.with_suffix(".kicad_dru").touch())

    def test_check_full_output_and_failed_parity(self):
        status = subprocess.CompletedProcess([], 0, "", "")
        checked = self.checked(self.base, self.before, status=status)
        v._verify_binding(checked, self.base)
        status.stderr = "11:07:21 PM: Font 'Avenir Black' not found; substituting 'Noto Sans Bold'.\n"
        self.assertEqual(self.checked(self.base, self.before, status=status), checked)
        status.stdout = "Failed to fetch schematic netlist for parity tests."
        with self.assertRaises(ValueError):
            self.checked(self.base, self.before, status=status)
        self.before["unconnected_items"][0]["items"][0]["pos"] = {}
        with self.assertRaises(ValueError):
            self.checked(self.base, self.before)


if __name__ == "__main__":
    unittest.main()
