"""Wave-1 contract: the Python sheet-edit apply path through the real server and the simulated editor.

Synthetic data only (tests/fake_editor.js). A synthetic item planner stands in for the wave-2 item modules.
"""
import json
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import sheet_edit
from simbridge import NODE, SimBridge


def planner():
    module = types.ModuleType("wave1_contract_item")

    def prepare_text_replace(rpc, request):
        return dict(request)

    def build_text_replace(state, request):
        steps = [{"op": "text.modify", "id": key, "before": state["texts"][key], "set": {"content": content}}
                 for key, content in sorted(request["edits"].items())]
        return {"steps": steps, "expect": {"pins": {}, "groups": [], "unchanged": "all-other"},
                "review": {"texts": sorted(request["edits"])}}

    def interpret_text_replace(plan, rows, verification):
        return {"textReplaced": all(r["status"] == "completed" for r in rows)}

    module.prepare_text_replace = prepare_text_replace
    module.build_text_replace = build_text_replace
    module.interpret_text_replace = interpret_text_replace
    return module


@unittest.skipUnless(NODE, "requires Node with built-in WebSocket")
class Wave1Contract(unittest.TestCase):
    def setUp(self):
        sys.modules["wave1_contract_item"] = planner()
        self.addCleanup(sys.modules.pop, "wave1_contract_item", None)
        edits = patch.dict(sheet_edit.EDITS, {"text-replace": ("wave1_contract_item", "text_replace")})
        edits.start()
        self.addCleanup(edits.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.zip = Path(temp.name) / "backup.zip"
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("project.epru", '{"type":"DOCHEAD"}||{"docType":"SCH_PAGE","uuid":"page1"}|')

    def preview(self, sim, content="Neu Ω\nline 2"):
        plan = sheet_edit.preview(sim.rpc, "text-replace", {"edits": {"t1": content}})
        self.assertEqual(set(plan), sheet_edit.PLAN_KEYS)
        self.assertEqual(plan["expected"]["pcb"], "page1")
        return json.loads(json.dumps(plan, ensure_ascii=False))  # as read back from the reviewed plan file

    def test_text_replace_plan_applies_once_and_verifies(self):
        with SimBridge() as sim:
            plan = self.preview(sim)
            result = sheet_edit.apply(plan, str(self.zip), sim.rpc)
            self.assertEqual(result["outcome"], "completed", result)
            self.assertEqual([s["status"] for s in result["steps"]], ["completed"])
            self.assertEqual(result["editorVerification"]["state"], "verified")
            self.assertEqual(result["verification"]["state"], "verified")
            self.assertEqual(result["item"], {"textReplaced": True})
            seen = sim.inspect()
            self.assertEqual(seen["world"]["texts"]["t1"]["Content"], "Neu Ω\nline 2")
            self.assertEqual(seen["log"]["approvals"], 1)

    def test_stale_plan_is_rejected_before_any_write(self):
        with SimBridge() as sim:
            plan = self.preview(sim)
            sim.inspect({"texts": {"t1": dict(plan["baseline"]["texts"]["t1"], Content="changed elsewhere")}})
            # Python regeneration refuses first.
            with self.assertRaisesRegex(ValueError, "no longer matches"):
                sheet_edit.apply(plan, str(self.zip), sim.rpc)
            # With regeneration bypassed, the extension's baseline check refuses and Python reports not_applied.
            with patch.object(sheet_edit, "regenerate"):
                result = sheet_edit.apply(plan, str(self.zip), sim.rpc)
            self.assertEqual(result["outcome"], "not_applied", result)
            self.assertTrue(result["error"].startswith("stale sheet-edit plan"), result["error"])
            seen = sim.inspect()
            self.assertEqual(seen["log"]["writes"], [])
            self.assertEqual(seen["log"]["approvals"], 0)
            self.assertEqual(seen["world"]["texts"]["t1"]["Content"], "changed elsewhere")

    def test_extension_step_refusal_maps_to_not_applied(self):
        with SimBridge() as sim:
            plan = self.preview(sim)
            plan["steps"][0]["before"] = {}
            with patch.object(sheet_edit, "regenerate"):
                result = sheet_edit.apply(plan, str(self.zip), sim.rpc)
            self.assertEqual(result["outcome"], "not_applied", result)
            self.assertTrue(result["error"].startswith("refused step 0"), result["error"])
            self.assertEqual(sim.inspect()["log"]["writes"], [])

    def test_client_timeout_during_apply_is_incomplete_not_a_crash(self):
        with SimBridge() as sim:
            plan = self.preview(sim)

            def rpc(op, **kw):
                if op == "apply_plan":
                    raise TimeoutError("timed out")
                return sim.rpc(op, **kw)
            result = sheet_edit.apply(plan, str(self.zip), rpc)
            self.assertEqual(result["outcome"], "incomplete", result)
            self.assertTrue(result["readbackRequired"])
            self.assertEqual({s["status"] for s in result["steps"]}, {"uncertain"})


if __name__ == "__main__":
    unittest.main()
