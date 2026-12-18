"""Python core of the guarded sheet-edit executor with a synthetic item planner and editor."""
import copy
import json
import os
import sys
import tempfile
import threading
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import eda_client as cli
import recovery
import server
import sheet_edit
from version import VERSION

CTX = dict(project="proj", pcb="page1", type=1, tab="tab1", session="s1")
DOC = dict(uuid="page1", documentType=1, parentProjectUuid="proj", tabId="tab1")
EDITS = {k: True for k in sheet_edit.STEP_FIELDS}


def state():
    return {"context": dict(CTX),
            "components": {"u1": {"PrimitiveId": "u1", "Designator": "U1"}},
            "wires": {"w1": {"PrimitiveId": "w1", "Line": [0, 0, 10, 0], "Net": "A"}},
            "pins": {'["U1","1"]': "A", '["R1","1"]': "A", '["R1","2"]': "$1N1"},
            "pinRows": {},
            "texts": {"t1": {"PrimitiveId": "t1", "Content": "old", "X": 1, "Y": 2},
                      "t2": {"PrimitiveId": "t2", "Content": "keep\nme", "X": 3, "Y": 4}},
            "coverage": {"texts": "complete", "pinRows": "complete", "nc": "complete"}}


def fake_planner():
    """A synthetic item module: replaces the content of each requested text."""
    module = types.ModuleType("synthetic_sheet_item")

    def request_from_text_replace(args):
        return {"edits": {args.text_id: args.new}}

    def prepare_text_replace(rpc, request):
        return dict(request)

    def build_text_replace(st, request):
        steps = []
        for key, content in sorted(request["edits"].items()):
            if key not in st["texts"]:
                raise ValueError("missing text")
            steps.append({"op": "text.modify", "id": key, "before": st["texts"][key], "set": {"content": content}})
        return {"steps": steps, "expect": {"pins": {}, "groups": [], "unchanged": "all-other"},
                "review": {"texts": sorted(request["edits"])}}

    def interpret_text_replace(plan, rows, verification):
        return {"textReplaced": all(r["status"] == "completed" for r in rows)}

    for fn in (request_from_text_replace, prepare_text_replace, build_text_replace, interpret_text_replace):
        setattr(module, fn.__name__, fn)
    return module


class Editor:
    """Synthetic editor behind rpc: sheet_state reads and one apply_plan execution."""
    def __init__(self, stop_at=None, error=None):
        self.state, self.calls, self.stop_at, self.error = state(), [], stop_at, error

    def __call__(self, op, **kw):
        self.calls.append(op)
        if op == "info":
            return dict(context=dict(CTX), doc=dict(DOC), protocol=2, extension=VERSION, sheetEdits=dict(EDITS))
        if op == "sheet_state":
            return copy.deepcopy(self.state)
        if op == "apply_plan":
            if self.error:
                raise SystemExit("apply_plan failed: " + self.error)
            plan = kw["params"]
            assert plan["recovery"]["sha256"] and plan["kind"] == "sheet-edit"
            rows = []
            for i, step in enumerate(plan["steps"]):
                if self.stop_at is not None and i >= self.stop_at:
                    rows.append(dict(index=i, op=step["op"], id=step["id"], status="unattempted"))
                    continue
                self.state["texts"][step["id"]]["Content"] = step["set"]["content"]
                rows.append(dict(index=i, op=step["op"], id=step["id"], status="completed"))
            return {"rows": rows, "verification": {"state": "verified"}}
        raise AssertionError(op)


class SheetEditCore(unittest.TestCase):
    def setUp(self):
        sys.modules["synthetic_sheet_item"] = fake_planner()
        self.addCleanup(sys.modules.pop, "synthetic_sheet_item", None)
        patcher = patch.dict(sheet_edit.EDITS, {"text-replace": ("synthetic_sheet_item", "text_replace")})
        patcher.start()
        self.addCleanup(patcher.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.zip = self.backup("page1")
        token = patch.dict(os.environ, FC_BRIDGE_TOKEN="synthetic")
        token.start()
        self.addCleanup(token.stop)

    def backup(self, page, name="backup.zip", records=()):
        lines = ['{"type":"DOCHEAD"}||{"docType":"SCH_PAGE","uuid":"%s"}|' % page]
        lines += ['{"type":"%s","id":"%s"}||{"v":1}|' % r for r in records]
        path = self.dir / name
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("project.epru", "\n".join(lines))
        return str(path)

    def plan(self, editor, edits=None):
        plan = sheet_edit.preview(editor, "text-replace", {"edits": edits or {"t1": "新 text\nline 2"}})
        return json.loads(json.dumps(plan, ensure_ascii=False))  # as reviewed from the plan file

    def test_validate_steps_rejects_unknown_ops_and_fields(self):
        good = [{"op": "text.modify", "id": "t1", "before": {}, "set": {"content": "x"}},
                {"op": "pin.noConnect", "id": "p", "component": "u1", "ref": "U1", "number": "1", "before": {},
                 "set": {"noConnected": False}},
                {"op": "wire.create", "line": [0, 0, 10, 0], "net": None, "allowContacts": [[10, 0]]},
                {"op": "wire.modify", "id": "w1", "before": {}, "set": {"line": [0, 0, 5, 0]}},
                {"op": "wire.delete", "id": "w1", "before": {}},
                {"op": "component.modify", "id": "u1", "before": {}, "set": {"name": "X"},
                 "acceptReassignedFootprint": {"libraryUuid": "lib", "pads": []}}]
        sheet_edit.validate_steps(good)
        bad = [[], [{"op": "sch_PrimitiveWire.delete", "id": "w1"}],
               [dict(good[0], extra=1)], [{"op": "text.modify", "id": "t1", "set": {"content": "x"}}],
               [dict(good[0], set={"content": "x", "x": 1})], [dict(good[1], set={"noConnected": True})],
               [dict(good[2], line=[0, 0, 10])], [dict(good[2], allowContacts=[[1]])],
               [dict(good[0], id="")], [dict(good[5], set={"footprint": {"uuid": "f"}})],
               [dict(good[4], acceptReassignedFootprint={})]]
        for steps in bad:
            with self.assertRaises(ValueError, msg=steps):
                sheet_edit.validate_steps(steps)

    def test_stale_plan_rejected_on_regeneration(self):
        editor = Editor()
        plan = self.plan(editor)
        editor.state["texts"]["t1"]["Content"] = "edited meanwhile"
        with self.assertRaisesRegex(ValueError, "no longer matches"):
            sheet_edit.apply(plan, self.zip, editor)
        self.assertNotIn("apply_plan", editor.calls)
        editor = Editor()
        tampered = self.plan(editor)
        tampered["steps"][0]["set"]["content"] = "other"
        with self.assertRaisesRegex(ValueError, "no longer matches"):
            sheet_edit.apply(tampered, self.zip, editor)
        moved = Editor()
        plan = self.plan(moved)
        plan["expected"] = dict(plan["expected"], session="old")
        with self.assertRaisesRegex(ValueError, "another page or session"):
            sheet_edit.apply(plan, self.zip, moved)
        self.assertNotIn("apply_plan", editor.calls + moved.calls)

    def test_recovery_zip_must_contain_page(self):
        editor = Editor()
        plan = self.plan(editor)
        with self.assertRaisesRegex(ValueError, "must contain the reviewed schematic page"):
            sheet_edit.apply(plan, self.backup("other-page", "other.zip"), editor)
        self.assertNotIn("apply_plan", editor.calls)

    def test_recovery_differs_refused(self):
        editor = Editor()
        plan = self.plan(editor)
        stale = self.backup("page1", "stale.zip", [("WIRE", "w-old")])
        current = self.dir / "current.json"
        current.write_text(json.dumps({"pages": [dict(id="page1", coverage="complete", components=[], ports=[],
                                                      flags=[], graphics=[], wires=[dict(id="w1")])]}), "utf-8")
        with patch.object(recovery, "CONFIRMED", frozenset(recovery.RECORD_MAP)):
            with self.assertRaisesRegex(ValueError, "differs"):
                sheet_edit.apply(plan, stale, editor, str(current))
        self.assertNotIn("apply_plan", editor.calls)
        # Unconfirmed mappings report unknown and proceed, visibly.
        result = sheet_edit.apply(plan, stale, editor, str(current))
        self.assertEqual(result["recovery"]["affectedPage"], "unknown")
        self.assertEqual(result["outcome"], "completed", result)
        self.assertEqual(editor.state["texts"]["t1"]["Content"], "新 text\nline 2")
        self.assertEqual(result["verification"]["state"], "verified")
        self.assertFalse(result["readbackRequired"])

    def test_outcome_partial_and_readback_required(self):
        editor = Editor(stop_at=1)
        plan = self.plan(editor, {"t1": "one", "t2": "two"})
        result = sheet_edit.apply(plan, self.zip, editor)
        self.assertEqual([s["status"] for s in result["steps"]], ["completed", "unattempted"])
        self.assertEqual(result["outcome"], "partial")
        self.assertTrue(result["readbackRequired"])
        self.assertEqual(result["verification"]["state"], "failed")
        self.assertEqual(result["item"], {"textReplaced": False})
        self.assertEqual(editor.calls.count("apply_plan"), 1)
        declined = Editor(error="not approved")
        result = sheet_edit.apply(self.plan(declined), self.zip, declined)
        self.assertEqual(result["outcome"], "not_applied")
        self.assertFalse(result["readbackRequired"])
        lost = Editor(error="timeout after 600s")
        result = sheet_edit.apply(self.plan(lost), self.zip, lost)
        self.assertEqual(result["outcome"], "incomplete")
        self.assertEqual({s["status"] for s in result["steps"]}, {"uncertain"})
        self.assertTrue(result["readbackRequired"])
        self.assertEqual(sheet_edit.outcome([{"status": "completed"}], ["verified", "incomplete"]), "incomplete")
        self.assertEqual(sheet_edit.outcome([{"status": "uncertain"}, {"status": "unattempted"}], []), "partial")

    def test_token_required_for_sheet_edit(self):
        editor = Editor()
        plan = self.plan(editor)
        calls = len(editor.calls)
        with patch.dict(os.environ, FC_BRIDGE_TOKEN=""):
            with self.assertRaisesRegex(ValueError, "FC_BRIDGE_TOKEN"):
                sheet_edit.apply(plan, self.zip, editor)
        self.assertEqual(len(editor.calls), calls)
        # The server refuses a token-less sheet-edit before it reaches the extension.
        bridge = server.Bridge()
        bridge.rpc = Mock()
        with (server.ThreadingHTTPServer(("127.0.0.1", 0), server.Http) as http,
              patch.object(server, "HTTP_PORT", http.server_port), patch.object(server, "BRIDGE", bridge),
              patch.object(cli, "HTTP", f"http://127.0.0.1:{http.server_port}")):
            threading.Thread(target=http.serve_forever, daemon=True).start()
            try:
                with patch.dict(os.environ, FC_BRIDGE_TOKEN=""):
                    reply = cli._http("/rpc", dict(op="apply_plan", params=dict(plan, recovery={})))
            finally:
                http.shutdown()
        self.assertFalse(reply["ok"])
        self.assertIn("FC_BRIDGE_TOKEN", reply["error"])
        bridge.rpc.assert_not_called()

    def test_server_requires_matching_extension_for_sheet_edit(self):
        bridge = server.Bridge()
        bridge.attach(Mock())
        request = dict(op="apply_plan", params=dict(kind="sheet-edit", expected=dict(CTX)))
        bridge.hello = dict(info=dict(protocol=2, extension="0.9.0", context=dict(CTX)))
        reply = bridge.rpc(request, 0.01)
        self.assertFalse(reply["ok"])
        self.assertIn("matching extension", reply["error"])
        bridge.hello = dict(info=dict(protocol=2, extension=VERSION, context=dict(CTX)))
        self.assertEqual(bridge.rpc(request, 0.01)["error"], "timeout after 0.01s")
