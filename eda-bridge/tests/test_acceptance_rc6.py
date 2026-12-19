"""rc.6 acceptance: every guarded write kind needs a plan, the token, a recovery ZIP with the page, the live
context, a matching extension and a regenerated plan equal to the reviewed one. Synthetic data only."""
import argparse
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import bridge_commands
import sheet_edit
import workflow
from simbridge import NODE, SimBridge
from version import VERSION

HERE = Path(__file__).resolve().parent.parent
CTX = dict(project="proj", pcb="page1", type=1, tab="tab1", session="s1")
DOC = dict(uuid="page1", documentType=1, parentProjectUuid="proj", tabId="tab1")
EXPECT = {"pins": {}, "groups": [], "unchanged": "all-other"}

# One structurally valid reviewed plan per write kind. The requests are well formed for the real item
# planners, but the synthetic editor state below never matches them, so regeneration must refuse.
STEPS = {
    "text-replace": [{"op": "text.modify", "id": "t1", "before": {"Content": "old"}, "set": {"content": "new"}}],
    "nc-wire": [{"op": "pin.noConnect", "id": "u1p2", "component": "u1", "ref": "U1", "number": "2",
                 "before": {"NoConnected": True}, "set": {"noConnected": False}},
                {"op": "wire.create", "line": [10, 10, 50, 10], "net": None, "allowContacts": [[50, 10]]}],
    "wire-split": [{"op": "wire.modify", "id": "w1", "before": {"Line": [0, 0, 20, 0]},
                    "set": {"line": [0, 0, 10, 0]}},
                   {"op": "wire.create", "line": [10, 0, 10, 10], "net": None, "allowContacts": []}],
    "device-replace": [{"op": "component.modify", "id": "u1", "before": {"Designator": "U1"},
                        "set": {"name": "Other"}}],
    "footprint-bind": [{"op": "component.modify", "id": "u1", "before": {"Designator": "U1"},
                        "set": {"footprint": {"uuid": "fp-new", "libraryUuid": "project"}}}],
}
REQUESTS = {
    "text-replace": {"page": "page1", "textId": "t1", "expect": "old", "new": "new"},
    "nc-wire": {"designator": "U1", "pin": "2", "flagId": "u1p2", "line": [10, 10, 50, 10], "net": None},
    "wire-split": {"wire": "w1", "locked": False, "expectedSegments": [[0, 0, 20, 0]],
                   "expectedPins": ['["U1","1"]', '["R1","1"]'], "retain": [[0, 0, 10, 0]],
                   "replace": [{"line": [10, 0, 10, 10], "net": None}],
                   "expectedGroups": [['["U1","1"]'], ['["R1","1"]']]},
    "device-replace": {"designator": "U1", "libraryUuid": "lib", "deviceUuid": "dev-new", "symbol": "keep",
                       "footprint": "keep", "pinMap": None, "installedPcb": None},
    "footprint-bind": {"bindings": [{"ref": "U1", "componentId": "u1",
                                     "expectFootprint": {"uuid": "fp-old", "libraryUuid": "lib"},
                                     "newFootprint": {"uuid": "fp-new", "libraryUuid": "project"}}]},
}


def live_state():
    """A sheet that no longer holds the reviewed targets (text changed, flag gone, wire moved)."""
    return {"context": dict(CTX),
            "components": {"u1": {"PrimitiveId": "u1", "Designator": "U1", "Footprint": {"uuid": "fp-x",
                                                                                         "libraryUuid": "lib"}}},
            "wires": {"w1": {"PrimitiveId": "w1", "Line": [0, 0, 30, 0], "Net": "", "PrimitiveLock": False}},
            "pins": {'["U1","1"]': "A", '["U1","2"]': "", '["R1","1"]': "B"},
            "pinRows": {"u1": [{"PrimitiveId": "u1p2", "PinNumber": "2", "X": 10, "Y": 10, "NoConnected": False}]},
            "texts": {"t1": {"PrimitiveId": "t1", "Content": "edited meanwhile", "X": 1, "Y": 2}},
            "coverage": {"texts": "complete", "pinRows": "complete", "nc": "complete"}}


def reviewed_plan(edit):
    state = live_state()
    return {"kind": "sheet-edit", "format": 1, "edit": edit, "expected": dict(CTX), "request": REQUESTS[edit],
            "baseline": {k: copy.deepcopy(state[k]) for k in sheet_edit.BASELINE}, "steps": STEPS[edit],
            "expect": dict(EXPECT), "review": {}}


class Editor:
    """Synthetic editor behind rpc. Records every op; library reads fail like an error reply."""
    def __init__(self, context=None, extension=VERSION, edits=None):
        self.calls, self.context, self.extension = [], context or dict(CTX), extension
        self.edits = {k: True for k in sheet_edit.STEP_FIELDS} if edits is None else edits

    def __call__(self, op, **kw):
        self.calls.append(op)
        if op == "info":
            return dict(context=dict(self.context), doc=dict(DOC), protocol=2, extension=self.extension,
                        sheetEdits=dict(self.edits))
        if op == "sheet_state":
            return live_state()
        if op == "apply_plan":
            raise AssertionError("apply_plan must not be reached")
        raise SystemExit(op + " failed: unsupported in the synthetic editor")


class GuardMatrix(unittest.TestCase):
    """S&S-4: each new write kind is refused before any write without every guard."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.zip = self.backup("page1")
        token = patch.dict(os.environ, FC_BRIDGE_TOKEN="synthetic")
        token.start()
        self.addCleanup(token.stop)

    def backup(self, page):
        path = self.dir / (page + ".zip")
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("project.epru", '{"type":"DOCHEAD"}||{"docType":"SCH_PAGE","uuid":"%s"}|' % page)
        return str(path)

    def test_every_write_kind_is_registered_once_and_uses_catalogued_ops(self):
        self.assertEqual(set(sheet_edit.EDITS), set(STEPS))
        self.assertEqual(set(workflow.SHEET_EDITS), set(sheet_edit.EDITS))
        self.assertEqual(sorted(bridge_commands.EDIT_COMMANDS.values()), sorted(sheet_edit.EDITS))
        for edit, ops in workflow.SHEET_EDITS.items():
            self.assertTrue(set(ops) <= set(sheet_edit.STEP_FIELDS), edit)
            self.assertEqual({s["op"] for s in STEPS[edit]}, set(ops), edit)
            sheet_edit.check_plan(reviewed_plan(edit))
            for stage in ("request_from", "prepare", "build", "interpret"):
                self.assertTrue(callable(sheet_edit.item(edit, stage)), (edit, stage))

    def test_missing_token_refused_before_any_editor_call(self):
        for edit in STEPS:
            editor = Editor()
            with patch.dict(os.environ, FC_BRIDGE_TOKEN=""):
                with self.assertRaisesRegex(ValueError, "FC_BRIDGE_TOKEN", msg=edit):
                    sheet_edit.apply(reviewed_plan(edit), self.zip, editor)
            self.assertEqual(editor.calls, [], edit)

    def test_recovery_zip_without_page_refused_before_any_editor_call(self):
        other = self.backup("other-page")
        for edit in STEPS:
            editor = Editor()
            with self.assertRaisesRegex(ValueError, "must contain the reviewed schematic page", msg=edit):
                sheet_edit.apply(reviewed_plan(edit), other, editor)
            self.assertEqual(editor.calls, [], edit)

    def test_context_extension_and_capability_guards(self):
        cases = [(Editor(context=dict(CTX, session="s2")), "another page or session"),
                 (Editor(context=dict(CTX, project="other")), "another page or session"),
                 (Editor(extension="1.0.0-rc.5"), "matching extension"),
                 (Editor(edits={}), "does not support")]
        for edit in STEPS:
            for editor, message in cases:
                editor.calls.clear()
                with self.assertRaisesRegex(ValueError, message, msg=edit):
                    sheet_edit.apply(reviewed_plan(edit), self.zip, editor)
                self.assertEqual(editor.calls, ["info"], (edit, message))

    def test_stale_plan_rejected_for_every_kind_without_apply(self):
        # Regeneration from live state refuses each reviewed plan with the item planner's own reason.
        reasons = {"text-replace": "stale prior text", "nc-wire": "stale or missing flag",
                   "wire-split": "stale wire segments", "device-replace": "designator not found",
                   "footprint-bind": "not readable from the project library"}
        for edit in STEPS:
            editor = Editor()
            with self.assertRaisesRegex(ValueError, reasons[edit], msg=edit):
                sheet_edit.apply(reviewed_plan(edit), self.zip, editor)
            self.assertNotIn("apply_plan", editor.calls, edit)
            self.assertEqual(editor.calls[0], "info", edit)  # guards passed; refused during regeneration
            self.assertGreater(len(editor.calls), 1, edit)

    def test_tampered_plan_and_malformed_steps_refused(self):
        for edit in STEPS:
            plan = reviewed_plan(edit)
            plan["steps"][0]["raw"] = "sch_PrimitiveWire.delete"
            with self.assertRaisesRegex(ValueError, "unexpected or missing fields"):
                sheet_edit.apply(plan, self.zip, Editor())
            plan = dict(reviewed_plan(edit), extra=True)
            with self.assertRaisesRegex(ValueError, "malformed"):
                sheet_edit.apply(plan, self.zip, Editor())

    def test_edit_commands_only_preview(self):
        """CLI edit commands build a plan; they never reach apply or apply_plan."""
        seen = []
        with (patch.object(sheet_edit, "request_from", lambda edit, a: {"edit": edit}),
              patch.object(sheet_edit, "preview", lambda rpc, edit, req: seen.append(edit) or {"plan": edit}),
              patch.object(sheet_edit, "apply", side_effect=AssertionError("apply reached"))):
            for command, edit in bridge_commands.EDIT_COMMANDS.items():
                rpc = Editor()
                result = bridge_commands.run(argparse.Namespace(cmd=command), None, rpc, None)
                self.assertEqual(result, {"plan": edit})
                self.assertEqual(rpc.calls, [])
        self.assertEqual(sorted(seen), sorted(sheet_edit.EDITS))


@unittest.skipUnless(NODE, "requires Node with built-in WebSocket")
class FootprintBindGuardedApply(unittest.TestCase):
    """EB-012 through the full guarded apply: one approval, footprint only, no PCB calls, stale refused."""
    PADS = [{"padId": "pad" + n, "padNumber": n, "shape": "RECT", "type": "SMD", "plated": True, "x": x, "y": 0,
             "rotation": 0, "width": 10, "height": 20, "layerIds": [1, 7, 5]} for n, x in (("1", 0), ("2", 20))]
    SPEC = {"ref": "U1", "componentId": "u1", "expectFootprint": {"uuid": "fp-u1", "libraryUuid": "lib"},
            "newFootprint": {"uuid": "fp-new", "libraryUuid": "project"}}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.zip = Path(temp.name) / "backup.zip"
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("project.epru", '{"type":"DOCHEAD"}||{"docType":"SCH_PAGE","uuid":"page1"}|')

    def world(self):
        return {"footprints": {"lib/fp-u1": {"uuid": "fp-u1", "pads": self.PADS},
                               "project/fp-new": {"uuid": "fp-new", "pads": self.PADS}}}

    def reviewed(self, sim):
        plan = sheet_edit.preview(sim.rpc, "footprint-bind", {"bindings": [self.SPEC]})
        return json.loads(json.dumps(plan, ensure_ascii=False))

    def test_apply_once_then_same_plan_is_stale(self):
        with SimBridge(world=self.world()) as sim:
            plan = self.reviewed(sim)
            before = sim.inspect()["world"]
            result = sheet_edit.apply(plan, str(self.zip), sim.rpc)
            self.assertEqual(result["outcome"], "completed", result)
            self.assertEqual(result["verification"]["state"], "verified", result)
            seen = sim.inspect()
            self.assertEqual(seen["log"]["approvals"], 1)
            self.assertEqual([w["path"] for w in seen["log"]["writes"]], ["sch_PrimitiveComponent.modify"])
            self.assertEqual(seen["log"]["pcbCalls"], [])
            self.assertFalse(any(c.startswith("lib_") and not c.split(".")[1].startswith("get")
                                 for c in seen["log"]["calls"]))
            after = seen["world"]
            self.assertEqual(after["components"]["u1"]["Footprint"], {"uuid": "fp-new", "libraryUuid": "project"})
            for key in ("Designator", "UniqueId", "X", "Y", "Rotation", "AddIntoBom", "AddIntoPcb", "Symbol"):
                self.assertEqual(after["components"]["u1"][key], before["components"]["u1"][key], key)
            self.assertEqual(after["components"]["r1"], before["components"]["r1"])
            self.assertEqual((after["wires"], after["pinRows"], after["footprints"]),
                             (before["wires"], before["pinRows"], before["footprints"]))
            with self.assertRaises((ValueError, SystemExit)):
                sheet_edit.apply(plan, str(self.zip), sim.rpc)
            self.assertEqual(len(sim.inspect()["log"]["writes"]), 1)

    def test_change_after_review_is_refused_without_write(self):
        with SimBridge(world=self.world()) as sim:
            plan = self.reviewed(sim)
            components = sim.inspect()["world"]["components"]
            components["r1"]["X"] = components["r1"]["X"] + 5  # an unrelated edit after review
            sim.inspect({"components": components})
            with self.assertRaisesRegex(ValueError, "no longer matches"):
                sheet_edit.apply(plan, str(self.zip), sim.rpc)
            seen = sim.inspect()
            self.assertEqual((seen["log"]["writes"], seen["log"]["approvals"]), ([], 0))

    def test_without_token_nothing_is_sent(self):
        with SimBridge(world=self.world(), token="") as sim:
            plan = self.reviewed(sim)
            with self.assertRaisesRegex(ValueError, "FC_BRIDGE_TOKEN"):
                sheet_edit.apply(plan, str(self.zip), sim.rpc)
            seen = sim.inspect()
            self.assertEqual((seen["log"]["writes"], seen["log"]["approvals"]), ([], 0))


class ReleaseDocs(unittest.TestCase):
    """R-4: the new commands and the remaining unverified items are documented."""
    def read(self, name):
        return (HERE / name).read_text(encoding="utf-8")

    def test_new_commands_documented(self):
        for doc in ("README.md", "skills/easyeda-bridge/SKILL.md"):
            text = self.read(doc)
            missing = [c for c in bridge_commands.NEW_COMMANDS if c not in text]
            self.assertEqual(missing, [], doc)

    def test_qualification_records_version_and_open_items(self):
        text = self.read("QUALIFICATION.md")
        self.assertTrue(text.startswith("# FC Bridge " + VERSION + " qualification"))
        self.assertIn("Remaining unverified in rc.6", text)
        self.assertIn("Live writes", text)


if __name__ == "__main__":
    unittest.main()
