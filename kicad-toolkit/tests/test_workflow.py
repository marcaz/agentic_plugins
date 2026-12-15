from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pcbnew as k

import core
import live
from optimization import optimize, settings
from toolkit import execute


class Workflow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.out = root/"export"
        self.path = root/"input"/"test.kicad_pcb"
        self.path.parent.mkdir()
        board = k.BOARD()
        board.Add(k.NETINFO_ITEM(board,"SIGNAL"))
        core.apply(board, dict(net="SIGNAL", add=[dict(layer=0, width=200000,
                   points=[[i*1000000,0] for i in range(4)])]), {})
        self.assertTrue(k.SaveBoard(str(self.path), board, True))
        self.path.with_suffix(".kicad_pro").write_text("{}")
        self.path.with_suffix(".kicad_sch").write_text('(property "Sheetfile" "sub/child.kicad_sch")')
        self.child = self.path.parent/"sub"/"child.kicad_sch"
        self.child.parent.mkdir()
        self.child.write_text("test")
        self.original = core.fingerprint(self.path)
        # Mock external reports and their binding. Geometry and validation run in KiCad.
        self.enterContext(patch("validation._verify_binding"))
        self.check = self.enterContext(patch("validation.check",return_value={
            "violations":[], "unconnected_items":[], "schematic_parity":[]}))

    def test_schematic_and_rules_stale(self):
        plan = dict(source_hash=self.original, net="SIGNAL", objective="tracks")
        self.child.write_text("changed")
        self.assertNotEqual(core.fingerprint(self.path),self.original)
        self.child.write_text("test")
        self.path.with_suffix(".kicad_dru").write_text("(version 1)")
        result = execute("validate_candidate",self.path,plans=[plan],out=self.out)
        self.assertEqual(result["trials"][0]["reasons"],["Stale project"])
        self.assertFalse(self.out.exists())

    def test_replan_and_export(self):
        result = optimize(self.path,dict(max_rounds=4,objective="tracks"),self.out)
        self.assertEqual(result["status"],"accepted")
        self.assertEqual(result["before"]["tracks"],3)
        self.assertEqual(result["after"]["tracks"],1)
        self.assertEqual([s["status"] for s in result["rounds"]],["accepted","accepted","rejected"])
        self.assertEqual(self.check.call_count,3)
        self.assertTrue(all("review_hash" not in s["plan"] for s in result["rounds"] if s["plan"]))
        self.assertEqual(core.fingerprint(self.path),self.original)
        self.assertEqual((self.out/"sub"/self.child.name).read_text(),"test")
        self.assertEqual(core.geometry_hash(core.load(result["candidate"])),result["geometry_hash"])

    def test_compare_and_reject(self):
        plan = execute("plan_repair",self.path)["proposals"][0]
        bad = dict(plan, edits={})
        verdict = execute("compare_candidates",self.path,plans=[bad,plan])
        self.assertEqual(verdict["selected"],1)
        self.assertFalse(verdict["trials"][0]["accepted"])
        for changed, limits in ((dict(verdict["plan"], edits={}),{}),
                                (verdict["plan"],{"max_added_vias":3}), (plan,{})):
            with self.assertRaisesRegex(ValueError,"Validate and review"):
                execute("apply_candidate",self.path,limits,[changed],confirm=True)
        for limits in (dict(protected_nets=["SIGNAL"]), dict(nets=["OTHER"]),
                       dict(layers=[2]), dict(objective="opens")):
            self.assertEqual(execute("validate_candidate",self.path,limits,[plan])["status"],"rejected")

    def test_incomplete_check_aborts_export(self):
        empty = self.check.return_value
        self.check.side_effect = [empty, empty, ValueError("DRC incomplete")]
        with self.assertRaisesRegex(ValueError,"DRC incomplete"):
            optimize(self.path,dict(max_rounds=3),self.out)
        self.assertFalse(self.out.exists())

    def test_changed_intermediate_aborts_export(self):
        from optimization import _round
        def mutate(*args):
            step = _round(*args)
            Path(step["candidate"]).with_suffix(".kicad_dru").write_text("(version 1)")
            return step
        with patch("optimization._round",side_effect=mutate):
            with self.assertRaisesRegex(ValueError,"intermediate"):
                optimize(self.path,dict(max_rounds=3),self.out)
        self.assertFalse(self.out.exists())

    def test_reject_invalid_scope_and_overwrites(self):
        for opts in (dict(max_candidates=True), dict(max_rounds=0), dict(max_added_vias=-1),
                     dict(max_added_length_mm=float("nan")),dict(layers=[False]),dict(nets=[])):
            with self.assertRaises(ValueError):
                settings(opts)
        for out in (self.path.parent,self.path.parent/"nested",self.out.parent):
            with self.assertRaises(ValueError):
                optimize(self.path,{},out)

    def test_live_refuses_before_writing(self):
        with self.assertRaisesRegex(ValueError,"confirmation"):
            execute("rollback_candidate",self.path,receipt="test")
        with self.assertRaisesRegex(ValueError,"additive"):
            live.apply_candidate(self.path,dict(source_hash=self.original, edits={"x":[]}),{})
        with patch("live.sha",return_value="changed"):
            from unittest.mock import Mock
            board = Mock()
            with self.assertRaisesRegex(ValueError,"Concurrent"):
                live.remove(board,["uuid"],"before","after")
            board.begin_commit.assert_not_called()
