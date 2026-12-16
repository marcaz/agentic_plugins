"""The offline transaction boundary is independent of route generation."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pcbnew as k

import core
import live
from optimization.settings import settings
from toolkit import execute


class Transactions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.file = Path(temp.name) / "board.kicad_pcb"
        b = k.BOARD()
        for i,net in enumerate(("A","B")):
            b.Add(k.NETINFO_ITEM(b,net))
            y = i * 1000000
            core.apply(b,dict(net=net,add=[dict(layer=0,width=200000,
                       points=[[-1000000,y],[0,y]])]),{})
        self.assertTrue(k.SaveBoard(str(self.file), b, True))
        self.initial = self.file.read_bytes()
        self.plan = dict(version=2, net="A", objective="opens", changes=[
            dict(net=name,add=[dict(points=[[0,y],[1000000,y]], width=200000, layer=0)])
            for name,y in (("A",0),("B",1000000))])
        self.scope = settings(dict(strategy="reroute",nets=["A"],reroute_nets=["B"]))

    def test_denied_before_mutation(self):
        for opts in (dict(strategy="dense"),dict(reroute_nets=[]),
                     dict(protected_nets=["B"]),dict(nets=["C"])):
            with self.assertRaises(ValueError):
                core.stage(self.file,self.plan,{**self.scope,**opts})
            self.assertEqual(self.initial,self.file.read_bytes())

    def test_reject_ambiguous_intent(self):
        a,b = self.plan["changes"]
        for override in (dict(changes=[a,a]),dict(changes=[b,a]),dict(changes=[]),
                         dict(version=1),dict(version=True),dict(version=3),dict(add=[]),
                         dict(changes=[a,dict(b,moves={"R1":[0,0,90]})])):
            with self.assertRaises(ValueError):
                core.stage(self.file,{**self.plan,**override},self.scope)
        self.assertEqual(self.initial,self.file.read_bytes())

    def test_second_failure_discards_first_change(self):
        with patch("rerouting.check_scope"):
            self.plan["changes"][1]["add"][0]["width"] = -1
            with self.assertRaisesRegex(ValueError,"dimension"):
                core.stage(self.file,self.plan,self.scope)
            self.assertEqual(self.initial,self.file.read_bytes())
            self.plan["changes"][1]["add"][0]["width"] = 200000
            signature = core.stage(self.file,self.plan,self.scope)
            board = core.load(self.file)
            self.assertEqual(core.geometry_hash(board),signature)
            self.assertEqual(sorted(t.GetNetname() for t in board.GetTracks()),["A","A","B","B"])

    def test_live_excludes_v2(self):
        plan = dict(self.plan, source_hash="test")
        with patch("toolkit.subprocess.run") as proc:
            with self.assertRaisesRegex(ValueError, "offline"):
                execute("apply_candidate",self.file,self.scope,[plan],confirm=True)
            proc.assert_not_called()
        with patch("live.connection") as connection:
            with self.assertRaisesRegex(ValueError,"additive"):
                live.apply_candidate(self.file,dict(plan,add=[{}]),self.scope)
            connection.assert_not_called()

    def test_constraints(self):
        for invalid in (dict(strategy="auto"),dict(beam_width=True),dict(workers=0),
                        dict(max_expansions=-1),dict(max_seconds=float("inf")),
                        dict(repair_radius_mm=0),dict(protected_nets=["B"],reroute_nets=["B"])):
            with self.assertRaises(ValueError):
                settings(invalid)

    def test_supported_custom_floors(self):
        from geometry.rules import minimums
        board = core.load(self.file)
        self.file.with_suffix(".kicad_dru").write_text("""
        (version 1)
        (rule "track #1" (constraint clearance (min 5mil)))
        (rule "type" (severity warning) (constraint hole_size (min .3mm))
              (condition "A.Type == 'Via'"))
        (rule "exact" (condition "A.Net == 'A'") (constraint clearance (min 0.15mm)))
        (rule "ignored" (severity ignore) (constraint clearance (min 2mm)))
        # (rule "comment" (constraint clearance (min 3mm)))
        (rule "layer" (layer inner) (constraint track_width (min 1mm)))""")
        self.assertEqual(minimums(board,"A"),dict(clearance=150000,hole_size=300000))
        self.assertEqual(minimums(board,"a"),dict(clearance=127000,hole_size=300000))
