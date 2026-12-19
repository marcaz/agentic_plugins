"""EB-010 end to end: preview, reviewed plan file, apply through the real server and the simulated editor.

Synthetic data only. The topology mirrors the documented case with neutral labels (see test_wire_split).
"""
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import sheet_edit
from simbridge import NODE, SimBridge
from test_wire_split import groups_of, key, request, world

FIVE = [key("U1", "2"), key("C1", "2"), key("U1", "3"), key("R1", "1"), key("R2", "2")]
SPLIT = sorted([sorted([key("U1", "2"), key("C1", "2")]), sorted([key("U1", "3"), key("R1", "1"), key("R2", "2")])])


@unittest.skipUnless(NODE, "requires Node with built-in WebSocket")
class WireSplitEndToEnd(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.zip = self.dir / "backup.zip"
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("project.epru", '{"type":"DOCHEAD"}||{"docType":"SCH_PAGE","uuid":"page1"}|')

    def reviewed(self, sim, spec):
        plan = sheet_edit.preview(sim.rpc, "wire-split", spec)
        path = self.dir / "plan.json"
        path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        return json.loads(path.read_text(encoding="utf-8"))

    def test_split_end_to_end(self):
        with SimBridge(world=world()) as sim:
            before = sheet_edit.read_state(sim.rpc)
            self.assertEqual(len({before["pins"][k] for k in FIVE}), 1)
            plan = self.reviewed(sim, request())
            result = sheet_edit.apply(plan, str(self.zip), sim.rpc)
            self.assertEqual(result["outcome"], "completed", result)
            self.assertEqual([s["status"] for s in result["steps"]], ["completed", "completed"])
            self.assertEqual(result["editorVerification"]["state"], "verified")
            self.assertEqual(result["verification"]["state"], "verified")
            self.assertEqual(result["item"]["state"], "split")
            self.assertEqual(result["item"]["crossingsWithoutJunction"], [{"at": [50, 20], "replacement": 0, "with": "wg"}])
            after = sheet_edit.read_state(sim.rpc)
            self.assertEqual(groups_of(after["pins"], FIVE), SPLIT)
            for wid in ("w2", "w3"):
                self.assertEqual(after["wires"][wid], before["wires"][wid])
            self.assertEqual(after["components"], before["components"])
            seen = sim.inspect()
            self.assertEqual(seen["log"]["approvals"], 1)
            self.assertEqual([w["path"] for w in seen["log"]["writes"]],
                             ["sch_PrimitiveWire.modify", "sch_PrimitiveWire.create"])
            # Replaying the reviewed plan is stale and never writes again.
            with self.assertRaisesRegex(ValueError, "stale wire segments"):
                sheet_edit.apply(plan, str(self.zip), sim.rpc)
            self.assertEqual(len(sim.inspect()["log"]["writes"]), 2)

    def test_split_partial_end_to_end(self):
        # The branch is drawn as two wires meeting at the R1.1 pin; the first create fails natively.
        spec = request(replace=[{"line": [10, 20, 80, 20], "net": None}, {"line": [80, 20, 80, 40], "net": None}])
        with SimBridge(world=world(), fail={"sch_PrimitiveWire.create": "native create failed"}) as sim:
            plan = self.reviewed(sim, spec)
            result = sheet_edit.apply(plan, str(self.zip), sim.rpc)
            self.assertEqual(result["outcome"], "partial", result)
            self.assertEqual([s["status"] for s in result["steps"]], ["completed", "uncertain", "unattempted"])
            self.assertTrue(result["readbackRequired"])
            self.assertEqual(result["item"]["state"], "uncertain")
            self.assertIn("Do not retry automatically.", result["item"]["recovery"])
            self.assertNotEqual(result["verification"]["state"], "verified")
            seen = sim.inspect()
            self.assertEqual(seen["log"]["approvals"], 1)
            self.assertEqual([w["path"] for w in seen["log"]["writes"]],
                             ["sch_PrimitiveWire.modify", "sch_PrimitiveWire.create"])


if __name__ == "__main__":
    unittest.main()
