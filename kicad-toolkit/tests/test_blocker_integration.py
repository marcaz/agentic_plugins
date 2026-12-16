"""Exercise an authorized two-net transaction end to end under the real KiCad CLI."""
from pathlib import Path
import tempfile
import unittest

import pcbnew as k

from benchmarks.blocked_fixtures import _Project, _rect, TARGET, PROTECTED, NM
from core import fingerprint
from toolkit import execute


class BlockerIntegration(unittest.TestCase):
    def test_move_blocker_and_verify_both_nets(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "input"
            directory.mkdir()
            p = _Project(directory/"crossing.kicad_pcb", "editable_crossing")
            p.outline(_rect(0,0,14*NM,14*NM))
            a,b = (6*NM,3*NM),(6*NM,9*NM)
            p.pad("J1", TARGET, (4*NM,6*NM))
            p.pad("J2", TARGET, (8*NM,6*NM))
            p.pad("J3", PROTECTED, a)
            p.pad("J4", PROTECTED, b)
            trace = k.PCB_TRACK(p.board)
            trace.SetStart(k.VECTOR2I(*a))
            trace.SetEnd(k.VECTOR2I(*b))
            trace.SetNet(p.net(PROTECTED))
            trace.SetWidth(250000)
            trace.SetLayer(k.F_Cu)
            p.board.Add(trace)
            p.save()
            before = fingerprint(p.path)
            options = dict(strategy="reroute",nets=[TARGET],reroute_nets=[PROTECTED],
                           max_candidates=1,max_added_vias=0,layers=[k.F_Cu])
            output = Path(root)/"result"
            result = execute("optimize_board",p.path,options,out=output)
            self.assertEqual(result["status"],"accepted",result)
            self.assertEqual(result["plan"].get("version"),2,result)
            self.assertNotIn("review_hash",result["plan"])
            self.assertEqual([x["net"] for x in result["plan"]["changes"]],[TARGET,PROTECTED])
            self.assertEqual(result["before"]["opens"],1)
            for metric in ("opens","violations","parity","vias"):
                self.assertEqual(result["after"][metric],0,result)
            self.assertEqual(fingerprint(p.path),before)
            self.assertTrue(Path(result["candidate"]).is_file())
