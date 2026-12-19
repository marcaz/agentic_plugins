"""End-to-end: preview, review file round trip and guarded apply through the real server and the simulated
editor (tests/fake_editor.js). Synthetic data only."""
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import sheet_edit
from simbridge import NODE, SimBridge


@unittest.skipUnless(NODE, "requires Node with built-in WebSocket")
class SheetEditEndToEnd(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.zip = Path(temp.name) / "backup.zip"
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("project.epru", '{"type":"DOCHEAD"}||{"docType":"SCH_PAGE","uuid":"page1"}|')

    def reviewed(self, sim, edit, request):
        plan = sheet_edit.preview(sim.rpc, edit, request)
        self.assertEqual(set(plan), sheet_edit.PLAN_KEYS)
        return json.loads(json.dumps(plan, ensure_ascii=False))  # as read back from the reviewed plan file

    def test_text_replace_end_to_end(self):
        new = "Geändert ✓ 中文\nzweite Zeile\n"
        with SimBridge() as sim:
            before = sim.inspect()["world"]["texts"]["t1"]
            request = {"page": "page1", "textId": "t1", "expect": before["Content"], "new": new}
            plan = self.reviewed(sim, "text-replace", request)
            self.assertEqual(plan["review"]["after"], {"content": new})
            result = sheet_edit.apply(plan, str(self.zip), sim.rpc)
            self.assertEqual(result["outcome"], "completed", result)
            self.assertEqual(result["item"], {"textReplaced": True, "unicodePreserved": True,
                                              "multilinePreserved": True, "state": "replaced"})
            seen = sim.inspect()
            self.assertEqual(seen["world"]["texts"]["t1"], dict(before, Content=new))
            self.assertEqual(seen["log"]["approvals"], 1)
            self.assertEqual([w["path"] for w in seen["log"]["writes"]], ["sch_PrimitiveText.modify"])
            # The same reviewed plan is now stale: refused before any write.
            with self.assertRaisesRegex(ValueError, "stale prior text"):
                sheet_edit.apply(plan, str(self.zip), sim.rpc)
            self.assertEqual(len(sim.inspect()["log"]["writes"]), 1)

    def nc_request(self):
        # CLI-shaped request: --line values arrive as floats and are normalised to the native integers.
        return {"designator": "U1", "pin": "2", "flagId": "u1p2", "line": [10.0, 10.0, 50.0, 10.0, 50.0, 0.0],
                "net": None}

    def test_nc_wire_end_to_end(self):
        world = {"pinRows": {
            "u1": [{"PrimitiveId": "u1p1", "PinNumber": "1", "PinName": "IO1", "X": 10, "Y": 0, "NoConnected": False},
                   {"PrimitiveId": "u1p2", "PinNumber": "2", "PinName": "IO2", "X": 10, "Y": 10, "NoConnected": True},
                   {"PrimitiveId": "u1p3", "PinNumber": "3", "PinName": "IO3", "X": 10, "Y": 20, "NoConnected": True}],
            "r1": [{"PrimitiveId": "r1p1", "PinNumber": "1", "PinName": "A", "X": 90, "Y": 0, "NoConnected": False},
                   {"PrimitiveId": "r1p2", "PinNumber": "2", "PinName": "B", "X": 110, "Y": 0, "NoConnected": False}]}}
        with SimBridge(world=world) as sim:
            plan = self.reviewed(sim, "nc-wire", self.nc_request())
            self.assertEqual([s["op"] for s in plan["steps"]], ["pin.noConnect", "wire.create"])
            self.assertEqual(plan["request"]["line"], [10, 10, 50, 10, 50, 0])
            self.assertEqual(plan["expect"]["pins"], {'["U1","2"]': {"sameAs": '["R1","1"]'}})
            self.assertEqual(plan["review"]["otherFlaggedPinsUntouched"], ["u1p3"])
            result = sheet_edit.apply(plan, str(self.zip), sim.rpc)
            self.assertEqual(result["outcome"], "completed", result)
            self.assertEqual(result["item"], {"flagRemoval": "completed", "wiring": "completed", "state": "converted"})
            seen = sim.inspect()
            rows = {r["PrimitiveId"]: r["NoConnected"] for r in seen["world"]["pinRows"]["u1"]}
            self.assertEqual(rows, {"u1p1": False, "u1p2": False, "u1p3": True})
            self.assertEqual([w["path"] for w in seen["log"]["writes"]],
                             ["sch_PrimitivePin.modify", "sch_PrimitiveWire.create"])
            self.assertEqual(seen["log"]["approvals"], 1)
            # The flag is gone now: the same reviewed plan is stale and refused before any write.
            with self.assertRaisesRegex(ValueError, "stale or missing flag"):
                sheet_edit.apply(plan, str(self.zip), sim.rpc)
            self.assertEqual(len(sim.inspect()["log"]["writes"]), 2)

    def test_nc_wire_partial_result_end_to_end(self):
        with SimBridge(fail={"sch_PrimitiveWire.create": "synthetic create failure"}) as sim:
            plan = self.reviewed(sim, "nc-wire", self.nc_request())
            result = sheet_edit.apply(plan, str(self.zip), sim.rpc)
            self.assertNotEqual(result["outcome"], "completed")
            self.assertTrue(result["readbackRequired"])
            self.assertEqual([s["status"] for s in result["steps"]], ["completed", "uncertain"])
            item = result["item"]
            self.assertEqual((item["flagRemoval"], item["wiring"]), ("completed", "uncertain"))
            self.assertIn("synthetic create failure", item["errors"]["wiring"])
            self.assertEqual(item["recovery"][0], "Do not retry automatically.")
            self.assertEqual(sim.inspect()["log"]["approvals"], 1)


if __name__ == "__main__":
    unittest.main()
