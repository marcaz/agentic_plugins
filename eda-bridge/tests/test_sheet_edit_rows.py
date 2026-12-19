"""Sheet-edit result rows keep editor facts; native wire readbacks never gain phantom segments."""
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import sheet_edit
import test_sheet_edit_core as core

CTX = dict(project="proj", pcb="page1", type=1, tab="tab1", session="s1")


def wire_create(line, net="A"):
    return {"op": "wire.create", "line": line, "net": net, "allowContacts": []}


def plan_for(wires, steps):
    baseline = {"components": {}, "wires": wires, "pins": {}, "pinRows": {}, "texts": {},
                "coverage": {"texts": "complete", "pinRows": "complete", "nc": "complete"}}
    return {"kind": "sheet-edit", "format": 1, "edit": "wire-split", "expected": dict(CTX), "request": {},
            "baseline": baseline, "steps": steps, "expect": {"pins": {}, "groups": [], "unchanged": "all-other"},
            "review": {}}


def after_for(plan, wires):
    return dict(plan["baseline"], context=dict(CTX), wires=wires)


class RowFacts(unittest.TestCase):
    STEPS = [{"op": "wire.modify", "id": "w1", "before": {}, "set": {"line": [0, 0, 10, 0]}},
             wire_create([20, 0, 30, 0]),
             {"op": "component.modify", "id": "u1", "before": {}, "set": {"name": "X"}}]

    def test_rows_keep_primitive_id_crossings_reassigned_unverified(self):
        reply = {"rows": [
            {"index": 0, "op": "wire.modify", "id": "w1", "status": "completed"},
            {"index": 1, "op": "wire.create", "id": None, "status": "completed", "primitiveId": "new1",
             "crossings": [[25, 0]]},
            {"index": 2, "op": "component.modify", "id": "u1", "status": "uncertain", "error": "readback",
             "reassigned": {"from": "fp-a", "to": "fp-b"}, "unverified": ["GroupId"], "noise": 1}]}
        rows = sheet_edit._rows(reply, self.STEPS)
        self.assertEqual(rows[0], {"index": 0, "op": "wire.modify", "id": "w1", "status": "completed"})
        self.assertEqual(rows[1], {"index": 1, "op": "wire.create", "id": None, "status": "completed",
                                   "primitiveId": "new1", "crossings": [[25, 0]]})
        self.assertEqual(rows[2], {"index": 2, "op": "component.modify", "id": "u1", "status": "uncertain",
                                   "error": "readback", "reassigned": {"from": "fp-a", "to": "fp-b"},
                                   "unverified": ["GroupId"]})

    def test_empty_crossings_kept_distinct_from_absent(self):
        reply = {"rows": [{"op": "wire.modify", "status": "completed"},
                          {"op": "wire.create", "status": "uncertain", "crossings": []},
                          {"op": "component.modify", "status": "unattempted"}]}
        rows = sheet_edit._rows(reply, self.STEPS)
        self.assertEqual(rows[1]["crossings"], [])
        self.assertNotIn("crossings", rows[0])
        self.assertNotIn("primitiveId", rows[1])

    def test_mismatched_rows_still_rejected(self):
        self.assertIsNone(sheet_edit._rows({"rows": [{"op": "wire.modify", "status": "completed"}]}, self.STEPS))


class ApplyKeepsFacts(unittest.TestCase):
    """End to end through apply: the result steps carry the editor's created ID and crossings."""

    def setUp(self):
        sys.modules["synthetic_sheet_item"] = core.fake_planner()
        self.addCleanup(sys.modules.pop, "synthetic_sheet_item", None)
        for patcher in (patch.dict(sheet_edit.EDITS, {"text-replace": ("synthetic_sheet_item", "text_replace")}),
                        patch.dict(os.environ, FC_BRIDGE_TOKEN="synthetic")):
            patcher.start()
            self.addCleanup(patcher.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.zip = str(Path(temp.name) / "backup.zip")
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("project.epru", '{"type":"DOCHEAD"}||{"docType":"SCH_PAGE","uuid":"page1"}|')

    def test_apply_result_steps_keep_editor_facts(self):
        class Tagged(core.Editor):
            def __call__(self, op, **kw):
                reply = super().__call__(op, **kw)
                if op == "apply_plan":
                    reply["rows"][0].update(primitiveId="t1", crossings=[], unverified=["X"])
                return reply

        tagged = Tagged()
        plan = sheet_edit.preview(tagged, "text-replace", {"edits": {"t1": "new"}})
        result = sheet_edit.apply(plan, self.zip, tagged)
        self.assertEqual(result["steps"][0]["primitiveId"], "t1")
        self.assertEqual(result["steps"][0]["crossings"], [])
        self.assertEqual(result["steps"][0]["unverified"], ["X"])


class NativeSegments(unittest.TestCase):
    def test_flat_native_pairs_are_independent(self):
        # Two disjoint endpoint pairs: no edge (10,0)-(20,0) may be invented.
        self.assertEqual(sheet_edit._segments([0, 0, 10, 0, 20, 0, 30, 0], True),
                         [((0, 0), (10, 0)), ((20, 0), (30, 0))])

    def test_planned_line_is_a_polyline(self):
        self.assertEqual(sheet_edit._segments([0, 0, 10, 0, 10, 10]),
                         [((0, 0), (10, 0)), ((10, 0), (10, 10))])
        self.assertEqual(len(sheet_edit._segments([0, 0, 10, 0, 20, 0, 30, 0])), 3)

    def test_native_shared_endpoint_and_zero_length_pairs(self):
        self.assertEqual(sheet_edit._segments([10, 0, 50, 0, 50, 0, 90, 0], True),
                         [((10, 0), (50, 0)), ((50, 0), (90, 0))])
        # A zero-length pair disables pair packing; the zero-length piece is skipped.
        self.assertEqual(sheet_edit._segments([10, 10, 10, 10, 10, 10, 50, 10], True), [((10, 10), (50, 10))])
        self.assertEqual(sheet_edit._segments([5, 5, 5, 5], True), [((5, 5), (5, 5))])

    def test_nested_native_groups_are_polylines(self):
        self.assertEqual(sheet_edit._segments([[0, 0, 10, 0, 10, 10], [10, 10, 20, 10]], True),
                         [((0, 0), (10, 0)), ((10, 0), (10, 10)), ((10, 10), (20, 10))])

    def test_malformed_lines_refused(self):
        for line in (None, [], [0, 0, 10], [0, 0, 10, 10], [[0, 0]], [0, 0, "1", 0], [0, 0, True, 0]):
            with self.assertRaises(ValueError, msg=line):
                sheet_edit._segments(line, True)


class VerifyStateGeometry(unittest.TestCase):
    def test_merged_native_group_without_phantom_segment_verifies(self):
        plan = plan_for({}, [wire_create([0, 0, 10, 0]), wire_create([20, 0, 30, 0])])
        # The editor may merge same-net wires into one group whose flat Line packs both pairs.
        after = after_for(plan, {"n1": {"PrimitiveId": "n1", "Net": "A", "Line": [0, 0, 10, 0, 20, 0, 30, 0]}})
        self.assertEqual(sheet_edit.verify_state(plan, after)["state"], "verified")

    def test_untouched_packed_wire_unchanged_verifies_and_gap_is_not_a_segment(self):
        packed = {"PrimitiveId": "w1", "Net": "", "Line": [0, 0, 10, 0, 20, 0, 30, 0]}
        plan = plan_for({"w1": packed}, [wire_create([10, 0, 20, 0], None)])
        added = {"PrimitiveId": "n1", "Net": "", "Line": [10, 0, 20, 0]}
        self.assertEqual(sheet_edit.verify_state(plan, after_for(plan, {"w1": packed, "n1": added}))["state"],
                         "verified")
        # The gap was never wire geometry: without the new wire the segment multiset differs.
        self.assertEqual(sheet_edit.verify_state(plan, after_for(plan, {"w1": packed}))["state"], "failed")

    def test_unreadable_native_geometry_is_incomplete_not_clean(self):
        plan = plan_for({}, [wire_create([0, 0, 10, 0])])
        after = after_for(plan, {"n1": {"PrimitiveId": "n1", "Net": "A", "Line": [0, 0, 10, 10]}})
        result = sheet_edit.verify_state(plan, after)
        self.assertEqual(result["state"], "incomplete")
        self.assertTrue(any("wire geometry unreadable" in u for u in result["unknown"]))


if __name__ == "__main__":
    unittest.main()
