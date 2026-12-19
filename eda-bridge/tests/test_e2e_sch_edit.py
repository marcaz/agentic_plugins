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


if __name__ == "__main__":
    unittest.main()
